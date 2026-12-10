import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from implementations import discover_implementations, parse_implementation
from observability.benchmark import aggregate
from operations.kubernetes import Kubernetes, worker_resources

ACTIVE = {"starting", "waiting", "running", "stopping"}
RUN_ID = re.compile(r"^run-[a-f0-9]{16}$")


class Runs:
    def __init__(self, cluster, root, prometheus_url=None):
        self.cluster = cluster
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.prometheus_url = prometheus_url
        self.lock = threading.RLock()
        self.runs = {}
        for path in self.root.glob("run-*/run.json"):
            run = json.loads(path.read_text())
            for kind in ("task", "calculator"):
                if resolved := run.pop(f"{kind}_class", None):
                    run[kind] = run["settings"][kind] = resolved
            self.runs[run["id"]] = run
        self.implementation_choices = {"task": [], "calculator": []}
        self.cluster_nodes = []
        self.cluster_error = None

    def save(self, run):
        folder = self.root / run["id"]
        folder.mkdir(exist_ok=True)
        path = folder / "run.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(run, allow_nan=False, indent=2))
        temporary.replace(path)

    def view(self):
        return {
            "nodes": self.cluster_nodes,
            "implementations": self.implementation_choices,
            "gpu_enabled": bool(os.getenv("GPU_WORKER_IMAGE")),
            "cluster_error": self.cluster_error,
            "runs": sorted(
                self.runs.values(), key=lambda run: run["created"], reverse=True
            ),
        }

    def start(self, request, before=None):
        nodes = request.get("nodes")
        device = request.get("device")
        epochs, batch = request.get("epochs"), request.get("global_batch_size")
        required = {
            "nodes",
            "device",
            "epochs",
            "global_batch_size",
            "task",
            "calculator",
        }
        optional = {"worker_cpu_cores", "worker_memory_mib", "worker_threads"}
        if not required <= request.keys() or request.keys() - required - optional:
            raise ValueError("Unexpected run settings")
        worker_resources(request)
        threads = request.get("worker_threads", 1)
        if type(threads) is not int or not 1 <= threads <= 2**31 - 1:
            raise ValueError("Worker threads must be a positive 32-bit integer")
        if (
            not isinstance(nodes, list)
            or not nodes
            or not all(isinstance(node, str) for node in nodes)
            or len(set(nodes)) != len(nodes)
        ):
            raise ValueError("Select distinct computing nodes")
        if len(nodes) > 16 or device not in {"cpu", "cuda"}:
            raise ValueError("Select a valid device and at most 16 nodes")
        if (
            type(epochs) is not int
            or epochs < 1
            or type(batch) is not int
            or batch < len(nodes)
        ):
            raise ValueError(
                "Epochs must be positive and global batch size must cover every rank"
            )
        available = {node["name"]: node for node in self.cluster.nodes()}
        if not set(nodes) <= available.keys():
            raise ValueError("A selected node is unavailable")
        if device == "cuda":
            groups = {available[name]["gpu_group"] for name in nodes}
            if not os.getenv("GPU_WORKER_IMAGE") or None in groups or len(groups) != 1:
                raise ValueError(
                    "Choose CUDA-ready nodes from the same GPU compatibility group"
                )
        for kind in ("task", "calculator"):
            try:
                parse_implementation(request[kind])
            except ValueError as error:
                raise ValueError(f"{kind}: {error}") from error
        if any(
            run["status"] in ACTIVE or run.get("cleanup_pending")
            for run in self.runs.values()
        ):
            raise ValueError("Wait for the active run and its resources to finish")
        run_id = before["id"] if before else f"run-{uuid4().hex[:16]}"
        attempts = list(before["attempts"]) if before else []
        attempt = f"{run_id}-a{len(attempts) + 1}"
        now = time.time()
        attempts.append(
            {"id": attempt, "world_size": len(nodes), "nodes": nodes, "started": now}
        )
        run = {
            "id": run_id,
            "attempt_id": attempt,
            "attempts": attempts,
            "created": before["created"] if before else now,
            "task": request["task"],
            "calculator": request["calculator"],
            "device": device,
            "epochs": epochs,
            "global_batch_size": batch,
            "nodes": nodes,
            "registered": [],
            "status": "starting",
            "settings": {**request, "worker_threads": threads},
        }
        if before:
            if "learning_started" in before:
                run["learning_started"] = before["learning_started"]
            checkpoints = (
                path
                for path in (self.root / run_id / "checkpoints").glob("*/*.pt")
                if path.with_suffix(".json").is_file()
            )
            latest = max(
                checkpoints,
                key=lambda path: (path.name, path.stat().st_mtime),
                default=None,
            )
            if latest:
                run["resume_from"] = str(latest)
        self.save(run)
        self.runs[run_id] = run
        return run

    def finish(self, run, status, detail=None):
        run.update(status=status, ended=time.time(), cleanup_pending=True)
        run["attempts"][-1]["ended"] = run["ended"]
        if detail:
            run["detail"] = detail
        self.save(run)

    def reconcile(self, run):
        attempt = run["attempt_id"]
        state = run["status"]
        if state == "stopping" or run.get("cleanup_pending"):
            if self.cluster.cleanup(attempt):
                if state == "stopping":
                    self.finish(run, "stopped")
                run["cleanup_pending"] = False
                self.save(run)
            return
        if state == "starting":
            self.cluster.ensure_coordinator(run)
            run["status"] = "waiting"
            self.save(run)
            return
        if state not in {"waiting", "running"}:
            return
        descriptor = self.cluster.coordinator_status(attempt)
        job = self.cluster.trainjob(attempt)
        if descriptor and descriptor.get("status") == "failed":
            self.finish(
                run, "failed", descriptor.get("failure_reason", "Coordinator failed")
            )
            return
        conditions = job.get("status", {}).get("conditions", []) if job else []
        if any(
            item["type"] in {"Failed", "FailureTarget"} and item["status"] == "True"
            for item in conditions
        ):
            self.finish(run, "failed", "Trainer reported a failed workload")
            return
        if descriptor and not job and run["status"] == "waiting":
            self.cluster.ensure_trainjob(run)
        if not job and run["status"] == "running":
            self.finish(run, "failed", "Trainer workload disappeared")
            return
        if (
            descriptor
            and descriptor.get("prepared")
            and descriptor.get("all_workers_registered")
        ):
            run.setdefault("learning_started", time.time())
            run["status"] = "running"
        if descriptor:
            run["registered"] = descriptor.get("registered_ranks", [])
        complete = any(
            item["type"] in {"Complete", "Succeeded"} and item["status"] == "True"
            for item in conditions
        )
        if complete and descriptor and descriptor.get("status") == "complete":
            run["learning_ended"] = time.time()
            self.finish(run, "complete")
            try:
                run["benchmark"] = aggregate(run, self.root, self.prometheus_url)
            except (OSError, KeyError, TypeError, ValueError) as error:
                run["benchmark_error"] = str(error)
        elif time.time() - run["attempts"][-1]["started"] > (
            86400 if run["status"] == "running" else 600
        ):
            self.finish(run, "failed", "Training or startup deadline exceeded")
        self.save(run)

    def loop(self, stop):
        while not stop.is_set():
            try:
                nodes = self.cluster.nodes()
                implementation_choices = discover_implementations()
                with self.lock:
                    self.implementation_choices = implementation_choices
                    self.cluster_nodes = nodes
                    self.cluster_error = None
                    for run in self.runs.values():
                        try:
                            self.reconcile(run)
                        except (OSError, RuntimeError) as error:
                            if (
                                run["status"] in {"starting", "waiting"}
                                and time.time() - run["attempts"][-1]["started"] > 600
                            ):
                                self.finish(run, "failed", str(error))
                            elif run.get("detail") != str(error):
                                run["detail"] = str(error)
                                self.save(run)
            except (OSError, RuntimeError) as error:
                with self.lock:
                    self.cluster_error = str(error)
            stop.wait(3)


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data):
        payload = json.dumps(data, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/healthz":
            self.respond(200, {"status": "ok"})
        elif self.path == "/runs":
            with self.server.runs.lock:
                self.respond(200, self.server.runs.view())
        else:
            self.respond(404, {"error": "Unknown route"})

    def do_POST(self):
        runs = self.server.runs
        try:
            with runs.lock:
                if self.path == "/runs":
                    length = int(self.headers.get("Content-Length", "0"))
                    if (
                        not 0 < length <= 32768
                        or self.headers.get_content_type() != "application/json"
                    ):
                        raise ValueError("Expected a JSON object")
                    self.connection.settimeout(5)
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("Expected a JSON object")
                    run = runs.start(data)
                else:
                    parts = self.path.strip("/").split("/")
                    if (
                        len(parts) != 3
                        or parts[0] != "runs"
                        or not RUN_ID.fullmatch(parts[1])
                        or parts[1] not in runs.runs
                    ):
                        self.respond(404, {"error": "Unknown run"})
                        return
                    run = runs.runs[parts[1]]
                    if parts[2] == "stop" and run["status"] in ACTIVE:
                        run["status"] = "stopping"
                        runs.save(run)
                    elif (
                        parts[2] == "retry"
                        and run["status"] in {"failed", "stopped"}
                        and not run.get("cleanup_pending")
                    ):
                        run = runs.start(run["settings"], before=run)
                    else:
                        raise ValueError("Action unavailable for this run")
                self.respond(202, run)
        except ValueError as error:
            self.respond(400, {"error": str(error)})
        except (OSError, RuntimeError):
            logging.exception("Run request failed")
            self.respond(503, {"error": "Kubernetes or shared storage is unavailable"})


def main():
    stop = threading.Event()
    runs = Runs(Kubernetes(), "/runs", os.environ["PROMETHEUS_URL"])
    with ThreadingHTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.runs = runs
        worker = threading.Thread(target=runs.loop, args=(stop,), daemon=True)
        worker.start()
        try:
            server.serve_forever()
        finally:
            stop.set()
            worker.join(timeout=5)


if __name__ == "__main__":
    main()

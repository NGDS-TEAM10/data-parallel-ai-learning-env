import json
import logging
import os
import re
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from implementations import (
    discover_implementation_files,
    discover_implementations,
    validate_implementation,
)
from observability.benchmark import aggregate
from operations.implementation_files import (
    MAX_SOURCE_BYTES,
    read_source,
    remove_source,
    restore_source,
    seed_default_implementations,
    write_source,
)
from operations.kubernetes import Kubernetes, worker_resources
from operations.metrics_export import exportable, write_metrics_export
from operations.progress import describe_progress, record_progress, training_progress
from operations.test_patterns import (
    PATTERN_ID,
    create_pattern,
    observed_events,
    read_imported_pattern,
)

ACTIVE = {"starting", "waiting", "running", "stopping"}
RUN_ID = re.compile(r"^run-[a-f0-9]{16}$")
RUN_EXPORT = re.compile(r"/runs(?:/(run-[a-f0-9]{16}))?/export")
EXPORT_SLOT = threading.BoundedSemaphore()
WORKER_SETTINGS = {"worker_cpu_cores", "worker_memory_mib", "worker_threads"}


def validate_worker_settings(settings):
    worker_resources(settings)
    threads = settings.get("worker_threads", 1)
    if type(threads) is not int or not 1 <= threads <= 2**31 - 1:
        raise ValueError("Worker threads must be a positive 32-bit integer")


class Runs:
    def __init__(self, cluster, root, prometheus_url=None):
        self.cluster = cluster
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.pattern_root = self.root / "test-patterns"
        self.pattern_root.mkdir(exist_ok=True)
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
        record_progress(run, time.time())
        folder = self.root / run["id"]
        folder.mkdir(exist_ok=True)
        path = folder / "run.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(run, allow_nan=False, indent=2))
        temporary.replace(path)

    def patterns(self):
        items = [
            json.loads(path.read_text())
            for path in self.pattern_root.glob("pattern-*.json")
        ]
        return sorted(items, key=lambda item: item["created"], reverse=True)

    def pattern_path(self, pattern_id):
        if not isinstance(pattern_id, str) or not PATTERN_ID.fullmatch(pattern_id):
            raise ValueError("Invalid test pattern ID")
        return self.pattern_root / f"{pattern_id}.json"

    def add_pattern(self, data):
        nodes = sorted(node["name"] for node in self.cluster.nodes())
        return self.save_pattern(create_pattern(data, nodes))

    def import_pattern(self, data):
        pattern = read_imported_pattern(data)
        if self.pattern_path(pattern["id"]).exists():
            for saved in self.patterns():
                if saved == {**pattern, "id": saved["id"]}:
                    return saved
            pattern["id"] = f"pattern-{uuid4().hex[:16]}"
        return self.save_pattern(pattern)

    def save_pattern(self, pattern):
        path = self.pattern_path(pattern["id"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(pattern, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(path)
        return pattern

    def view(self):
        return {
            "nodes": self.cluster_nodes,
            "implementations": self.implementation_choices,
            "gpu_enabled": bool(os.getenv("GPU_WORKER_IMAGE")),
            "test_patterns": self.patterns(),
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
        optional = WORKER_SETTINGS | {
            "node_resources",
            "checkpoint_enabled",
            "record_decision_trace",
            "test_pattern_id",
        }
        if not required <= request.keys() or request.keys() - required - optional:
            raise ValueError("Unexpected run settings")
        validate_worker_settings(request)
        checkpoint_enabled = request.get("checkpoint_enabled", True)
        if type(checkpoint_enabled) is not bool:
            raise ValueError("Checkpoint setting must be a boolean")
        if type(request.get("record_decision_trace", False)) is not bool:
            raise ValueError("Decision trace setting must be a boolean")
        if (
            not isinstance(nodes, list)
            or not nodes
            or not all(isinstance(node, str) for node in nodes)
            or len(set(nodes)) != len(nodes)
        ):
            raise ValueError("Select distinct computing nodes")
        overrides = request.get("node_resources", {})
        if not isinstance(overrides, dict) or not overrides.keys() <= set(nodes):
            raise ValueError("Resource overrides must refer to selected nodes")
        for node, settings in overrides.items():
            if not isinstance(settings, dict) or settings.keys() - WORKER_SETTINGS:
                raise ValueError(f"{node}: Unexpected Worker resource settings")
            try:
                validate_worker_settings(settings)
            except ValueError as error:
                raise ValueError(f"{node}: {error}") from error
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
                validate_implementation(request[kind])
            except ValueError as error:
                raise ValueError(f"{kind}: {error}") from error
        if any(
            run["status"] in ACTIVE or run.get("cleanup_pending")
            for run in self.runs.values()
        ):
            raise ValueError("Wait for the active run and its resources to finish")
        pattern = before.get("test_pattern") if before is not None else None
        if before is None and "test_pattern_id" in request:
            pattern = json.loads(
                self.pattern_path(request["test_pattern_id"]).read_text()
            )
        run_id = before["id"] if before else f"run-{uuid4().hex[:16]}"
        attempts = list(before["attempts"]) if before else []
        attempt = f"{run_id}-a{len(attempts) + 1}"
        now = time.time()
        attempts.append(
            {"id": attempt, "world_size": len(nodes), "nodes": nodes, "started": now}
        )
        settings = {
            **request,
            "worker_threads": request.get("worker_threads", 1),
            "checkpoint_enabled": checkpoint_enabled,
        }
        settings.pop("node_resources", None)
        if overrides := {node: values for node, values in overrides.items() if values}:
            settings["node_resources"] = overrides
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
            "settings": settings,
        }
        if pattern is not None:
            run["test_pattern"] = pattern
        if before and "learning_started" in before:
            run["learning_started"] = before["learning_started"]
        if before and checkpoint_enabled:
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
            if self.cluster.cleanup(run):
                if state == "stopping":
                    self.finish(run, "stopped")
                if run.get("test_pattern"):
                    directory = self.root / run["id"] / "metrics" / attempt
                    try:
                        run["attempts"][-1]["test_pattern_observed"] = observed_events(
                            directory
                        )
                    except OSError:
                        logging.exception(
                            "Could not read test pattern events for %s", attempt
                        )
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
        job = self.cluster.workload(run)
        if descriptor:
            run["registered"] = descriptor.get("registered_ranks", [])
            if (
                descriptor.get("prepared")
                and descriptor.get("all_workers_registered")
                and descriptor.get("status") != "failed"
            ):
                run.setdefault("learning_started", time.time())
                run["status"] = "running"
        try:
            pods, warnings = self.cluster.observe_run(attempt, job_created=bool(job))
        except (OSError, RuntimeError) as error:
            run.setdefault("progress", {})["observation_error"] = str(error)
        else:
            run["progress"] = describe_progress(
                run, descriptor, job, pods, warnings, None
            )

        if run["status"] == "running":
            journal = self.root / run["id"] / "metrics" / attempt / "rank-0.jsonl"
            run["training_progress"] = training_progress(
                journal, int(time.time() * 1000)
            )

        if descriptor and descriptor.get("status") == "failed":
            self.finish(
                run, "failed", descriptor.get("failure_reason", "Coordinator failed")
            )
            return
        conditions = job.get("status", {}).get("conditions", []) if job else []
        failure = next(
            (
                item
                for item in conditions
                if item["type"] in {"Failed", "FailureTarget"}
                and item["status"] == "True"
            ),
            None,
        )
        if failure:
            self.finish(
                run,
                "failed",
                failure.get("message")
                or failure.get("reason")
                or "Kubernetes reported a failed workload",
            )
            return
        if descriptor and not job and state == "waiting":
            self.cluster.ensure_workload(run)
        if not job and state == "running":
            self.finish(run, "failed", "Training workload disappeared")
            return
        complete = any(
            item["type"] in {"Complete", "Completed", "Succeeded"}
            and item["status"] == "True"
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
                with self.lock:
                    self.implementation_choices = discover_implementations()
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

    def export_metrics(self, runs, run_id):
        with runs.lock:
            selected = [
                run
                for run in runs.runs.values()
                if (run_id is None or run["id"] == run_id) and exportable(run)
            ]
        if not selected:
            self.respond(404, {"error": "No completed runs to export"})
            return
        if not EXPORT_SLOT.acquire(blocking=False):
            self.respond(503, {"error": "Another metrics export is in progress"})
            return

        try:
            name = f"{run_id or 'ngds'}-metrics.zip"
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            write_metrics_export(self.wfile, runs.root, selected, runs.prometheus_url)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            EXPORT_SLOT.release()

    def do_GET(self):
        runs = self.server.runs
        path = self.path.split("?", 1)[0]
        if match := RUN_EXPORT.fullmatch(path):
            self.export_metrics(runs, match[1])
            return
        with runs.lock:
            if path == "/healthz":
                self.respond(200, {"status": "ok"})
            elif path == "/runs":
                self.respond(200, runs.view())
            elif path == "/test-patterns":
                self.respond(200, {"patterns": runs.patterns()})
            else:
                self.respond(404, {"error": "Unknown route"})

    def read_payload(self, limit):
        length = int(self.headers.get("Content-Length", "0"))
        if (
            not 0 < length <= limit
            or self.headers.get_content_type() != "application/json"
        ):
            raise ValueError("Expected a JSON object")
        self.connection.settimeout(5)
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def manage_files(self, action, runs):
        if action == "list":
            return {"files": discover_implementation_files()}
        data = self.read_payload(6 * MAX_SOURCE_BYTES + 4096)
        name = data.get("path")
        if action == "download":
            return {"source": read_source(name)}
        if any(
            run["status"] in ACTIVE or run.get("cleanup_pending")
            for run in runs.runs.values()
        ):
            raise ValueError("Wait for the active run and its resources to finish")
        result = {}
        if action == "upload":
            result["upload"] = write_source(data.get("name"), data.get("source"))
        elif action == "delete":
            remove_source(name)
        elif action == "restore":
            restore_source(name)
        else:
            raise ValueError("Unknown implementation action")
        runs.implementation_choices = discover_implementations()
        return {**result, "files": discover_implementation_files()}

    def do_POST(self):
        runs = self.server.runs
        try:
            with runs.lock:
                parts = self.path.strip("/").split("/")
                if self.path == "/runs":
                    result = runs.start(self.read_payload(32768))
                elif self.path == "/test-patterns":
                    result = runs.add_pattern(self.read_payload(4096))
                elif self.path == "/test-patterns/import":
                    result = runs.import_pattern(self.read_payload(128 * 1024))
                elif (
                    len(parts) == 3
                    and parts[0] == "test-patterns"
                    and parts[2] == "delete"
                ):
                    runs.pattern_path(parts[1]).unlink()
                    result = {"deleted": parts[1]}
                elif len(parts) == 2 and parts[0] == "implementations":
                    result = self.manage_files(parts[1], runs)
                elif (
                    len(parts) == 3
                    and parts[0] == "runs"
                    and RUN_ID.fullmatch(parts[1])
                    and parts[1] in runs.runs
                ):
                    run = runs.runs[parts[1]]
                    action = parts[2]
                    if action == "stop" and run["status"] in ACTIVE:
                        run["status"] = "stopping"
                        runs.save(run)
                    elif (
                        action == "retry"
                        and run["status"] in {"failed", "stopped"}
                        and not run.get("cleanup_pending")
                    ):
                        run = runs.start(run["settings"], before=run)
                    elif (
                        action == "delete"
                        and run["status"] not in ACTIVE
                        and not run.get("cleanup_pending")
                    ):
                        shutil.rmtree(runs.root / run["id"])
                        del runs.runs[run["id"]]
                        run = {"deleted": parts[1]}
                    else:
                        raise ValueError("Action unavailable for this run")
                    result = run
                else:
                    self.respond(404, {"error": "Unknown route"})
                    return
                self.respond(202, result)
        except FileNotFoundError:
            self.respond(404, {"error": "File or test pattern was not found"})
        except ValueError as error:
            self.respond(400, {"error": str(error)})
        except (OSError, RuntimeError):
            logging.exception("Management request failed")
            self.respond(503, {"error": "Kubernetes or shared storage is unavailable"})


def main():
    stop = threading.Event()
    seed_default_implementations()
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

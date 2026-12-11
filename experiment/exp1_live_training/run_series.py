import argparse
import csv
import getpass
import json
from math import ceil
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import (
    HTTPBasicAuthHandler,
    HTTPPasswordMgrWithPriorAuth,
    Request,
    build_opener,
)

PROXY = "/api/plugin-proxy/ngds-training-app"
ACTIVE = {"starting", "waiting", "running", "stopping"}
METHODS = {
    "fixed_batch": "calculator.baselines.fixed_batch:FixedBatchCalculator",
    "rex": "exp1_live_calculators.rex:REXCalculator",
    "omnilearn": "exp1_live_calculators.omnilearn:OmniLearnCalculator",
    "lbb": "exp1_live_calculators.lbb:LBBCalculator",
    "rex_confirmed": "exp1_live_calculators.rex_confirmed:REXConfirmedCalculator",
    "rex_cusum": "exp1_live_calculators.rex_cusum:REXCUSUMCalculator",
    "rex_integral": "exp1_live_calculators.rex_integral:REXIntegralCalculator",
    "rex_periodic": "exp1_live_calculators.rex_periodic:REXPeriodicCalculator",
}
BASELINE_METHODS = list(METHODS)
METHODS["v6"] = "exp1_live_v6.calculator_v6.v6:V6"
CORES = {"ngds-worker3": 3, "ngds-worker2": 1, "ngds-worker1": 1}
MNIST_TRAINING_SAMPLES = 60_000
SETTINGS = {
    "task": "worker.tasks.mnist_task:MNISTTask",
    "device": "cpu",
    "epochs": 20,
    "global_batch_size": 768,
    "checkpoint_enabled": True,
    "nodes": list(CORES),
    "node_resources": {
        node: {
            "worker_cpu_cores": cores,
            "worker_memory_mib": 1024,
            "worker_threads": cores,
        }
        for node, cores in CORES.items()
    },
}


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def request(opener, base, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    attempts = 8 if payload is None else 1
    for attempt in range(attempts):
        last_attempt = attempt == attempts - 1
        try:
            with opener.open(
                Request(base + path, body, headers), timeout=45
            ) as response:
                return json.load(response)
        except HTTPError as error:
            if last_attempt or error.code not in {502, 503, 504}:
                raise SystemExit(
                    f"{path}: HTTP {error.code} {error.read().decode()}"
                ) from error
        except OSError:
            if last_attempt:
                raise
        time.sleep(3)


def collect_allocations(kubectl, run, folder):
    attempt = run["attempt_id"]
    streams = []
    for rank in range(len(run["nodes"])):
        filename = f"rank-{rank}.jsonl"
        contents = subprocess.check_output(
            [
                *kubectl,
                "exec",
                "deploy/operations",
                "--",
                "cat",
                f"/runs/{run['id']}/metrics/{attempt}/{filename}",
            ],
        )
        (folder / filename).write_bytes(contents)
        streams.append([json.loads(line) for line in contents.splitlines()])
    changes = []
    for step in zip(*streams, strict=True):
        version = {row["allocation_version"] for row in step}
        steps = {row["global_step"] for row in step}
        if len(version) != 1 or len(steps) != 1:
            raise ValueError(f"Rank journal mismatch in {run['id']}")
        allocation = [row["local_batch_size"] for row in step]
        if sum(allocation) < SETTINGS["global_batch_size"]:
            continue
        if not changes or allocation != changes[-1]["allocation"]:
            changes.append(
                {
                    "step": steps.pop(),
                    "version": version.pop(),
                    "allocation": allocation,
                }
            )
    write_json(folder / "allocations.json", changes)
    return len(changes) - 1


def run_series(args):
    args.out.mkdir(parents=True, exist_ok=True)
    base = args.grafana.rstrip("/")
    password = (
        args.password_file.read_text().strip()
        if args.password_file
        else getpass.getpass("Grafana password: ")
    )
    credentials = HTTPPasswordMgrWithPriorAuth()
    credentials.add_password(None, base, args.user, password, is_authenticated=True)
    opener = build_opener(HTTPBasicAuthHandler(credentials))
    kubectl = ["kubectl", "--kubeconfig", str(args.kubeconfig), "-n", args.namespace]
    production = subprocess.check_output(
        [*kubectl, "get", "deploy", "operations", "-o", "json"], text=True
    )
    settings = {**SETTINGS}
    pattern = None
    if args.test_pattern_id:
        settings["test_pattern_id"] = args.test_pattern_id
        view = request(opener, base, f"{PROXY}/read/test-patterns")
        pattern = next(
            (item for item in view["patterns"] if item["id"] == args.test_pattern_id),
            None,
        )
        if pattern is None:
            raise SystemExit("Test pattern is unavailable.")
    settings_path = args.out / "settings.json"
    if settings_path.exists() and json.loads(settings_path.read_text()) != settings:
        raise SystemExit(
            "Output already contains runs with different settings. Pick a new --out."
        )
    write_json(settings_path, settings)
    deployment = json.loads(production)
    control = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
    cpu = subprocess.check_output(
        [
            *kubectl,
            "get",
            "cm",
            "platform-settings",
            "-o",
            "jsonpath={.data.CPU_WORKER_IMAGE}",
        ],
        text=True,
    )
    images = {"operations": control, "cpu_worker": cpu}
    images_path = args.out / "images.json"
    if images_path.exists() and json.loads(images_path.read_text()) != images:
        raise SystemExit(
            "Output already contains runs with different images. Pick a new --out."
        )
    write_json(images_path, images)
    if pattern is not None:
        write_json(args.out / "test-pattern.json", pattern)
    results = []
    for method in args.methods:
        folder = args.out / method
        folder.mkdir(exist_ok=True)
        path = folder / "run.json"
        if path.exists():
            previous = json.loads(path.read_text())
            run_id = previous["id"]
        else:
            view = request(opener, base, f"{PROXY}/read/runs")
            if any(
                run["status"] in ACTIVE or run.get("cleanup_pending")
                for run in view["runs"]
            ):
                raise SystemExit("An active run or cleanup is in progress.")
            submitted = request(
                opener,
                base,
                f"{PROXY}/manage/runs",
                {**settings, "calculator": METHODS[method]},
            )
            write_json(path, submitted)
            run_id = submitted["id"]
            print(f"{method} submitted {run_id}", flush=True)
        last_status = None
        while True:
            view = request(opener, base, f"{PROXY}/read/runs")
            run = next(item for item in view["runs"] if item["id"] == run_id)
            write_json(path, run)
            status = run["status"]
            if status != last_status:
                print(f"{method} {run_id} {status}", flush=True)
                last_status = status
            if status not in ACTIVE and not run.get("cleanup_pending"):
                break
            time.sleep(10)
        if status != "complete":
            raise SystemExit(f"{method} {run_id} {status}. See {path}.")
        if run.get("test_pattern") != pattern:
            raise SystemExit(f"Unexpected test pattern in {run_id}. See {path}.")
        benchmark = run["benchmark"]
        expected_steps = SETTINGS["epochs"] * ceil(
            MNIST_TRAINING_SAMPLES / SETTINGS["global_batch_size"]
        )
        expected_samples = SETTINGS["epochs"] * MNIST_TRAINING_SAMPLES
        if (
            benchmark["observed_iterations"] != expected_steps
            or benchmark["processed_samples"] != expected_samples
        ):
            raise SystemExit(
                f"Unexpected workload or incomplete journal in {run_id}. See {path}."
            )
        changes = collect_allocations(kubectl, run, folder)
        learning = benchmark["total_learning_seconds"]
        result = {
            "method": method,
            "run_id": run_id,
            "total_run_seconds": benchmark["total_run_seconds"],
            "learning_seconds": learning,
            "profiling_seconds": benchmark["learning_prep_seconds"],
            "samples_per_learning_second": benchmark["processed_samples"] / learning,
            "samples": benchmark["processed_samples"],
            "steps": benchmark["observed_iterations"],
            "accuracy": benchmark["evaluation"].get("accuracy"),
            "redistributions": changes,
            "allocation_wait_rank_seconds": benchmark["allocation_wait_rank_seconds"],
            "gradient_sync_rank_seconds": benchmark["gradient_sync_rank_seconds"],
            "quality": benchmark["quality"],
        }
        results.append(result)
        write_json(args.out / "summary.json", results)
        with (args.out / "summary.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(result))
            writer.writeheader()
            writer.writerows(results)
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--user", default="admin")
    parser.add_argument("--password-file", type=Path)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--namespace", default="ngds")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "results")
    parser.add_argument("--test-pattern-id")
    parser.add_argument("methods", nargs="*", default=BASELINE_METHODS)
    args = parser.parse_args()
    if (
        len(set(args.methods)) != len(args.methods)
        or set(args.methods) - METHODS.keys()
    ):
        parser.error("Use distinct methods from " + ", ".join(METHODS))
    run_series(args)


if __name__ == "__main__":
    main()

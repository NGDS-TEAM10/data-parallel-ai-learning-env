import argparse
import fcntl
import io
import json
import math
import subprocess
import tarfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from report import write_report


METHODS = {
    "lbb": "paper_baselines.lbb_reference:LBBReferenceCalculator",
    "omnilearn": "paper_baselines.omnilearn_reference:OmniLearnReferenceCalculator",
    "rex": "paper_baselines.rex_reference:REXReferenceCalculator",
    "v6_rex_profile_cubic": "v6_rex_profile:V6REXProfileLBBCubic",
    "rex_confirmed": "exp1_live_calculators.rex_confirmed:REXConfirmedCalculator",
    "rex_integral": "exp1_live_calculators.rex_integral:REXIntegralCalculator",
    "rex_cusum": "exp1_live_calculators.rex_cusum:REXCUSUMCalculator",
    "rex_periodic": "exp1_live_calculators.rex_periodic:REXPeriodicCalculator",
    "fixed_batch": "fixed_batch:FixedBatchCalculator",
}
CORES = {"ngds-worker3": 3, "ngds-worker2": 1, "ngds-worker1": 1}
SETTINGS = {
    "task": "worker.tasks.mnist_task:MNISTTask",
    "device": "cpu",
    "epochs": 32,
    "global_batch_size": 768,
    "checkpoint_enabled": False,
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
EPOCH_STEPS = math.ceil(60000 / SETTINGS["global_batch_size"])
STEPS = SETTINGS["epochs"] * EPOCH_STEPS
SAMPLES = SETTINGS["epochs"] * 60000
ACTIVE = {"starting", "waiting", "running", "stopping"}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def request(base, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(4 if data is None else 1):
        try:
            with urlopen(
                Request(base + path, data, {"Content-Type": "application/json"}),
                timeout=15,
            ) as response:
                return json.load(response)
        except (URLError, OSError) as error:
            if isinstance(error, HTTPError) and error.code < 500:
                raise
            if data is not None or attempt == 3:
                raise
            time.sleep(3)


def is_active(run):
    return run["status"] in ACTIVE or run.get("cleanup_pending")


def matching(run, payload):
    return all(
        run["settings"].get(key) == value for key, value in payload.items()
    ) and (run["settings"].get("test_pattern_id") == payload.get("test_pattern_id"))


def find_trial(view, payload):
    matches = [run for run in view["runs"] if matching(run, payload)]
    if len(matches) > 1:
        raise RuntimeError(f"Duplicate eligible runs: {[run['id'] for run in matches]}")
    return matches[0] if matches else None


def get_trial(base, payload, label):
    while True:
        view = request(base, "/runs")
        if run := find_trial(view, payload):
            return run
        if any(is_active(run) for run in view["runs"]):
            time.sleep(10)
            continue
        try:
            run = request(base, "/runs", payload)
        except (URLError, OSError) as error:
            time.sleep(4)
            view = request(base, "/runs")
            if run := find_trial(view, payload):
                return run
            if (
                isinstance(error, HTTPError)
                and error.code == 400
                and any(is_active(run) for run in view["runs"])
            ):
                continue
            raise
        print(f"{label} submitted {run['id']}", flush=True)
        return run


def wait_for_trial(base, run_id):
    while True:
        run = next(r for r in request(base, "/runs")["runs"] if r["id"] == run_id)
        if not is_active(run):
            return run
        time.sleep(10)


def make_plan(patterns):
    for method in METHODS:
        yield "no-load", None, method
    methods = [method for method in METHODS if method != "fixed_batch"]
    for index, pattern in enumerate(patterns):
        offset = index % len(methods)
        for method in methods[offset:] + methods[:offset]:
            yield "load", pattern, method
        yield "load", pattern, "fixed_batch"


def capture_sources(kubectl, destination):
    archive = destination / "calculators.tar.gz"
    if not archive.exists():
        temporary = archive.with_suffix(".tmp")
        with temporary.open("wb") as stream:
            subprocess.run(
                [
                    *kubectl,
                    "exec",
                    "deploy/operations",
                    "--",
                    "tar",
                    "-czf",
                    "-",
                    "--exclude=__pycache__",
                    "-C",
                    "/implementations",
                    "paper_baselines",
                    "exp1_live_calculators",
                    "v6_rex_profile.py",
                    "fixed_batch.py",
                ],
                stdout=stream,
                check=True,
            )
        temporary.replace(archive)


def collect(kubectl, run, target, pattern):
    run_id, attempt = run["id"], run["attempt_id"]
    archive = target / "worker-metrics.tar.gz"
    temporary = archive.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        subprocess.run(
            [
                *kubectl,
                "exec",
                "deploy/operations",
                "--",
                "tar",
                "-czf",
                "-",
                "-C",
                f"/runs/{run_id}/metrics/{attempt}",
                ".",
            ],
            stdout=stream,
            check=True,
        )
    archive_rows = []
    with tarfile.open(temporary, "r:gz") as bundle:
        for rank in range(len(CORES)):
            data = bundle.extractfile(f"./rank-{rank}.jsonl")
            with io.TextIOWrapper(data, encoding="utf-8") as journal:
                archive_rows.append([json.loads(line) for line in journal])
    temporary.replace(archive)

    events = {node: {} for node in CORES}
    for event in (pattern or {}).get("events", []):
        begin, end = (
            STEPS * event[key] // 100 for key in ("start_percent", "end_percent")
        )
        events[event["node"]].update(dict.fromkeys(range(begin, end), event["id"]))
    for node, rows in zip(CORES, archive_rows, strict=True):
        actual = {
            row["global_step"]: row["test_pattern_event"]
            for row in rows
            if "test_pattern_event" in row
        }
        if [row["global_step"] for row in rows] != list(
            range(STEPS)
        ) or actual != events[node]:
            raise ValueError(f"{run_id}: incomplete or unexpected journal for {node}")
    changes = []
    for rows in zip(*archive_rows, strict=True):
        allocations = [row["local_batch_size"] for row in rows]
        if sum(allocations) == SETTINGS["global_batch_size"] and (
            not changes or allocations != changes[-1]["local_batch_sizes"]
        ):
            changes.append(
                {"step": rows[0]["global_step"], "local_batch_sizes": allocations}
            )
    write_json(target / "allocations.json", changes)
    return max(0, len(changes) - 1)


def execute_trial(kubectl, base, root, phase, pattern, method, index, total):
    pattern_name = pattern["name"] if pattern else None
    folder = (
        root / phase / f"pattern-{int(pattern_name):02d}" if pattern else root / phase
    )
    target = folder / method
    target.mkdir(parents=True, exist_ok=True)
    if (target / "result.json").exists():
        return
    payload = {**SETTINGS, "calculator": METHODS[method]}
    if pattern:
        payload["test_pattern_id"] = pattern["id"]
    label = f"[{index}/{total}] {phase}/{pattern_name or '-'}/{method}"
    run = get_trial(base, payload, label)
    run = wait_for_trial(base, run["id"])
    if run["status"] == "failed" and len(run.get("attempts", [])) == 1:
        print(f"{label} retrying {run['id']}: {run.get('detail')}", flush=True)
        request(base, f"/runs/{run['id']}/retry", {})
        run = wait_for_trial(base, run["id"])
    write_json(target / "run.json", run)
    if run["status"] == "stopped":
        raise RuntimeError(f"{label} was stopped manually")
    result = {
        "phase": phase,
        "pattern": pattern_name,
        "method": method,
        "run_id": run["id"],
        "status": run["status"],
        "detail": run.get("detail"),
    }
    if run["status"] == "complete":
        if run.get("test_pattern") != pattern or not matching(run, payload):
            raise RuntimeError(f"{label}: run settings do not match the frozen plan")
        bench = run.get("benchmark") or {}
        result["benchmark"] = bench
        try:
            result["reallocations"] = collect(kubectl, run, target, pattern)
        except (ValueError, KeyError) as error:
            result["detail"] = str(error)
        result["valid"] = (
            "reallocations" in result
            and bench.get("observed_iterations") == STEPS
            and bench.get("processed_samples") == SAMPLES
        )
    write_json(target / "result.json", result)
    print(f"{label} {run['status']}; verified={result.get('valid', False)}", flush=True)


def run_batch(kubectl, base, output, pattern_count):
    root = output / "results"
    root.mkdir(parents=True, exist_ok=True)
    view = request(base, "/runs")
    assert set(METHODS.values()) == set(view["implementations"]["calculator"])
    assert set(CORES) <= {node["name"] for node in view["nodes"]}
    patterns = [
        p for p in view["test_patterns"] if p["name"] in {str(i) for i in range(30)}
    ]
    patterns.sort(key=lambda p: int(p["name"]))
    assert [p["name"] for p in patterns] == [str(i) for i in range(30)]
    deployment = json.loads(
        subprocess.check_output([*kubectl, "get", "deploy/operations", "-o", "json"])
    )
    platform = json.loads(
        subprocess.check_output([*kubectl, "get", "cm/platform-settings", "-o", "json"])
    )
    config = {
        "settings": SETTINGS,
        "methods": METHODS,
        "patterns": patterns,
        "control_image": deployment["spec"]["template"]["spec"]["containers"][0][
            "image"
        ],
        "worker_image": platform["data"]["CPU_WORKER_IMAGE"],
        "paper_reference_commit": "32dd2c665d1231e9a0fe9b50e92d9d5a6d75b982",
        "steps": STEPS,
        "samples": SAMPLES,
    }
    manifest = root / "config.json"
    if manifest.exists():
        frozen = json.loads(manifest.read_text())
        if "uniform_load_patterns" in frozen:
            config["uniform_load_patterns"] = frozen["uniform_load_patterns"]
        assert frozen == config, "Experiment settings changed"
    else:
        write_json(manifest, config)
    for pattern in patterns:
        write_json(root / "patterns" / f"{int(pattern['name']):02d}.json", pattern)
    capture_sources(kubectl, root)
    selected_patterns = patterns[:pattern_count]
    plan = {
        "no_load_trials": len(METHODS),
        "load_trials": pattern_count * len(METHODS),
        "load_patterns": [pattern["name"] for pattern in selected_patterns],
    }
    plan_path = root / "plan.json"
    if not plan_path.exists() or json.loads(plan_path.read_text()) != plan:
        (root / "COMPLETE").unlink(missing_ok=True)
        (output / "REPORT.md").unlink(missing_ok=True)
        write_json(plan_path, plan)
    total = plan["no_load_trials"] + plan["load_trials"]
    print(
        f"Exp2 plan: {len(METHODS)} no-load and {plan['load_trials']} load trials",
        flush=True,
    )
    for index, (phase, pattern, method) in enumerate(make_plan(selected_patterns), 1):
        execute_trial(kubectl, base, root, phase, pattern, method, index, total)
        write_report(output, total, METHODS)
    (root / "COMPLETE").touch()
    print(f"Exp2 finished: {total} scheduled trials", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18082)
    parser.add_argument("--pattern-count", type=int, choices=range(1, 31), default=10)
    parser.add_argument(
        "--kubectl-prefix", nargs="+", default=["/usr/local/bin/k3s", "kubectl"]
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    kubectl = [*args.kubectl_prefix, "-n", "ngds"]
    base = f"http://127.0.0.1:{args.port}"
    with (args.output / ".runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        forward = subprocess.Popen(
            [
                *kubectl,
                "port-forward",
                "--address",
                "127.0.0.1",
                "service/operations",
                f"{args.port}:8080",
            ],
            stdout=subprocess.DEVNULL,
        )
        try:
            request(base, "/healthz")
            run_batch(kubectl, base, args.output, args.pattern_count)
        finally:
            forward.terminate()
            forward.wait()


if __name__ == "__main__":
    main()

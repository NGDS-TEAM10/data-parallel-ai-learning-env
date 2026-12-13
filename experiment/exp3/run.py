import argparse
import fcntl
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "exp2"))
import run as engine
from report import METRICS, write_csv


KUBECTL = ["/usr/local/bin/k3s", "kubectl"]
NGDS = [*KUBECTL, "-n", "ngds"]
PHASE_ONE = {
    "rex": "paper_baselines.rex_reference:REXReferenceCalculator",
    "confirmed": "exp1_live_calculators.rex_confirmed:REXConfirmedCalculator",
    "cusum": "exp1_live_calculators.rex_cusum:REXCUSUMCalculator",
    "integral": "exp1_live_calculators.rex_integral:REXIntegralCalculator",
    "periodic": "exp1_live_calculators.rex_periodic:REXPeriodicCalculator",
    "rex_v6_1step": "exp2_rex_v6.rex_v6:REXV6Calculator",
    "rex_v6_4steps": "exp2_rex_v6.rex_v6:REXV6FourStepCalculator",
    "rex_v6_4step_evaluation": "exp2_rex_v6.rex_v6:REXV6FourStepEvaluationCalculator",
}
PHASE_TWO = {
    "rex": PHASE_ONE["rex"],
    "lbb": "paper_baselines.lbb_reference:LBBReferenceCalculator",
    "omnilearn": "paper_baselines.omnilearn_reference:OmniLearnReferenceCalculator",
    "v6_cubic": "v6_rex_profile:V6REXProfileLBBCubic",
    "v6_best": "v6_best:V6REXBestDetectorCalculator",
    "v6_confirmed": "v6_rex_confirmed_upload:V6REXConfirmedCalculator",
    "v6_confirmed_1step_correction": (
        "v6_rex_confirmed_correction_variants_upload:V6REXConfirmedOneStepCorrectionCalculator"
    ),
    "v6_confirmed_no_correction": (
        "v6_rex_confirmed_correction_variants_upload:V6REXConfirmedNoCorrectionCalculator"
    ),
}
MIN_VM_FREE_BYTES = 8 * 1024**3


def kube(args, namespace=False):
    return subprocess.check_output(
        [*(NGDS if namespace else KUBECTL), "--request-timeout=20s", *args],
        timeout=30,
    )


def health_block(root):
    if (root / "host-pressure.pause").exists():
        return "Mac host disk or memory guard is active"
    free = shutil.disk_usage(root).free
    if free < MIN_VM_FREE_BYTES:
        return f"Manager disk free {free / 1024**3:.2f} GiB"
    nodes = json.loads(kube(["get", "nodes", "-o", "json"]))["items"]
    observed = {
        n["metadata"]["name"]: {
            c["type"]: c["status"] for c in n["status"]["conditions"]
        }
        for n in nodes
    }
    for name in ("ngds-manager", *engine.CORES):
        status = observed.get(name, {})
        if status.get("Ready") != "True" or any(
            status.get(key) != "False"
            for key in ("DiskPressure", "MemoryPressure", "PIDPressure")
        ):
            return f"{name} conditions {status}"
    return None


def ready(root):
    previous = None
    while True:
        try:
            blocked = health_block(root)
        except (subprocess.SubprocessError, OSError) as error:
            blocked = f"Unable to check Kubernetes: {error}"
        if not blocked:
            if previous:
                print("Health guard cleared", flush=True)
            return
        if blocked != previous:
            print(f"Health guard paused next submission: {blocked}", flush=True)
            previous = blocked
        time.sleep(30)


def frozen_inputs(root, base, prefix, methods, input_patterns, settings, plan, suite):
    view = engine.request(base, "/runs")
    available = set(view["implementations"]["calculator"])
    missing = set(methods.values()) - available
    if missing:
        raise ValueError(f"Missing implementations: {sorted(missing)}")
    live_patterns = {p["name"]: p for p in view["test_patterns"]}
    for key, saved in input_patterns.items():
        if live_patterns.get(key) != saved:
            raise ValueError(f"Stored pattern {key} differs from Exp3 input")
    deployment = json.loads(kube(["get", "deploy", "operations", "-o", "json"], True))
    image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
    worker = json.loads(kube(["get", "cm", "platform-settings", "-o", "json"], True))
    source = root / "results" / suite / "calculators.tar.gz"
    source.parent.mkdir(parents=True, exist_ok=True)
    payload = kube(
        [
            "exec",
            "deploy/operations",
            "--",
            "tar",
            "-czf",
            "-",
            "-C",
            "/implementations",
            prefix,
            "worker/tasks/mnist_task.py",
        ],
        True,
    )
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as package:
        source_hashes = {
            m.name: hashlib.sha256(package.extractfile(m).read()).hexdigest()
            for m in package.getmembers()
            if m.isfile() and not m.name.endswith(".pyc")
        }
    manifest = {
        "suite": suite,
        "settings": settings,
        "methods": methods,
        "plan": plan,
        "control_image": image,
        "worker_image": worker["data"]["CPU_WORKER_IMAGE"],
        "source_sha256": source_hashes,
        "patterns": input_patterns,
    }
    target = source.with_name("manifest.json")
    if target.exists():
        if json.loads(target.read_text()) != manifest:
            raise ValueError(f"Frozen source, pattern, or image drift for {suite}")
    else:
        source.write_bytes(payload)
        engine.write_json(target, manifest)


def concatenate_report(suite_root):
    rows = []
    for path in sorted(suite_root.glob("**/result.json")):
        item = json.loads(path.read_text())
        if not item.get("valid"):
            continue
        rows.append(
            {
                "condition": item.get("pattern") or "no-load",
                "method": item["method"],
                "run_id": item["run_id"],
                "reallocations": item["reallocations"],
                **{key: item["benchmark"].get(key) for key in METRICS},
            }
        )
    if rows:
        write_csv(suite_root / "individual.csv", rows)


def verify_trace(path, method, validation):
    with tarfile.open(path, "r:gz") as archive:
        with archive.extractfile("./coordinator-decisions.jsonl") as stream:
            rows = [json.loads(line) for line in stream]
    evaluations = [row for row in rows if row.get("event") == "evaluation"]
    ready_rows = [r for r in evaluations if r.get("inputs_ready")]
    if not ready_rows:
        raise ValueError(f"Calculator reached no ready evaluation: {method}")
    observed = {
        "rows": len(rows),
        "evaluations": len(evaluations),
        "ready": len(ready_rows),
    }
    if method == "rex":
        tests = [
            event
            for row in ready_rows
            for event in row["calculator_diagnostics"]["gate"]["events"]
            if event["event"] == "mann_whitney" and event["long_window"] == 80
        ]
        if not tests:
            raise ValueError("Reference REX did not evaluate its 80-step window")
        observed["long_window"] = 80
        observed["mann_whitney_tests"] = len(tests)
        observed["positive_tests"] = sum(event["detected"] for event in tests)
    if method == "rex_v6_4step_evaluation":
        steps = [row["source_step"] for row in evaluations]
        if any((step + 1) % 4 for step in steps):
            raise ValueError(f"Unexpected evaluation cadence: {steps[:20]}")
        observed["first_evaluation_step"] = steps[0]
    if method == "v6_best":
        selected = [
            event
            for row in ready_rows
            for event in (row["calculator_diagnostics"].get("allocation") or {}).get(
                "events", []
            )
            if event["event"] == "selected_detector"
        ]
        if not selected:
            raise ValueError("The integrated V6 detector did not run")
        observed["selected_detector"] = selected[0]["detector"]
        observed["detecting_evaluations"] = sum(event["changed"] for event in selected)
    engine.write_json(validation, observed)


def exclude_rejected_runs(root, stage, plan, replacement):
    excluded_file = stage / "replaced-runs.json"
    excluded = json.loads(excluded_file.read_text()) if excluded_file.exists() else {}
    if replacement is not None:
        condition, method = replacement
        if (condition, method) not in plan:
            raise ValueError(f"Unknown trial {condition}/{method}")
        trial = stage / ("no-load" if condition == "no-load" else "load")
        if condition != "no-load":
            trial /= f"pattern-{int(condition):02d}"
        trial /= method
        result_path = trial / "result.json"
        key = f"{condition}/{method}"
        if result_path.is_file():
            row = json.loads(result_path.read_text())
            if row.get("valid"):
                raise ValueError(f"Trial {key} already has a valid result")
            run_id = row["run_id"]
            target = (
                root / "results" / "rejected" / stage.name / condition / method / run_id
            )
            if target.exists():
                raise FileExistsError(target)
            excluded[key] = sorted({*excluded.get(key, []), run_id})
            engine.write_json(excluded_file, excluded)
            target.parent.mkdir(parents=True, exist_ok=True)
            trial.rename(target)
            print(
                f"Archived invalid trial {run_id}; starting {key} with a new run ID",
                flush=True,
            )
        elif key not in excluded:
            raise ValueError(f"No invalid trial to replace for {key}")
    ids = {run_id for entries in excluded.values() for run_id in entries}
    if ids:
        original = engine.find_trial

        def match_preserving_previous_attempts(view, payload):
            return original(
                {**view, "runs": [r for r in view["runs"] if r["id"] not in ids]},
                payload,
            )

        engine.find_trial = match_preserving_previous_attempts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "suite", choices=("preflight", "stage1", "preflight-v6", "stage2")
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18093)
    parser.add_argument("--replace-invalid", nargs=2, metavar=("CONDITION", "METHOD"))
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    stage = root / "results" / args.suite
    stage.mkdir(parents=True, exist_ok=True)
    inputs = Path(__file__).with_name("inputs") / "patterns"
    patterns = {
        str(i): json.loads((inputs / f"{i:02d}.json").read_text()) for i in range(10)
    }
    pilot = args.suite.startswith("preflight")
    stage_two = args.suite in ("preflight-v6", "stage2")
    settings = {
        **engine.SETTINGS,
        "checkpoint_enabled": False,
        "global_batch_size": 750,
        "epochs": 3 if pilot else 32,
        "record_decision_trace": pilot,
    }
    engine.SETTINGS = settings
    engine.EPOCH_STEPS = 80
    engine.STEPS = settings["epochs"] * engine.EPOCH_STEPS
    engine.SAMPLES = settings["epochs"] * 60000
    methods = PHASE_TWO if stage_two else PHASE_ONE
    if args.suite == "preflight":
        methods = {
            key: methods[key] for key in ("rex", "confirmed", "rex_v6_4step_evaluation")
        }
        plan = [("7", method) for method in methods]
    elif args.suite == "preflight-v6":
        methods = {key: methods[key] for key in ("v6_cubic", "v6_best")}
        plan = [("7", method) for method in methods]
    else:
        names = list(methods)
        plan = []
        for i, condition in enumerate(["no-load", *map(str, range(10))]):
            offset = i % len(names)
            order = names[offset:] + names[:offset]
            plan.extend((condition, method) for method in order)
    prefix = "exp3_stage2_calculators" if stage_two else "exp3_calculators"
    engine.METHODS = {key: prefix + "." + spec for key, spec in methods.items()}
    with (root / "scheduler.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        dependency = {
            "stage1": "preflight",
            "preflight-v6": "stage1",
            "stage2": "preflight-v6",
        }
        if required := dependency.get(args.suite):
            prior = root / "results" / required
            if not (prior / "COMPLETE").is_file():
                raise RuntimeError(f"Complete {prior.name} before {args.suite}")
        with (stage / "port-forward.log").open("ab") as forward_log:
            forward = subprocess.Popen(
                [
                    *NGDS,
                    "port-forward",
                    "--address",
                    "127.0.0.1",
                    "service/operations",
                    f"{args.port}:8080",
                ],
                stdout=forward_log,
                stderr=subprocess.STDOUT,
            )
            try:
                base = f"http://127.0.0.1:{args.port}"
                engine.request(base, "/healthz")
                frozen_inputs(
                    root,
                    base,
                    prefix,
                    engine.METHODS,
                    patterns,
                    settings,
                    [list(trial) for trial in plan],
                    args.suite,
                )
                exclude_rejected_runs(root, stage, plan, args.replace_invalid)
                destination = root / "results" / args.suite
                for index, (condition, method) in enumerate(plan, 1):
                    pattern = patterns.get(condition)
                    section = "load" if pattern else "no-load"
                    trial = destination / section
                    if pattern:
                        trial /= f"pattern-{int(condition):02d}"
                    trial /= method
                    if not (trial / "result.json").exists():
                        ready(root)
                    engine.execute_trial(
                        NGDS,
                        base,
                        destination,
                        section,
                        pattern,
                        method,
                        index,
                        len(plan),
                    )
                    result = json.loads((trial / "result.json").read_text())
                    concatenate_report(stage)
                    if not result.get("valid"):
                        raise ValueError(
                            f"Invalid trial {condition}/{method}: {result.get('detail')}"
                        )
                    if pilot:
                        verify_trace(
                            trial / "worker-metrics.tar.gz",
                            method,
                            trial / "trace-check.json",
                        )
                (stage / "COMPLETE").write_text(f"{len(plan)} valid trials\n")
            finally:
                forward.terminate()
                forward.wait(timeout=10)


if __name__ == "__main__":
    main()

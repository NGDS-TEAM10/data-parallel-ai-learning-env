import argparse
import fcntl
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import time

import run
from report import write_report


COMMIT = "c01e02e1f357b9ea379843bf00974431d72ede73"
METHODS = {
    "rex_v6_1step": "exp2_rex_v6.rex_v6:REXV6Calculator",
    "rex_v6_4steps": "exp2_rex_v6.rex_v6:REXV6FourStepCalculator",
}
CONFIRMED_NAME = "v6_rex_confirmed_upload"
CONFIRMED = {CONFIRMED_NAME: "v6_rex_confirmed_upload:V6REXConfirmedCalculator"}
CORRECTION_SOURCE = "v6_rex_confirmed_correction_variants_upload"
CORRECTIONS = {
    "v6_confirmed_one_step_correction": f"{CORRECTION_SOURCE}:V6REXConfirmedOneStepCorrectionCalculator",
    "v6_confirmed_no_correction": f"{CORRECTION_SOURCE}:V6REXConfirmedNoCorrectionCalculator",
}
PACKAGE = "exp2_rex_v6"
CONTROL = ["exec", "deploy/operations", "--"]


def verify(kubectl, base, root):
    frozen = json.loads((root / "config.json").read_text())
    if frozen["settings"] != run.SETTINGS:
        raise RuntimeError("Training settings differ from Exp2")
    view = run.request(base, "/runs")
    calculators = set(view["implementations"]["calculator"])
    if not set(METHODS.values()) <= calculators:
        raise RuntimeError("The two REX v6 calculators must be registered first")
    current = {pattern["id"]: pattern for pattern in view["test_patterns"]}
    patterns = frozen["patterns"][:10]
    if [p["name"] for p in patterns] != list(map(str, range(10))) or any(
        current.get(pattern["id"]) != pattern for pattern in patterns
    ):
        raise RuntimeError("Stored test patterns differ from the Exp2 patterns 0–9")
    for resource, key, field in (
        ("deploy/operations", "{.spec.template.spec.containers[0].image}", "control_image"),
        ("cm/platform-settings", "{.data.CPU_WORKER_IMAGE}", "worker_image"),
    ):
        value = subprocess.check_output(
            [*kubectl, "get", resource, "-o", f"jsonpath={key}"], text=True
        )
        if value != frozen[field]:
            raise RuntimeError(f"Exp2 image mismatch for {resource}")
    return frozen, patterns


def record_sources(kubectl, root, frozen, patterns):
    data = subprocess.check_output(
        [*kubectl, *CONTROL, "tar", "-czf", "-", "--exclude=__pycache__", "-C", "/implementations", PACKAGE]
    )
    source = Path(__file__).with_name(PACKAGE)
    checksums = {
        name: hashlib.sha256((source / name).read_bytes()).hexdigest()
        for name in ("__init__.py", "_benchmark.py", "rex.py", "rex_v6.py")
    }
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        deployed = {
            Path(member.name).name: hashlib.sha256(archive.extractfile(member).read()).hexdigest()
            for member in archive
            if member.isfile()
        }
    if deployed != checksums:
        raise RuntimeError("Deployed calculator sources differ from the pinned sources")
    manifest_path = root / "rex-v6-detection.json"
    archive_path = root / "rex-v6-calculators.tar.gz"
    manifest = {
        "source_commit": COMMIT,
        "methods": METHODS,
        "settings": frozen["settings"],
        "control_image": frozen["control_image"],
        "worker_image": frozen["worker_image"],
        "pattern_ids": [p["id"] for p in patterns],
        "source_sha256": checksums,
        "planned_runs": 22,
    }
    if manifest_path.exists() and json.loads(manifest_path.read_text()) != manifest:
        raise RuntimeError("The frozen REX v6 extension manifest changed")
    if not manifest_path.exists() or not archive_path.exists():
        temporary = archive_path.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(archive_path)
        run.write_json(manifest_path, manifest)


def record_confirmed_source(kubectl, root, frozen, patterns):
    content = subprocess.check_output(
        [*kubectl, *CONTROL, "cat", f"/implementations/{CONFIRMED_NAME}.py"]
    )
    compile(content, CONFIRMED_NAME, "exec")
    archive = root / "v6-rex-confirmed-source.py"
    manifest_path = root / "v6-rex-confirmed.json"
    manifest = {
        "methods": CONFIRMED,
        "source_sha256": hashlib.sha256(content).hexdigest(),
        "settings": frozen["settings"],
        "control_image": frozen["control_image"],
        "worker_image": frozen["worker_image"],
        "pilot_pattern": patterns[0]["id"],
        "pattern_ids": [patterns[0]["id"], patterns[9]["id"]],
        "planned_runs": 3,
    }
    if manifest_path.exists() and json.loads(manifest_path.read_text()) != manifest:
        raise RuntimeError("The frozen V6 REX Confirmed implementation changed")
    if not archive.exists():
        temporary = archive.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(archive)
    if archive.read_bytes() != content:
        raise RuntimeError("V6 REX Confirmed source snapshot changed")
    run.write_json(manifest_path, manifest)


def record_correction_sources(kubectl, root, frozen, pattern):
    content = subprocess.check_output(
        [*kubectl, *CONTROL, "cat", f"/implementations/{CORRECTION_SOURCE}.py"]
    )
    file = root / "v6-rex-confirmed-corrections-source.py"
    pin = root / "v6-rex-confirmed-corrections.json"
    manifest = {
        "methods": CORRECTIONS,
        "source_sha256": hashlib.sha256(content).hexdigest(),
        "settings": frozen["settings"],
        "control_image": frozen["control_image"],
        "worker_image": frozen["worker_image"],
        "pattern_ids": [pattern["id"]],
        "planned_runs": 2,
        "no_load": False,
    }
    if pin.exists() and json.loads(pin.read_text()) != manifest:
        raise RuntimeError("The Confirmed correction variants changed")
    if not file.exists():
        temporary = file.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(file)
    if file.read_bytes() != content:
        raise RuntimeError("The Confirmed correction source snapshot changed")
    run.write_json(pin, manifest)


def update_extension_report(output, frozen):
    root = output / "results"
    methods = dict(frozen["methods"])
    total = 99
    for name in (
        "rex-v6-detection.json",
        "v6-rex-confirmed.json",
        "v6-rex-confirmed-corrections.json",
    ):
        manifest = root / name
        if manifest.exists():
            extension = json.loads(manifest.read_text())
            methods.update(extension["methods"])
            total += extension["planned_runs"]
    write_report(output, total, methods)


def repeat_v6_cubic(kubectl, base, root, frozen, pattern):
    target = root / "diagnostics" / "v6-cubic-repeat-pattern-00"
    plans = target / "request.json"
    summary = target / "diagnostic-result.json"
    if summary.exists():
        return
    payload = {
        **run.SETTINGS,
        "calculator": frozen["methods"]["v6_rex_profile_cubic"],
        "test_pattern_id": pattern["id"],
    }
    while True:
        view = run.request(base, "/runs")
        if not plans.exists():
            run.write_json(plans, {
                "settings": payload,
                "prior_ids": [r["id"] for r in view["runs"] if run.matching(r, payload)],
            })
        plan = json.loads(plans.read_text())
        if plan["settings"] != payload:
            raise RuntimeError("The V6 Cubic repeat settings have changed")
        matches = [
            r for r in view["runs"]
            if run.matching(r, payload) and r["id"] not in plan["prior_ids"]
        ]
        if len(matches) > 1:
            raise RuntimeError("More than one V6 Cubic repeat matched the diagnostic plan")
        if matches:
            repeat = matches[0]
            break
        if any(run.is_active(r) for r in view["runs"]):
            time.sleep(5)
            continue
        repeat = run.request(base, "/runs", payload)
        print(f"[diagnostic] load/0/v6_cubic_repeat submitted {repeat['id']}", flush=True)
        break
    repeat = run.wait_for_trial(base, repeat["id"])
    run.write_json(target / "run.json", repeat)
    verified = False
    if repeat["status"] == "complete":
        if repeat.get("test_pattern") != pattern or not run.matching(repeat, payload):
            raise RuntimeError("Unexpected settings for the V6 Cubic repeat")
        reallocations = run.collect(kubectl, repeat, target, pattern)
        benchmark = repeat["benchmark"]
        verified = (
            benchmark.get("observed_iterations") == run.STEPS
            and benchmark.get("processed_samples") == run.SAMPLES
        )
        run.write_json(
            summary,
            {
                "run_id": repeat["id"],
                "status": repeat["status"],
                "pattern": "0",
                "benchmark": benchmark,
                "valid": verified,
                "reallocations": reallocations,
            },
        )
    print(f"[diagnostic] load/0/v6_cubic_repeat {repeat['status']}; verified={verified}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18083)
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--four-steps-first", action="store_true")
    parser.add_argument("--with-v6-confirmed", action="store_true")
    parser.add_argument("--with-correction-variants", action="store_true")
    parser.add_argument("--repeat-v6-cubic", action="store_true")
    args = parser.parse_args()
    root = args.output / "results"
    if args.report_only:
        config = json.loads((root / "config.json").read_text())
        update_extension_report(args.output, config)
        return
    kubectl = ["/usr/local/bin/k3s", "kubectl", "-n", "ngds"]
    base = f"http://127.0.0.1:{args.port}"
    with (args.output / ".runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        forward = subprocess.Popen(
            [*kubectl, "port-forward", "--address", "127.0.0.1", "service/operations", f"{args.port}:8080"],
            stdout=subprocess.DEVNULL,
        )
        try:
            run.request(base, "/healthz")
            frozen, patterns = verify(kubectl, base, root)
            record_sources(kubectl, root, frozen, patterns)
            run.METHODS = dict(METHODS)
            trials = [("no-load", None, method) for method in METHODS]
            for index, pattern in enumerate(patterns):
                order = tuple(METHODS)
                for method in order if index % 2 == 0 else order[::-1]:
                    trials.append(("load", pattern, method))
            if args.with_v6_confirmed:
                record_confirmed_source(kubectl, root, frozen, patterns)
                run.METHODS = METHODS | CONFIRMED
                trials.extend(
                    [("load", pattern, CONFIRMED_NAME) for pattern in (patterns[0], patterns[9])]
                    + [("no-load", None, CONFIRMED_NAME)]
                )
            if args.with_correction_variants:
                record_correction_sources(kubectl, root, frozen, patterns[0])
                run.METHODS.update(CORRECTIONS)
                trials.extend(("load", patterns[0], method) for method in CORRECTIONS)
            if args.repeat_v6_cubic:
                trials.append(("diagnostic", patterns[0], "v6_cubic_repeat"))
            if (
                args.four_steps_first or args.with_v6_confirmed
                or args.with_correction_variants or args.repeat_v6_cubic
            ):
                active = [
                    item for item in run.request(base, "/runs")["runs"]
                    if run.is_active(item)
                ]
                def priority(trial):
                    phase, pattern, method = trial
                    if phase == "diagnostic":
                        return 1
                    payload = {**run.SETTINGS, "calculator": run.METHODS[method]}
                    if pattern:
                        payload["test_pattern_id"] = pattern["id"]
                    in_progress = any(run.matching(item, payload) for item in active)
                    pilot = method == CONFIRMED_NAME and pattern == patterns[0]
                    normal_order = {
                        "rex_v6_4steps": 2,
                        "rex_v6_1step": 3,
                        CONFIRMED_NAME: 4,
                    }
                    if in_progress:
                        return 0
                    if method in CORRECTIONS:
                        return 2
                    if pilot:
                        return 3
                    return normal_order[method] + 2

                trials.sort(key=priority)
            for index, (phase, pattern, method) in enumerate(trials, 1):
                if phase == "diagnostic":
                    repeat_v6_cubic(kubectl, base, root, frozen, pattern)
                    continue
                run.execute_trial(
                    kubectl, base, root, phase, pattern, method, index, len(trials)
                )
                update_extension_report(args.output, frozen)
        finally:
            forward.terminate()
            forward.wait()


if __name__ == "__main__":
    main()

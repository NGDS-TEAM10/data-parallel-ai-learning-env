import argparse
import hashlib
import io
import json
from pathlib import Path
from statistics import mean, median
import subprocess
import tarfile
import tempfile

from run import NGDS, PHASE_ONE
from report import METRICS, write_csv


TIME = "total_learning_seconds"
BASE = "exp3_calculators"
INTEGRATED = "exp3_stage2_calculators"


def read_results(stage):
    manifest = json.loads((stage / "manifest.json").read_text())
    rows = [
        json.loads(path.read_text()) for path in sorted(stage.glob("**/result.json"))
    ]
    valid = {
        (r["pattern"] or "no-load", r["method"]): r for r in rows if r.get("valid")
    }
    required = {tuple(item) for item in manifest["plan"]}
    if set(valid) != required:
        raise ValueError(f"{stage.name}: missing or extra runs {required ^ set(valid)}")
    return manifest, valid


def select_winner(stage, output):
    manifest, rows = read_results(stage)
    base = rows["no-load", "rex"]["benchmark"][TIME]
    candidates = []
    for method in PHASE_ONE.keys() - {"rex"}:
        deltas = []
        for pattern in map(str, range(10)):
            reference = rows[pattern, "rex"]["benchmark"][TIME]
            elapsed = rows[pattern, method]["benchmark"][TIME]
            deltas.append(100 * (reference - elapsed) / reference)
        overhead = 100 * (rows["no-load", method]["benchmark"][TIME] - base) / base
        candidates.append(
            {
                "method": method,
                "calculator": manifest["methods"][method],
                "median_load_improvement_pct": median(deltas),
                "mean_load_improvement_pct": mean(deltas),
                "load_wins": sum(delta > 0 for delta in deltas),
                "no_load_overhead_pct": overhead,
                "eligible": sum(delta > 0 for delta in deltas) > 5 and overhead <= 5,
            }
        )
    ranked = sorted(
        candidates,
        key=lambda item: (
            item["eligible"],
            item["median_load_improvement_pct"],
            item["load_wins"],
            -item["no_load_overhead_pct"],
            item["method"],
        ),
        reverse=True,
    )
    outcome = {
        "rule": "Prefer a majority of load wins and at most 5% unloaded overhead; then maximize median paired improvement.",
        "exploratory": not ranked[0]["eligible"],
        "winner": ranked[0],
        "candidates": ranked,
    }
    if output.exists():
        if json.loads(output.read_text()) != outcome:
            raise ValueError("Frozen winner changed")
    else:
        output.write_text(json.dumps(outcome, indent=2) + "\n")
    return outcome


def install_integration(stage, output, selection):
    install = """
set -eu
cd /implementations
if test -d exp3_stage2_calculators; then
    exit 3
fi
stage=$(mktemp -d .exp3-stage2.XXXXXX)
trap 'rm -r -- "$stage"' EXIT
tar -xzf - -C "$stage"
chmod 755 "$stage/exp3_stage2_calculators"
mv "$stage/exp3_stage2_calculators" exp3_stage2_calculators
"""
    adapter = Path(__file__).with_name("v6_best.py")
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        with tarfile.open(stage / "calculators.tar.gz") as archive:
            source_members = (
                member
                for member in archive
                if not any(
                    part.startswith("._") or part == "__pycache__"
                    for part in Path(member.name).parts
                )
            )
            archive.extractall(base, members=source_members, filter="data")
        target = base / INTEGRATED
        (base / BASE).rename(target)
        cubic = target / "v6_rex_profile.py"
        cubic.write_text(
            cubic.read_text().replace(f"from {BASE}.", f"from {INTEGRATED}.")
        )
        winner = selection["winner"]["calculator"].replace(BASE, INTEGRATED, 1)
        (target / "_winner.py").write_text(f"WINNER = {winner!r}\n")
        (target / "v6_best.py").write_bytes(adapter.read_bytes())
        files = sorted(target.rglob("*.py"))
        for path in files:
            compile(path.read_bytes(), str(path), "exec")
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            archive.add(target, arcname=INTEGRATED)
        digest = {
            str(p.relative_to(target)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files
        }
        bundle = output / "stage2-sources.tar.gz"
        hashes = output / "stage2-source-sha256.json"
        if hashes.exists():
            if json.loads(hashes.read_text()) != digest or not bundle.is_file():
                raise ValueError("Stage two source preparation changed")
        else:
            bundle.write_bytes(payload.getvalue())
            hashes.write_text(json.dumps(digest, indent=2) + "\n")
        cmd = [*NGDS, "exec", "-i", "deploy/operations", "--"]
        installation = subprocess.run(
            cmd + ["sh", "-c", install], input=payload.getvalue(), check=False
        )
        if installation.returncode not in (0, 3):
            installation.check_returncode()
        validation = (
            "import hashlib,json,sys; from pathlib import Path; "
            "from calculator.api import AllocationCalculator; "
            "from calculator.validation import profile_for; "
            "from implementations import load_implementation; "
            f"root=Path('/implementations/{INTEGRATED}'); "
            "assert all(hashlib.sha256((root/n).read_bytes()).hexdigest()==h "
            "for n,h in json.load(sys.stdin).items()); "
            f"base=load_implementation('{INTEGRATED}.v6_rex_profile:V6REXProfileLBBCubic',AllocationCalculator); "
            f"new=load_implementation('{INTEGRATED}.v6_best:V6REXBestDetectorCalculator',AllocationCalculator); "
            "assert profile_for(base)['evaluation_policy']==profile_for(new)['evaluation_policy']; "
            "assert profile_for(base)['requirements']==profile_for(new)['requirements']; "
            "assert base.choose_allocation.__func__ is new.choose_allocation.__func__; "
            "print(type(new.selected_detector).__name__)"
        )
        subprocess.run(
            cmd + ["python", "-c", validation],
            input=json.dumps(digest).encode(),
            check=True,
        )


def render(stage, control):
    manifest, records = read_results(stage)
    lines = [
        f"## {stage.name}",
        "",
        "| 구분 | Calculator | 학습 준비 (s) | 학습 (s) | 계산 부하 (core·s) | CPU 불균형 | 계산 시간 불균형 (s²) | 재배분 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    file_rows = []
    for key, method in manifest["methods"].items():
        for loaded in (False, True):
            label = "부하" if loaded else "무부하"
            rows = [
                item
                for (p, k), item in records.items()
                if key == k and (p != "no-load") == loaded
            ]
            aggregates = {}
            for metric in METRICS:
                values = [r["benchmark"].get(metric) for r in rows]
                values = [v for v in values if isinstance(v, (int, float))]
                aggregates[metric] = mean(values) if values else None
            reallocations = mean(r["reallocations"] for r in rows)
            file_rows.append(
                {
                    "condition": label,
                    "method": key,
                    "calculator": method,
                    "count": len(rows),
                    **aggregates,
                    "reallocations": reallocations,
                }
            )
            fields = " | ".join(
                f"{value:.6g}" if value is not None else "—"
                for value in aggregates.values()
            )
            lines.append(f"| {label} | {method} | {fields} | {reallocations:.1f} |")
    write_csv(stage / "benchmark-means.csv", file_rows)
    lines += [
        "",
        f"패턴별 학습 시간은 {control}과 대응시켰다. 음수는 비교군이 더 빠르다.",
        "",
        "| 방법 | 대응 차이 중앙값 (s) | 더 빠른 패턴 |",
        "| --- | ---: | ---: |",
    ]
    paired = []
    for key in manifest["methods"]:
        if key == control:
            continue
        for pattern in map(str, range(10)):
            baseline = records[pattern, control]["benchmark"][TIME]
            elapsed = records[pattern, key]["benchmark"][TIME]
            paired.append(
                {
                    "pattern": pattern,
                    "method": key,
                    "reference": control,
                    "reference_seconds": baseline,
                    "method_seconds": elapsed,
                    "delta_seconds": elapsed - baseline,
                    "delta_pct": 100 * (elapsed - baseline) / baseline,
                }
            )
        values = [r["delta_seconds"] for r in paired if r["method"] == key]
        lines.append(
            f"| {key} | {median(values):.2f} | {sum(v < 0 for v in values)}/{len(values)} |"
        )
    write_csv(stage / "paired-learning-time.csv", paired)
    return lines + [""]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "report"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    results = args.root / "results"
    stage_one = results / "stage1"
    if not (stage_one / "COMPLETE").is_file():
        raise RuntimeError("Stage one is not complete")
    selected = select_winner(stage_one, results / "selection.json")
    if args.action == "prepare":
        install_integration(stage_one, results, selected)
    lines = [
        "# Exp3 REX 감지와 V6 통합",
        "",
        "MNIST CPU 32 epoch, 전역 배치 750, 체크포인트 꺼짐. CPU·스레드 할당은 3/1/1이다.",
        "무부하와 패턴 0~9에서 방법별 실행 순서를 순환했다. 새 패턴에 대한 검증에는 별도 실험이 필요하다.",
        "",
        f"선정 감지 로직은 **{selected['winner']['method']}**이다.",
        *(
            [
                "무부하/부하 선발 기준을 동시에 충족한 후보가 없어 통합 비교를 탐색적으로 해석한다."
            ]
            if selected["exploratory"]
            else []
        ),
        "",
        *render(stage_one, "rex"),
    ]
    stage_two = results / "stage2"
    if (stage_two / "COMPLETE").is_file():
        lines.extend(render(stage_two, "v6_cubic"))
    temporary = results / "REPORT.tmp"
    temporary.write_text("\n".join(lines) + "\n")
    temporary.replace(results / "REPORT.md")


if __name__ == "__main__":
    main()

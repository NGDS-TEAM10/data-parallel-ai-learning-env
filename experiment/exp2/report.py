import csv
import json
import math
from pathlib import Path
from statistics import mean

METRICS = {
    "learning_prep_seconds": ("Learning Prep Time (s)", 3),
    "total_learning_seconds": ("Total Learning Time (s)", 3),
    "total_computing_load_core_seconds": ("Total Computing Load (core·s)", 3),
    "node_load_imbalance": ("Node Load Imbalance", 6),
    "node_computing_time_imbalance": ("Node Computing Time Imbalance (s²)", 7),
}


def numbers(rows, key):
    data = []
    for run in rows:
        value = run.get("benchmark", {}).get(key)
        if isinstance(value, (int, float)) and math.isfinite(value):
            data.append(value)
    return data


def write_csv(path, rows):
    if not rows:
        return
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def write_report(output, total, methods):
    root = output / "results"
    records = [
        json.loads(path.read_text()) for path in sorted(root.glob("**/result.json"))
    ]
    valid = [record for record in records if record.get("valid")]
    load_count = total // len(methods) - 1
    lines = [
        "# Exp2 Calculator 비교",
        "",
        f"예약된 {total}회 중 기록 {len(records)}회, 원자료로 검증된 학습 {len(valid)}회.",
        "MNIST CPU 32 epoch, 글로벌 배치 768, 체크포인트 꺼짐. 세 워커의 CPU·스레드 할당은 3/1/1이며 메모리는 각 1024MiB다.",
        f"방법마다 무부하 1회와 부하 패턴 0~{load_count - 1}을 배정했다. 부하 패턴마다 방법의 실행 순서를 순환한다.",
        "",
        "표는 유효한 실행의 산술 평균이며 괄호는 해당 지표를 집계한 실행 수다. 관측이 없는 지표와 원자료 검증을 통과하지 못한 실행은 평균에서 제외했다.",
        "Total Computing Load는 학습 중 Worker 프로세스 CPU 시간의 합계다. Node Load Imbalance는 동일 구간의 노드 CPU 사용률 분산 평균이고, Node Computing Time Imbalance는 같은 스텝의 rank별 계산 시간 분산 평균이다.",
    ]
    averages = []
    for phase, name in (("no-load", "무부하"), ("load", "부하")):
        lines += [
            "",
            f"## {name}",
            "",
            "| 방법 | 유효/계획 | "
            + " | ".join(title for title, _ in METRICS.values())
            + " |",
            "| --- | ---: | " + " | ".join("---:" for _ in METRICS) + " |",
        ]
        for method in methods:
            group = [r for r in valid if r["phase"] == phase and r["method"] == method]
            target = 1 if phase == "no-load" else load_count
            row = {
                "phase": phase,
                "method": method,
                "valid": len(group),
                "scheduled": target,
            }
            cells = []
            for key, (_, precision) in METRICS.items():
                data = numbers(group, key)
                average = mean(data) if data else None
                row[key] = average
                row[key + "_n"] = len(data)
                cells.append(f"{average:.{precision}g} ({len(data)})" if data else "—")
            averages.append(row)
            lines.append(
                f"| {method} | {len(group)}/{target} | " + " | ".join(cells) + " |"
            )
        write_csv(
            root / phase / "summary.csv",
            [
                {
                    "pattern": r["pattern"],
                    "method": r["method"],
                    "run_id": r["run_id"],
                    "status": r["status"],
                    "valid": bool(r.get("valid")),
                    **{key: r.get("benchmark", {}).get(key) for key in METRICS},
                    "reallocations": r.get("reallocations"),
                    "accuracy": r.get("benchmark", {})
                    .get("evaluation", {})
                    .get("accuracy"),
                    "detail": r.get("detail"),
                }
                for r in records
                if r["phase"] == phase
            ],
        )
    lines += [
        "",
        "## 재현 자료",
        "",
        "[실행 설정 및 이미지](results/config.json) · [원본 패턴](results/patterns) · "
        "[Calculator 소스](results/calculators.tar.gz) · [5개 지표 평균 CSV](results/benchmark-means.csv)",
        "",
        "무부하의 방법별 표본은 한 번이므로 부하군과의 시간 차이는 참고값이다. 부하 결과는 패턴을 대응시켜 비교할 수 있다.",
    ]
    problems = [record for record in records if not record.get("valid")]
    if problems:
        lines += ["", "## 제외된 실행", ""]
        lines += [
            f"- {r['phase']}/{r['pattern'] or '-'}/{r['method']} · {r['run_id']} · {r.get('detail') or r['status']}"
            for r in problems
        ]
    write_csv(root / "benchmark-means.csv", averages)
    destination = output / ("REPORT.md" if len(records) == total else "PROGRESS.md")
    temporary = destination.with_suffix(".tmp")
    temporary.write_text("\n".join(lines) + "\n")
    temporary.replace(destination)
    if len(records) == total:
        (output / "PROGRESS.md").unlink(missing_ok=True)

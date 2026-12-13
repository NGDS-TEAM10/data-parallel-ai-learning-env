import csv
import json
import math
import tarfile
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


def rex_v6_comparison(root, valid, extension):
    methods = ("rex_v6_1step", "rex_v6_4steps")
    paired = {
        (int(r["pattern"]), r["method"]): r
        for r in valid
        if r["phase"] == "load" and r["method"] in methods
    }
    metric = "total_learning_seconds"
    rows = []
    for pattern in range(len(extension["pattern_ids"])):
        one, four = (paired.get((pattern, name)) for name in methods)
        if not (one and four):
            continue
        one_time = one["benchmark"].get(metric)
        four_time = four["benchmark"].get(metric)
        if one_time is None or four_time is None:
            continue
        rows.append(
            {
                "pattern": pattern,
                "one_step_run_id": one["run_id"],
                "four_steps_run_id": four["run_id"],
                "one_step_learning_seconds": one_time,
                "four_steps_learning_seconds": four_time,
                "difference_four_minus_one_seconds": four_time - one_time,
                "one_step_reallocations": one["reallocations"],
                "four_steps_reallocations": four["reallocations"],
            }
        )
    write_csv(root / "rex-v6-paired.csv", rows)
    lines = [
        "",
        "## REX에 v6 감지 로직을 적용한 두 변형",
        "",
        f"기존 99회 이후 동일한 이미지와 패턴으로 두 변형을 추가 실행했다. "
        f"[원본 커밋](https://github.com/NGDS-TEAM10/control-plane/blob/{extension['source_commit']}/implementations/ngds_calculators/rex_v6.py) · "
        "[실행 설정 및 소스 해시](results/rex-v6-detection.json) · [배포 소스](results/rex-v6-calculators.tar.gz)",
        "",
        "두 변형은 REX의 초기 배치·재배분 계산과 최근 4스텝 관측 창을 공유한다. "
        "Coordinator는 두 변형 모두 정규 배치 스텝마다 평가 요청을 처리한다. "
        "감지 함수는 1스텝판에서 매번, 4스텝판에서 `(step + 1) % 4 == 0`일 때만 검정한다. "
        "부분 배치는 학습되며 감지용 관측에서는 제외된다.",
        "",
        "감지 간격 비교는 동일한 배치 계산을 쓰는 두 REX 변형을 대상으로 한다. "
        "V6 REX Profile Cubic은 별도 성능 모델과 배치 계산을 쓰는 최종 벤치마크 방법이다. "
        "패턴별 각 방법은 1회 실행했다. 실행 순서를 바꿔 남은 4스텝판을 먼저 배정했으므로 시간대에 따른 차이도 고려해야 한다.",
    ]
    if rows:
        delta = [r["difference_four_minus_one_seconds"] for r in rows]
        lines += [
            "",
            f"대응 비교 {len(rows)}쌍의 평균 학습 시간 차이(4스텝 − 1스텝)는 {mean(delta):+.2f}초다. "
            f"1스텝판이 {sum(d > 0 for d in delta)}개, "
            f"4스텝판이 {sum(d < 0 for d in delta)}개 패턴에서 빨랐다. "
            "[패턴별 학습 시간과 재배분 횟수](results/rex-v6-paired.csv)",
        ]
    return lines


def correction_comparison(root, valid):
    methods = {
        "v6_rex_profile_cubic": "V6 Profile Cubic",
        "v6_rex_confirmed_upload": "V6 Confirmed · 4스텝 실측 보정",
        "v6_confirmed_one_step_correction": "V6 Confirmed · 1스텝 실측 보정",
        "v6_confirmed_no_correction": "V6 Confirmed · 실측 보정 없음",
    }
    pattern = {
        row["method"]: row
        for row in valid
        if row["phase"] == "load" and row["pattern"] == "0"
    }
    if not methods.keys() <= pattern.keys():
        return []
    lines = [
        "",
        "### 패턴 0 실측 보정 비교",
        "",
        "| 방법 | 학습 시간 (s) | 재배분 (회) | 평가 요청이 있었던 스텝 | 스텝별 최대 배분 대기 합 (s) | 초기 배치 |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for key, name in methods.items():
        run = pattern[key]
        directory = root / "load/pattern-00" / key
        with tarfile.open(directory / "worker-metrics.tar.gz") as archive:
            ranked = [
                list(map(json.loads, archive.extractfile(f"./rank-{rank}.jsonl")))
                for rank in range(3)
            ]
        waits = [
            max(row["allocation_wait_seconds"] for row in step)
            for step in zip(*ranked, strict=True)
        ]
        evaluation_steps = sum(wait > 0 for wait in waits)
        initial = json.loads((directory / "allocations.json").read_text())[0]["local_batch_sizes"]
        local_batches = " / ".join(map(str, initial))
        seconds = run["benchmark"]["total_learning_seconds"]
        lines.append(
            f"| {name} | {seconds:.1f} | {run['reallocations']} | {evaluation_steps} | "
            f"{sum(waits):.1f} | {local_batches} |"
        )
    lines += [
        "",
        "배분 대기 합은 각 스텝에서 Worker 중 가장 오래 기다린 시간을 합산한 값이다. "
        "각 방법에서 패턴 0을 한 번 실행했다. 초기 배치가 다르고 V6 Profile Cubic의 평가 주기도 다르므로 "
        "이 기록으로 보정 방식만의 효과를 분리하기 어렵다.",
    ]
    samples = root / "coordinator-pattern-00.json"
    if samples.exists():
        lines += [
            "",
            "Prometheus의 Coordinator 카운터는 내부 판단·계산 시간의 누적합과 평가 수를 제공한다. "
            "Worker 배분 대기는 관측 제출, 결정 응답과 변경 시 수신 확인을 포함한다.",
            "[패턴 0 Coordinator 원시 카운터 샘플](results/coordinator-pattern-00.json)",
            "",
            "1스텝 실측 보정판에서 Coordinator가 확정한 변경은 149회다. "
            "마지막 한 건은 최종 96샘플 부분 배치에만 적용돼 위 정규 배치 기준 집계에서는 148회다.",
        ]
    return lines


def write_report(output, total, methods):
    root = output / "results"
    records = [
        json.loads(path.read_text()) for path in sorted(root.glob("**/result.json"))
    ]
    records = [record for record in records if record["method"] in methods]
    valid = [record for record in records if record.get("valid")]
    load_count = len(json.loads((root / "plan.json").read_text())["load_patterns"])
    confirmed = root / "v6-rex-confirmed.json"
    confirmed = json.loads(confirmed.read_text()) if confirmed.exists() else {}
    correction = root / "v6-rex-confirmed-corrections.json"
    correction = json.loads(correction.read_text()) if correction.exists() else {}
    partial = {
        method: plan
        for plan in (confirmed, correction)
        for method in plan.get("methods", {})
    }
    lines = [
        "# Exp2 Calculator 비교",
        "",
        f"예약된 {total}회 중 기록 {len(records)}회, 원자료로 검증된 학습 {len(valid)}회.",
        "MNIST CPU 32 epoch, 글로벌 배치 768, 체크포인트 꺼짐. 세 워커의 CPU·스레드 할당은 3/1/1이며 메모리는 각 1024MiB다.",
        f"기본 비교군에는 방법마다 무부하 1회와 부하 패턴 0~{load_count - 1}을 배정했다. 최초 8종은 패턴마다 실행 순서를 순환하고 Fixed Batch는 각 패턴의 마지막에 배정했다.",
        "",
        "표는 유효한 실행의 산술 평균이며 괄호는 해당 지표를 집계한 실행 수다. 관측이 없는 지표와 원자료 검증을 통과하지 못한 실행은 평균에서 제외했다.",
        "Total Computing Load는 학습 중 Worker 프로세스 CPU 시간의 합계다. Node Load Imbalance는 동일 구간의 노드 CPU 사용률 분산 평균이고, Node Computing Time Imbalance는 같은 스텝의 rank별 계산 시간 분산 평균이다.",
    ]
    previous_config = root / "config-before-paper-refresh.json"
    if previous_config.exists():
        lines += [
            "",
            "LBB·OmniLearn·REX는 레거시 저장소의 논문 기준 구현으로 교체해 다시 실행했다. "
            "V6 REX Profile Cubic과 REX Confirmed의 무부하 기록은 앞선 배포에서 완료한 결과를 유지했다. "
            "실행 조건은 동일하며 새 이미지의 EWMA 집계는 이를 요청하는 Calculator에만 적용된다.",
            "[이전 실행 이미지 및 설정](results/config-before-paper-refresh.json)",
            "",
            "REX 기준판은 연속 79개의 스텝 관측을 요구한다. 이 설정에서는 epoch당 정규 배치가 78개이고, "
            "마지막 부분 배치 1개는 학습되지만 Calculator 관측에서 빠진다. 따라서 이 기준판의 변화 검정은 "
            "실행되지 않는다. 무부하와 부하 결과는 초기 배분을 유지한 실측값으로 해석한다.",
        ]
    config_path = root / "config.json"
    if config_path.exists() and (
        uniform := json.loads(config_path.read_text()).get("uniform_load_patterns")
    ):
        lines += [
            "",
            f"패턴 {', '.join(uniform)}에서는 부하 위치를 전체 학습 구간에 고르게 배치했다. "
            "앞서 시작한 패턴 0~2는 원래 위치를 유지한다. 부하 평균은 이 두 배치 방식의 패턴을 함께 집계한다.",
        ]
    extension_path = root / "rex-v6-detection.json"
    if extension_path.exists():
        extension = json.loads(extension_path.read_text())
        if set(extension["methods"]) <= methods.keys():
            lines.extend(rex_v6_comparison(root, valid, extension))
    if confirmed.get("methods", {}).keys() & methods.keys():
        lines += [
            "",
            "별도로 추가한 V6 REX Confirmed는 무부하 및 부하 패턴 0·9에서 각각 1회 실행한다. "
            "부하 결과는 같은 두 패턴의 기존 구현 결과와 비교한다.",
            "[실행 설정 및 소스 해시](results/v6-rex-confirmed.json) · [실제 업로드 소스](results/v6-rex-confirmed-source.py)",
        ]
    if correction.get("methods", {}).keys() & methods.keys():
        lines += [
            "",
            "V6 REX Confirmed의 실측 보정 1스텝판과 보정 없음은 각각 패턴 0만 1회 실행한다. "
            "기존 V6 REX Confirmed의 패턴 0과 대응시켜 본다.",
            "[실행 설정과 소스 해시](results/v6-rex-confirmed-corrections.json) · "
            "[실제 업로드 소스](results/v6-rex-confirmed-corrections-source.py)",
        ]
        lines.extend(correction_comparison(root, valid))
    averages = []
    for phase, name in (("no-load", "무부하"), ("load", "부하")):
        lines += [
            "",
            f"## {name}",
            "",
            "| 방법 | 유효/계획 | "
            + " | ".join(title for title, _ in METRICS.values())
            + " | 평균 재배분 (회) |",
            "| --- | ---: | " + " | ".join("---:" for _ in METRICS) + " | ---: |",
        ]
        for method in methods:
            group = [r for r in valid if r["phase"] == phase and r["method"] == method]
            plan = partial.get(method, {})
            if phase == "no-load":
                target = int(plan.get("no_load", True))
            else:
                target = len(plan.get("pattern_ids", range(load_count)))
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
            counts = [r["reallocations"] for r in group if "reallocations" in r]
            row["mean_reallocations"] = mean(counts) if counts else None
            row["reallocations_n"] = len(counts)
            cells.append(f"{mean(counts):.2f} ({len(counts)})" if counts else "—")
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
    diagnostic = root / "diagnostics/v6-cubic-repeat-pattern-00/diagnostic-result.json"
    if diagnostic.exists():
        repeat = json.loads(diagnostic.read_text())
        prior = next(
            (
                row for row in valid
                if row["method"] == "v6_rex_profile_cubic" and row.get("pattern") == "0"
            ),
            None,
        )
        if prior is not None and repeat.get("valid"):
            key = "total_learning_seconds"
            before, after = prior["benchmark"][key], repeat["benchmark"][key]
            lines += [
                "",
                "## 시간 재현성 점검",
                "",
                f"같은 V6 Cubic과 부하 패턴 0을 다시 실행했을 때 학습 시간이 {before:.1f}초에서 "
                f"{after:.1f}초로 바뀌었다({after - before:+.1f}초). 한 번의 재실행으로 전체 실험의 오차 범위를 "
                "추정할 수 없다. 두 실행의 초기 배치가 달랐고 당시 호스트 상태는 재실행에서만 수집했다. "
                "작은 평균 차이는 같은 초기 배치와 실행 순서를 교차시킨 반복 실험으로 확인할 필요가 있다.",
                "[V6 Cubic 재실행 원자료와 Mac mini 상태](results/diagnostics/v6-cubic-repeat-pattern-00/README.md)",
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

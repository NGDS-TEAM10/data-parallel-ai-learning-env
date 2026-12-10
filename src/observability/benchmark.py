"""Run aggregates, persisted by Operations; resource measurements are estimates."""

from contextlib import ExitStack
import json
import math
import statistics
import os
import re
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


def node_load(attempts, base_url):
    """Integrate variance over complete, aligned 15-second resource samples.

    Missing series/points are excluded, not treated as zero. A short Run may
    legitimately have no samples; report coverage with the statistic.
    """
    total = 0.0
    valid = expected = 0
    for attempt in attempts:
        nodes = attempt.get("nodes", [])
        start, end = (attempt.get("started"), attempt.get("ended"))
        if not nodes or start is None or end is None or (end <= start):
            continue
        query = (
            '1 - avg by (node_name) (rate(node_cpu_seconds_total{mode="idle",node_name=~'
            + json.dumps("^(" + "|".join((re.escape(n) for n in nodes)) + ")$")
            + "}[1m]))"
        )
        begin = math.ceil(start / 15) * 15
        while begin <= end:
            finish = min(begin + 15 * 239, int(end))
            expected += (finish - begin) // 15 + 1
            params = urlencode(
                {"query": query, "start": begin, "end": finish, "step": 15}
            )
            with urlopen(
                base_url.rstrip("/") + "/api/v1/query_range?" + params, timeout=5
            ) as response:
                data = json.loads(response.read(4 * 1024 * 1024 + 1))
            if data.get("status") != "success" or data.get("warnings"):
                raise ValueError("incomplete resource query")
            points = {}
            for series in data["data"]["result"]:
                name = series["metric"].get("node_name")
                if name not in nodes:
                    continue
                for stamp, raw in series["values"]:
                    value = float(raw)
                    if math.isfinite(value) and 0 <= value <= 1:
                        points.setdefault(stamp, {})[name] = value
            for group in points.values():
                if set(group) == set(nodes):
                    total += statistics.pvariance(group.values())
                    valid += 1
            begin = finish - finish % 15 + 15
    return (total / valid if valid else None, valid, expected)


def aligned_rows(files):
    """Merge by logical step, not line position, to tolerate dropped telemetry."""

    def next_row(file):
        while True:
            line = next(file, None)
            if line is None:
                return None
            try:
                return json.loads(line)
            except ValueError:
                continue

    heads = [next_row(f) for f in files]
    while any((h is not None for h in heads)):
        step = min((h["global_step"] for h in heads if h is not None))
        rows = [h for h in heads if h is not None and h["global_step"] == step]
        yield (rows, len(rows) == len(files))
        for i, h in enumerate(heads):
            if h is not None and h["global_step"] == step:
                heads[i] = next_row(files[i])


def aggregate(run, root, prometheus_url=None):
    root = Path(root) / run["id"]
    imbalances = observed_work = cpu_seconds = sync_seconds = wait_seconds = prep = 0.0
    count = samples = failures = replayed = 0
    missing = False
    previous_max_step = -1
    for attempt in run.get("attempts", []):
        directory = root / "metrics" / attempt["id"]
        ranks = range(attempt["world_size"])
        prep_times = []
        for rank in ranks:
            path = directory / f"rank-{rank}.json"
            if path.is_file():
                summary = json.loads(path.read_text())
                prep_times.append(summary["prep_seconds"])
                failures += summary["telemetry_failures"] + summary.get(
                    "journal_failures", 0
                )
            else:
                missing = True
        prep += max(prep_times, default=0.0)
        attempt_max_step = previous_max_step
        with ExitStack() as stack:
            files = [
                (
                    stack.enter_context((directory / f"rank-{r}.jsonl").open())
                    if (directory / f"rank-{r}.jsonl").exists()
                    else iter(())
                )
                for r in ranks
            ]
            for rows, complete in aligned_rows(files):
                try:
                    observed_work += sum((row["local_work_seconds"] for row in rows))
                    cpu_seconds += sum((row["process_cpu_seconds"] for row in rows))
                    sync_seconds += sum((row["gradient_sync_seconds"] for row in rows))
                    wait_seconds += sum(
                        (row.get("allocation_wait_seconds", 0.0) for row in rows)
                    )
                    samples_here = sum((row["local_batch_size"] for row in rows))
                    samples += samples_here
                    if rows[0]["global_step"] <= previous_max_step:
                        replayed += samples_here
                    attempt_max_step = max(attempt_max_step, rows[0]["global_step"])
                    if not complete:
                        missing = True
                        continue
                    imbalances += statistics.pvariance(
                        [row["local_work_seconds"] for row in rows]
                    )
                    count += 1
                except (ValueError, KeyError, TypeError):
                    missing = True
        previous_max_step = attempt_max_step
    evaluation = root / "model.json"
    if run.get("attempt_id"):
        candidate = root / "attempts" / run["attempt_id"] / "model.json"
        if candidate.exists():
            evaluation = candidate
    node_variance = None
    valid = expected = 0
    if prometheus_url:
        try:
            node_variance, valid, expected = node_load(
                run.get("attempts", []), prometheus_url
            )
        except (OSError, ValueError, KeyError, TypeError):
            pass
    quality = (
        "INCOMPLETE"
        if missing or failures or (not count)
        else "COMPLETE" if expected and expected == valid else "PARTIAL_RESOURCE"
    )
    ended_learning = run.get("learning_ended", run["ended"])
    return {
        "run_id": run["id"],
        "quality": quality,
        "learning_prep_seconds": prep,
        "total_run_seconds": run["ended"] - run["created"],
        "total_learning_seconds": (
            ended_learning - run["learning_started"]
            if run.get("learning_started")
            else None
        ),
        "node_computing_time_imbalance": imbalances / count if count else None,
        "observed_local_work_seconds": observed_work,
        "processed_samples": samples,
        "replayed_samples": replayed,
        "observed_iterations": count,
        "telemetry_failures": failures,
        "total_computing_load_core_seconds": cpu_seconds if samples else None,
        "computing_load_scope": "Worker process CPU time, training iterations only",
        "node_load_imbalance": node_variance,
        "resource_samples": valid,
        "resource_expected_samples": expected,
        "gradient_sync_rank_seconds": sync_seconds,
        "allocation_wait_rank_seconds": wait_seconds,
        "evaluation": (
            json.loads(evaluation.read_text()) if evaluation.is_file() else {}
        ),
    }

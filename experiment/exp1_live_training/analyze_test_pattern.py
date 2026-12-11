import argparse
import csv
import json
from pathlib import Path
from statistics import median


def read_json(path):
    return json.loads(path.read_text())


def step_data(folder, nodes, count):
    data = {}
    for rank, node in enumerate(nodes):
        with (folder / f"rank-{rank}.jsonl").open() as stream:
            items = [json.loads(line) for line in stream]
        if [item["global_step"] for item in items] != list(range(count)):
            raise ValueError(f"Incomplete step journal: {folder} rank {rank}")
        data[node] = items
    return data


def throughput(data, begin, end):
    first = min(rows[begin]["iteration_started_at_unix_ms"] for rows in data.values())
    last = max(rows[end - 1]["iteration_finished_at_unix_ms"] for rows in data.values())
    samples = sum(
        row["local_batch_size"] for rows in data.values() for row in rows[begin:end]
    )
    return round(1000 * samples / (last - first), 1) if last > first else None


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def analyze(results, baseline):
    pattern = read_json(results / "test-pattern.json")
    methods = read_json(results / "summary.json")
    control = {item["method"]: item for item in read_json(baseline / "summary.json")}
    if (baseline / "v6_run/summary.json").exists():
        (v6,) = read_json(baseline / "v6_run/summary.json")
        control["v6"] = v6
    summaries = []
    details = []
    for item in methods:
        method = item["method"]
        folder = results / method
        run = read_json(folder / "run.json")
        if run["test_pattern"] != pattern:
            raise ValueError(f"Unexpected pattern: {folder}")
        nodes = read_json(results / "settings.json")["nodes"]
        total = item["steps"]
        data = step_data(folder, nodes, total)
        changes = read_json(folder / "allocations.json")
        applied_events = {
            event["id"]: event for event in run["attempts"][-1]["test_pattern_observed"]
        }
        expected = {node: {} for node in nodes}
        for index, event in enumerate(pattern["events"]):
            node = event["node"]
            if node not in nodes:
                continue
            begin = total * event["start_percent"] // 100
            end = total * event["end_percent"] // 100
            if begin == end:
                continue
            expected[node].update(dict.fromkeys(range(begin, end), event["id"]))
            observed = applied_events.pop(event["id"])
            if (observed["start_step"], observed["end_step"], observed["steps"]) != (
                begin,
                end,
                end - begin,
            ):
                raise ValueError(f"Applied event differs from plan: {method} / {event}")
            stop = (
                total * pattern["events"][index + 1]["start_percent"] // 100
                if index + 1 < len(pattern["events"])
                else total
            )
            recovery_end = min(stop, end + (end - begin))
            adjustments = [
                change["step"] for change in changes if begin < change["step"] < end
            ]
            details.append(
                {
                    "method": method,
                    "node": node,
                    "configured_cpu_load_percent": event.get(
                        "load_percent", pattern.get("load_percent")
                    ),
                    "affected_first_step": begin + 1,
                    "affected_last_step": end,
                    "affected_steps": end - begin,
                    "first_reallocation_delay_steps": (
                        adjustments[0] - begin if adjustments else None
                    ),
                    "reallocations_after_start_during_event": len(adjustments),
                    "load_samples_per_second": throughput(data, begin, end),
                    "recovery_samples_per_second": (
                        throughput(data, end, recovery_end)
                        if recovery_end > end
                        else None
                    ),
                    "target_local_work_median_ms": round(
                        1000
                        * median(
                            row["local_work_seconds"] for row in data[node][begin:end]
                        ),
                        2,
                    ),
                }
            )
        if applied_events:
            raise ValueError(f"Unexpected applied events in {method}: {applied_events}")
        for node, rows in data.items():
            observed = {
                row["global_step"]: row["test_pattern_event"]
                for row in rows
                if "test_pattern_event" in row
            }
            if observed != expected[node]:
                raise ValueError(f"Unexpected journal steps: {method} / {node}")

        before = control.get(method)
        summaries.append(
            {
                "method": method,
                "run_id": item["run_id"],
                "baseline_learning_seconds": (
                    round(before["learning_seconds"], 3) if before else None
                ),
                "pattern_learning_seconds": round(item["learning_seconds"], 3),
                "slowdown_percent": (
                    round(
                        100
                        * (item["learning_seconds"] / before["learning_seconds"] - 1),
                        2,
                    )
                    if before
                    else None
                ),
                "baseline_reallocations": before["redistributions"] if before else None,
                "pattern_reallocations": item["redistributions"],
                "accuracy": item["accuracy"],
            }
        )
    write_csv(results / "pattern-comparison.csv", summaries)
    if details:
        write_csv(results / "pattern-events.csv", details)
    print(f"{len(summaries)} runs and {len(details)} applied events verified")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    args = parser.parse_args()
    analyze(args.results, args.baseline)


if __name__ == "__main__":
    main()

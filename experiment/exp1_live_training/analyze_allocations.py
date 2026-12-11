import argparse
import csv
import json
from itertools import groupby
from pathlib import Path
from statistics import median


def read_rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream]


def batch_key(rows):
    return rows[0]["allocation_version"], tuple(row["local_batch_size"] for row in rows)


def allocation_segments(folder, node_count, global_batch_size):
    streams = [read_rows(folder / f"rank-{rank}.jsonl") for rank in range(node_count)]
    full_steps = []
    for rows in zip(*streams, strict=True):
        if len({row["global_step"] for row in rows}) != 1:
            raise ValueError(f"Rank steps differ in {folder.name}")
        if len({row["allocation_version"] for row in rows}) != 1:
            raise ValueError(f"Rank versions differ in {folder.name}")
        if sum(row["local_batch_size"] for row in rows) == global_batch_size:
            full_steps.append(rows)
    for (version, allocation), steps in groupby(full_steps, key=batch_key):
        segment = list(steps)
        rank_medians = [
            median(row["local_work_seconds"] for row in rank) * 1000
            for rank in zip(*segment, strict=True)
        ]
        ranked_medians = sorted(rank_medians)
        slow_to_next = ranked_medians[-1] / ranked_medians[-2]
        yield {
            "method": folder.name,
            "version": version,
            "first_step": segment[0][0]["global_step"],
            "last_step": segment[-1][0]["global_step"],
            "full_steps": len(segment),
            "allocation": json.dumps(allocation),
            "rank_local_work_median_ms": json.dumps(
                [round(value, 3) for value in rank_medians]
            ),
            "slowest_to_second_slowest": round(slow_to_next, 3),
            "iteration_median_ms": round(
                median(max(row["iteration_seconds"] for row in step) for step in segment)
                * 1000,
                3,
            ),
            "allocation_wait_median_ms": round(
                median(
                    max(row["allocation_wait_seconds"] for row in step) for step in segment
                )
                * 1000,
                3,
            ),
            "gradient_sync_median_ms": round(
                median(
                    max(row["gradient_sync_seconds"] for row in step) for step in segment
                )
                * 1000,
                3,
            ),
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--results", type=Path, default=Path(__file__).parent / "results"
    )
    args = parser.parse_args()
    settings = json.loads((args.results / "settings.json").read_text())
    summary = json.loads((args.results / "summary.json").read_text())
    diagnostics = [
        segment
        for run in summary
        for segment in allocation_segments(
            args.results / run["method"],
            len(settings["nodes"]),
            settings["global_batch_size"],
        )
    ]
    if not diagnostics:
        raise SystemExit("No completed allocation segments found.")
    output = args.results / "allocation_segments.csv"
    with output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(diagnostics[0]))
        writer.writeheader()
        writer.writerows(diagnostics)
    print(output)


if __name__ == "__main__":
    main()

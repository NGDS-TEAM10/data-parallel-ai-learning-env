import argparse
import csv
import json
from pathlib import Path
import sys

from calculator.baselines.rex import mann_whitney_p


METRIC = "worker.iteration_seconds"


def read_rows(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


def replay(directory):
    trace = directory / "coordinator-decisions.jsonl"
    ranks = {}
    for path in sorted(directory.glob("rank-*.jsonl")):
        rank = int(path.stem.removeprefix("rank-"))
        ranks[rank] = {row["step"]: row for row in read_rows(path)}
    epoch_start = None
    long_count = None
    detected_until = {}
    for event in read_rows(trace):
        if event["event"] != "evaluation":
            continue
        if event["calculator_profile"].split(":")[0] != "rex_reference":
            raise ValueError("This replay requires the Exp2 REX reference Calculator")
        groups = event["metrics"].get(METRIC, [])
        if not groups:
            continue
        source_step = event["source_step"]
        first_group = groups[0]
        first_rank = ranks[first_group["rank"]]
        epoch = first_rank[source_step]["epoch_index"]
        first_step = next(
            step
            for step in range(first_group["first_step"], source_step + 1)
            if step in first_rank and first_rank[step]["epoch_index"] == epoch
        )
        if epoch_start is not None and epoch == epoch_start[0] + 1:
            long_count = first_step - epoch_start[1]
        if epoch_start is None or epoch_start[0] != epoch:
            epoch_start = (epoch, first_step)

        signaled = False
        for group in groups:
            rank = group["rank"]
            short_p = long_p = None
            if long_count is None:
                status = "epoch_length_unknown"
            elif group["consecutive_tail"] < long_count:
                status = "window_not_ready"
            else:
                first = source_step - long_count + 1
                if first <= detected_until.get(rank, -1):
                    status = "previous_detection_in_window"
                else:
                    values = [
                        ranks[rank][step]["iteration_seconds"]
                        for step in range(first, source_step + 1)
                    ]
                    recent = values[-max(4, long_count // 10) :]
                    split = len(recent) // 2
                    short_p = mann_whitney_p(recent[:split], recent[split:])
                    long_p = mann_whitney_p(
                        values[: long_count // 2], values[long_count // 2 :]
                    )
                    confirmed = short_p <= 0.10 and long_p <= 0.05
                    status = "detected" if confirmed else "not_significant"
                    if confirmed:
                        detected_until[rank] = source_step
                        signaled = True
            yield {
                "step": source_step,
                "rank": rank,
                "required_long_window": long_count,
                "consecutive_observations": group["consecutive_tail"],
                "p_short": short_p,
                "p_long": long_p,
                "status": status,
            }
        if signaled != event["calculation_requested"]:
            raise ValueError(f"Reconstructed detection disagrees with the trace at step {source_step}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("attempt_dir", type=Path)
    args = parser.parse_args()
    records = iter(replay(args.attempt_dir))
    first = next(records, None)
    if first is not None:
        writer = csv.DictWriter(sys.stdout, fieldnames=list(first))
        writer.writeheader()
        writer.writerow(first)
        writer.writerows(records)


if __name__ == "__main__":
    main()

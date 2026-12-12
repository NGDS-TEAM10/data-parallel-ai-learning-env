import json
import logging
from pathlib import Path


class DecisionTrace:
    def __init__(self, path):
        self.path = Path(path)
        self.stream = None
        self.failed = False

    def record(self, row):
        if self.failed:
            return
        try:
            if self.stream is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.stream = self.path.open("a", encoding="utf-8", buffering=64 * 1024)
            self.stream.write(json.dumps(row, separators=(",", ":"), allow_nan=False))
            self.stream.write("\n")
        except (OSError, TypeError, ValueError):
            self.failed = True
            logging.exception("Unable to write the decision trace: %s", self.path)
            self.close()

    def close(self):
        if self.stream is not None:
            try:
                self.stream.close()
            except OSError:
                logging.exception("Unable to close the decision trace: %s", self.path)
            finally:
                self.stream = None


def observation_windows(bundle):
    windows = {}
    for name, groups in bundle.get("metrics", {}).items():
        if not isinstance(groups, list):
            continue
        windows[name] = [
            observation_range(group.get("rank"), group.get("observations", ()))
            for group in groups
        ]
    return {
        "input_by_rank": [
            observation_range(rank, rows)
            for rank, rows in sorted(bundle.get("observations", {}).items())
        ],
        "metrics": windows,
        "calculation_windows": calculator_windows(bundle),
    }


def observation_range(rank, rows):
    steps = [row["step"] for row in rows]
    consecutive = 0
    for step in reversed(steps):
        if step != steps[-1] - consecutive:
            break
        consecutive += 1
    return {
        "rank": rank,
        "count": len(steps),
        "first_step": steps[0] if steps else None,
        "last_step": steps[-1] if steps else None,
        "consecutive_tail": consecutive,
    }


def calculator_windows(bundle):
    result = []
    for window in bundle.get("windows", ()):
        requirement = window["requirement"]
        groups = []
        for group in window["samples"]:
            row = observation_range(group["rank"], group["observations"])
            row["sample_count"] = group.get("sample_count", row["count"])
            if requirement["aggregation"] != "raw":
                row["value"] = group["value"]
            groups.append(row)
        result.append({"requirement": requirement, "ranks": groups})
    return result

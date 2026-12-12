"""Bounded history and exact streaming epoch aggregates."""

from collections import deque
from math import sqrt
from calculator.metrics import CONTROL_FIELDS, MAX_WINDOW


class ObservationBuffer:

    def __init__(self, requirements):
        self.ewma_weights = {
            req["metric"].split(".")[-1]: req["window"]["alpha"]
            for req in requirements
            if req["aggregation"] == "ewma"
        }
        self.limit = max(
            [1]
            + [
                r["window"].get("count", 1)
                for r in requirements
                if r["window"]["kind"] == "completed_steps"
            ]
            + [
                MAX_WINDOW
                for r in requirements
                if r["window"]["kind"] == "current_epoch" and r["aggregation"] == "raw"
            ]
        )
        self.rows = deque(maxlen=self.limit)
        self.epoch = None
        self.stats = {}
        self.count = 0

    def append(self, observation):
        row = {k: v for k, v in observation.items() if k in CONTROL_FIELDS}
        self.rows.append(row)
        if self.epoch != row["epoch_index"]:
            self.epoch = row["epoch_index"]
            self.stats, self.count = ({}, 0)
        self.count += 1
        for key, value in row.items():
            entry = self.stats.setdefault(
                key,
                {
                    "count": 0,
                    "mean": 0.0,
                    "m2": 0.0,
                    "sum": 0.0,
                    "min": value,
                    "max": value,
                    "latest": value,
                },
            )
            entry["count"] += 1
            delta = value - entry["mean"]
            entry["mean"] += delta / entry["count"]
            entry["m2"] += delta * (value - entry["mean"])
            entry["sum"] += value
            entry["min"] = min(entry["min"], value)
            entry["max"] = max(entry["max"], value)
            entry["latest"] = value
            if key in self.ewma_weights:
                alpha = self.ewma_weights[key]
                entry["ewma"] = (
                    value
                    if entry["count"] == 1
                    else alpha * value + (1 - alpha) * entry["ewma"]
                )

    def epoch_summary(self):
        result = {}
        for key, entry in self.stats.items():
            result[key] = {
                **entry,
                "variance": max(0.0, entry["m2"] / entry["count"]),
                "stddev": sqrt(max(0.0, entry["m2"] / entry["count"])),
            }
        return {"epoch_index": self.epoch, "count": self.count, "stats": result}

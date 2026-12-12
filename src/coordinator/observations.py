"""Build rank-aligned windows from portable Worker observations."""

import math
import statistics
from calculator.metrics import CONTROL_FIELDS, CUDA_MEMORY_FIELDS, MAX_WINDOW


def validate_rows(rows, step):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WINDOW:
        raise ValueError("invalid observation window")
    previous = -1
    for row in rows:
        if (
            not isinstance(row, dict)
            or not set(row) <= CONTROL_FIELDS
            or (
                not {"step", "epoch_index", "local_batch_size", "local_work_seconds"}
                <= set(row)
            )
        ):
            raise ValueError("invalid observation fields")
        if type(row["step"]) is not int or not previous < row["step"] <= step:
            raise ValueError("observations out of order")
        if any(
            (type(v) not in (int, float) or not math.isfinite(v) for v in row.values())
        ):
            raise ValueError("invalid observation value")
        if any(
            (
                field in row and (type(row[field]) is not int or row[field] < 0)
                for field in CUDA_MEMORY_FIELDS
            )
        ):
            raise ValueError("invalid CUDA memory observation")
        if row["local_batch_size"] <= 0 or row["local_work_seconds"] <= 0:
            raise ValueError("invalid measurement")
        previous = row["step"]
    if previous != step:
        raise ValueError("observation does not end at evaluation boundary")


def build_bundle(descriptor, step, submissions, profile, epoch_summaries=None):
    metrics, windows = ({}, [])
    epoch_summaries = epoch_summaries or {}
    for requirement in profile["requirements"]:
        metric = requirement["metric"]
        field = metric.split(".")[-1]
        window = requirement["window"]
        values = []
        for rank, rows in sorted(submissions.items()):
            if window["kind"] == "current_epoch":
                selected = [
                    row for row in rows if row["epoch_index"] == rows[-1]["epoch_index"]
                ]
            else:
                selected = rows[-window.get("count", 1) :]
            raw = [row[field] for row in selected if field in row]
            aggregate = requirement["aggregation"]
            if window["kind"] == "current_epoch" and rank in epoch_summaries:
                summary = epoch_summaries[rank]
                if summary["epoch_index"] != rows[-1]["epoch_index"]:
                    return None
                stat = summary["stats"].get(field)
                if not stat or stat["count"] < requirement["min_samples"]:
                    return None
                if aggregate != "raw":
                    value = stat.get(aggregate)
                    if type(value) not in (int, float) or not math.isfinite(value):
                        return None
                    values.append(
                        {
                            "rank": rank,
                            "value": value,
                            "observations": selected,
                            "sample_count": stat["count"],
                        }
                    )
                    continue
                if len(raw) != stat["count"]:
                    return None
            if aggregate == "ewma" or len(raw) < requirement["min_samples"]:
                return None
            aggregators = {
                "latest": lambda x: x[-1],
                "raw": list,
                "mean": statistics.fmean,
                "sum": sum,
                "min": min,
                "max": max,
                "variance": statistics.pvariance,
                "stddev": statistics.pstdev,
            }
            values.append(
                {
                    "rank": rank,
                    "value": aggregators[requirement["aggregation"]](raw),
                    "observations": selected,
                }
            )
        windows.append({"requirement": requirement, "samples": values})
        metrics[metric] = values
    run_id = descriptor["run_id"]
    return {
        "schema_version": 1,
        "ready": True,
        "run_id": run_id,
        "step": step,
        "bundle_id": f"{run_id}:{step}",
        "calculator_profile": f"{profile['name']}:v{profile['version']}",
        "run_metadata": {k: descriptor[k] for k in ("world_size", "global_batch_size")},
        "metrics": metrics,
        "windows": windows,
        "observations": submissions,
        "current_allocation": descriptor["current_allocation"],
    }

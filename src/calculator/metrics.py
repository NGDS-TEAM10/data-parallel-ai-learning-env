"""Static calculator profile shared by the coordinator and workers."""

from dataclasses import asdict, dataclass
import re

RUN_ID = re.compile("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class MetricRequirement:
    metric: str
    group_by: tuple[str, ...]
    window: tuple[tuple[str, object], ...]
    aggregation: str
    min_samples: int
    sample_scope: str
    required_groups: str
    max_age_seconds: float | None = None
    time_anchor: str | None = None


PROFILE_NAME = "calculate_local_batch_sizes:v1"
METRIC_CATALOG = {
    "worker.local_work_seconds": {
        "value_type": "number",
        "unit": "seconds",
        "backend": "prometheus_otlp",
        "group_by": ["rank"],
        "resource_join": ["namespace", "pod_name", "pod_uid", "node_name"],
    },
    "worker.local_batch_size": {
        "value_type": "integer",
        "unit": "samples",
        "backend": "prometheus_otlp",
        "group_by": ["rank"],
        "resource_join": ["namespace", "pod_name", "pod_uid", "node_name"],
    },
    "worker.iteration_seconds": {
        "value_type": "number",
        "unit": "seconds",
        "backend": "prometheus_otlp",
        "group_by": ["rank"],
        "resource_join": ["namespace", "pod_name", "pod_uid", "node_name"],
    },
}
for _kind, _fields in {
    "iteration": {
        "data_loading_seconds": "seconds",
        "forward_seconds": "seconds",
        "backward_seconds": "seconds",
        "optimizer_seconds": "seconds",
        "loss": "scalar",
        "local_throughput": "samples/second",
        "process_cpu_seconds": "seconds",
        "step": "count",
        "epoch_index": "count",
        "allocation_version": "count",
        "local_batch_size": "samples",
        "planned_local_batch_size": "samples",
        "local_work_seconds": "seconds",
        "gradient_sync_seconds": "seconds",
        "iteration_seconds": "seconds",
        "iteration_started_at_unix_ms": "unix_ms",
        "iteration_finished_at_unix_ms": "unix_ms",
    },
    "epoch": {
        "epoch_index": "count",
        "first_step": "count",
        "last_step": "count",
        "iteration_count": "count",
        "sample_count": "samples",
        "local_work_seconds_sum": "seconds",
        "local_work_seconds_mean": "seconds",
        "iteration_seconds_sum": "seconds",
        "iteration_seconds_mean": "seconds",
        "learning_elapsed_seconds": "seconds",
        "started_at_unix_ms": "unix_ms",
        "finished_at_unix_ms": "unix_ms",
    },
    "epoch_wait": {
        "epoch_index": "count",
        "evaluation_step": "count",
        "allocation_version": "count",
        "evaluated": "boolean",
        "wait_seconds": "seconds",
    },
    "allocation_wait": {
        "step": "count",
        "epoch_index": "count",
        "allocation_version": "count",
        "allocation_wait_seconds": "seconds",
    },
    "run": {
        "last_step": "count",
        "epoch_count": "count",
        "allocation_version": "count",
        "learning_elapsed_seconds": "seconds",
        "algorithm_prep_seconds": "seconds",
        "finished_at_unix_ms": "unix_ms",
    },
}.items():
    for _field, _unit in _fields.items():
        METRIC_CATALOG[f"{_kind}.{_field}"] = {
            "value_type": "number",
            "unit": _unit,
            "backend": "prometheus_otlp",
            "metric_name": f"ngds_{_kind}_{_field}",
            "group_by": ["rank"],
            "resource_join": ["namespace", "pod_name", "pod_uid", "node_name"],
        }
CUDA_MEMORY_FIELDS = (
    "cuda_peak_allocated_bytes",
    "cuda_peak_reserved_bytes",
    "cuda_total_memory_bytes",
)
for _field in CUDA_MEMORY_FIELDS:
    METRIC_CATALOG[f"iteration.{_field}"] = {
        "value_type": "integer",
        "unit": "bytes",
        "backend": "prometheus_otlp",
        "metric_name": f"ngds_iteration_{_field}",
        "group_by": ["rank"],
        "resource_join": ["namespace", "pod_name", "pod_uid", "node_name"],
    }
for _key, _kind, _field in (
    ("worker.local_work_seconds", "iteration", "local_work_seconds"),
    ("worker.local_batch_size", "iteration", "local_batch_size"),
    ("worker.iteration_seconds", "iteration", "iteration_seconds"),
):
    METRIC_CATALOG[_key].update(
        {
            "metric_name": f"ngds_{_kind}_{_field}",
            "wire_name": f"ngds_{_kind}_{_field}",
            "source_unit": METRIC_CATALOG[_key]["unit"],
            "scope": "rank_iteration",
            "sample_fields": ["step", "epoch_index", "allocation_version", _field],
        }
    )
for _key, _item in METRIC_CATALOG.items():
    if "wire_name" in _item:
        continue
    _kind, _field = _key.split(".", 1)
    _item.update(
        {
            "wire_name": _item["metric_name"],
            "source_unit": _item["unit"],
            "scope": {
                "iteration": "rank_iteration",
                "allocation_wait": "rank_iteration",
                "epoch": "rank_epoch",
                "epoch_wait": "rank_epoch_evaluation",
                "run": "rank_run",
            }[_kind],
            "sample_fields": list(
                dict.fromkeys(
                    {
                        "iteration": ["step", "epoch_index", "allocation_version"],
                        "allocation_wait": [
                            "step",
                            "epoch_index",
                            "allocation_version",
                        ],
                        "epoch": ["epoch_index", "first_step", "last_step"],
                        "epoch_wait": [
                            "epoch_index",
                            "evaluation_step",
                            "allocation_version",
                        ],
                        "run": ["last_step", "epoch_count", "allocation_version"],
                    }[_kind]
                    + [_field]
                )
            ),
        }
    )
REQUIREMENT = MetricRequirement(
    "worker.local_work_seconds",
    ("rank",),
    (("kind", "completed_steps"), ("count", 1)),
    "latest",
    1,
    "per_group",
    "all_ranks",
)
CONTROL_FIELDS = {
    "step",
    "epoch_index",
    "allocation_version",
    "local_batch_size",
    "planned_local_batch_size",
    "local_work_seconds",
    "iteration_seconds",
    "gradient_sync_seconds",
    "data_loading_seconds",
    "forward_seconds",
    "backward_seconds",
    "optimizer_seconds",
    "loss",
    "local_throughput",
    "process_cpu_seconds",
    *CUDA_MEMORY_FIELDS,
}
MAX_WINDOW = 2048


def validate_profile(profile):
    policy = profile["evaluation_policy"]
    kinds = {
        "never",
        "every_completed_step",
        "every_n_steps",
        "every_completed_epoch",
        "every_n_epochs",
    }
    if policy.get("kind") not in kinds:
        raise ValueError("unsupported evaluation policy")
    if policy["kind"] in {"every_n_steps", "every_n_epochs"} and (
        type(policy.get("count")) is not int or not 1 <= policy["count"] <= MAX_WINDOW
    ):
        raise ValueError("invalid evaluation period")
    ewma_weights = {}
    for req in profile["requirements"]:
        field = req["metric"].split(".")[-1]
        window = req["window"]
        if (
            req.get("max_age_seconds") is not None
            or req.get("time_anchor") is not None
            or field not in CONTROL_FIELDS
            or (req["group_by"] != ["rank"])
            or (window.get("kind") not in {"completed_steps", "current_epoch"})
            or (not 1 <= window.get("count", 1) <= MAX_WINDOW)
            or (
                req["aggregation"]
                not in {
                    "latest",
                    "raw",
                    "mean",
                    "sum",
                    "min",
                    "max",
                    "variance",
                    "stddev",
                    "ewma",
                }
            )
            or (not 1 <= req["min_samples"] <= MAX_WINDOW)
            or (req["required_groups"] != "all_ranks")
        ):
            raise ValueError("unsupported control metric requirement")
        if req["aggregation"] == "ewma":
            alpha = window.get("alpha")
            if (
                window["kind"] != "current_epoch"
                or type(alpha) not in (int, float)
                or not 0 < alpha <= 1
            ):
                raise ValueError(
                    "EWMA requires a current_epoch window and 0 < alpha <= 1"
                )
            if ewma_weights.setdefault(field, alpha) != alpha:
                raise ValueError("conflicting EWMA weights for the same metric")


def evaluation_due(policy, step, epoch, epoch_end):
    kind = policy["kind"]
    return (
        kind == "every_completed_step"
        or (kind == "every_n_steps" and (step + 1) % policy["count"] == 0)
        or (kind == "every_completed_epoch" and epoch_end)
        or (
            kind == "every_n_epochs"
            and epoch_end
            and ((epoch + 1) % policy["count"] == 0)
        )
    )

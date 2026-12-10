"""Public contracts and optional input conversion for external calculators."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType
from collections.abc import Mapping
from calculator.batch import resolve_limits, valid_allocation
from calculator.metrics import MetricRequirement, REQUIREMENT, PROFILE_NAME


@dataclass(frozen=True)
class ResourceMetricRequirement:
    metric: str
    promql: str
    scope: str
    window_seconds: int = 0
    resolution_seconds: int = 15
    max_age_seconds: int = 45


class AllocationCalculator(ABC):
    resource_requirements: tuple[ResourceMetricRequirement, ...] = ()

    @property
    @abstractmethod
    def name(self): ...

    @property
    @abstractmethod
    def version(self): ...

    @property
    @abstractmethod
    def requirements(self): ...

    @property
    @abstractmethod
    def evaluation_policy(self): ...

    def should_reallocate(self, input_bundle):
        return True

    def profiling_plan(self, context):
        return None

    def prepare(self, context, observations):
        return None

    def state_dict(self):
        return {}

    def load_state_dict(self, state):
        pass

    @abstractmethod
    def calculate(self, input_bundle):
        """Return NO_CHANGE or NEW_COMPOSITION with rank-ordered local_batch_sizes."""
        ...


@dataclass(frozen=True)
class AllocationRequest:
    iteration_times: tuple[float, ...]
    global_batch_size: int
    worker_batch_limits: tuple[int, ...] = ()
    current_batch_sizes: tuple[int, ...] = ()
    step: int | None = None
    metrics: Mapping = field(default_factory=lambda: MappingProxyType({}))
    context: Mapping = field(default_factory=lambda: MappingProxyType({}))


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple((_freeze(v) for v in value))
    return value


def allocation_request_from_bundle(bundle, profile=PROFILE_NAME):
    """Optional local-work view retaining original metrics and bundle context."""
    if (
        not isinstance(bundle, dict)
        or bundle.get("calculator_profile") != profile
        or bundle.get("ready") is not True
    ):
        raise ValueError("unsupported or incomplete input bundle")
    try:
        metadata = bundle["run_metadata"]
        samples = bundle["metrics"]["worker.local_work_seconds"]
        world_size, budget = (metadata["world_size"], metadata["global_batch_size"])
        if (
            type(world_size) is not int
            or world_size < 1
            or type(budget) is not int
            or (budget < world_size)
            or (not isinstance(samples, list))
            or (len(samples) != world_size)
        ):
            raise ValueError("invalid bundle metadata")
        if any(
            (
                not isinstance(sample, dict)
                or type(sample.get("rank")) is not int
                or sample["rank"] != rank
                or (type(sample.get("value")) not in (int, float))
                or (not isfinite(sample["value"]))
                or (sample["value"] <= 0)
                for rank, sample in enumerate(samples)
            )
        ):
            raise ValueError("bundle must cover all ranks with finite values")
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("invalid bundle") from exc
    limits = resolve_limits(metadata.get("worker_batch_limits"), world_size, budget)
    current = metadata.get("current_allocation", bundle.get("current_allocation", ()))
    if current and (not valid_allocation(list(current), budget, limits)):
        raise ValueError("invalid current allocation")
    return AllocationRequest(
        tuple((s["value"] for s in samples)),
        budget,
        tuple(limits),
        tuple(current),
        bundle.get("step"),
        _freeze(bundle["metrics"]),
        _freeze({k: v for k, v in bundle.items() if k != "metrics"}),
    )

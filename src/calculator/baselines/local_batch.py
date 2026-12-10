"""Default shared calculator. Edit or replace this class between runs."""

from fractions import Fraction
from math import isfinite
from collections.abc import Sequence
from calculator.api import (
    AllocationCalculator,
    allocation_request_from_bundle,
    resolve_limits,
    REQUIREMENT,
)


class LocalBatchCalculator(AllocationCalculator):
    ngds_id = "local-batch"
    ngds_label = "LocalBatchCalculator"
    name = "calculate_local_batch_sizes"
    version = 1
    requirements = (REQUIREMENT,)
    evaluation_policy = {"kind": "every_completed_step", "version": 1}

    def calculate(self, bundle):
        request = allocation_request_from_bundle(bundle, f"{self.name}:v{self.version}")
        return {
            "kind": "NEW_COMPOSITION",
            "local_batch_sizes": calculate_local_batch_sizes(
                (
                    [
                        t / b
                        for t, b in zip(
                            request.iteration_times, request.current_batch_sizes
                        )
                    ]
                    if request.current_batch_sizes
                    else request.iteration_times
                ),
                request.global_batch_size,
                worker_batch_limits=list(request.worker_batch_limits),
            ),
        }


def calculate_local_batch_sizes(
    iteration_times: Sequence[float],
    global_batch_size: int = 128,
    *,
    worker_batch_limits: list[int] | None = None,
) -> list[int]:
    """Return positive integer batch sizes in the same order as iteration_times.

    Times must be positive, finite, and measured in the same unit. The global
    batch is divided in proportion to reciprocal time, subject to a minimum
    of one sample per rank. Ties in rounding favor the lower rank.
    """
    num_ranks = len(iteration_times)
    if num_ranks == 0:
        raise ValueError("at least one iteration time is required")
    if type(global_batch_size) is not int or global_batch_size < num_ranks:
        raise ValueError("global_batch_size must be an integer >= the number of ranks")
    weights = []
    for rank, time in enumerate(iteration_times):
        if isinstance(time, bool) or not isfinite(time) or time <= 0:
            raise ValueError(
                f"iteration time for rank {rank} must be finite and positive"
            )
        weights.append(1 / Fraction(time))
    slowest_first = sorted(range(num_ranks), key=weights.__getitem__)
    batch_sizes = [1] * num_ranks
    remaining = global_batch_size
    weight_sum = sum(weights)
    for index, rank in enumerate(slowest_first):
        if remaining * weights[rank] >= weight_sum:
            break
        remaining -= 1
        weight_sum -= weights[rank]
    remainders = {}
    for rank in slowest_first[index:]:
        quota = remaining * weights[rank] / weight_sum
        batch_sizes[rank], remainders[rank] = divmod(quota, 1)
    leftover = global_batch_size - sum(batch_sizes)
    priority = sorted(remainders, key=lambda rank: (-remainders[rank], rank))
    for rank in priority[:leftover]:
        batch_sizes[rank] += 1
    if worker_batch_limits is None:
        return batch_sizes
    limits = resolve_limits(worker_batch_limits, num_ranks, global_batch_size)
    active = list(range(num_ranks))
    remaining = global_batch_size
    over_limit = [rank for rank in active if batch_sizes[rank] > limits[rank]]
    while over_limit:
        for rank in over_limit:
            batch_sizes[rank] = limits[rank]
            remaining -= limits[rank]
        active = [rank for rank in active if rank not in over_limit]
        if not active:
            break
        shares = calculate_local_batch_sizes(
            [iteration_times[rank] for rank in active], remaining
        )
        for rank, share in zip(active, shares):
            batch_sizes[rank] = share
        over_limit = [rank for rank in active if batch_sizes[rank] > limits[rank]]
    return batch_sizes

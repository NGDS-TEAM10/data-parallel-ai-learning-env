"""Shared rank-ordered allocation constraints."""


def resolve_limits(limits, world_size, global_batch_size):
    if limits is None:
        return [global_batch_size] * world_size
    if (
        not isinstance(limits, list)
        or len(limits) != world_size
        or any((type(limit) is not int or limit < 1 for limit in limits))
        or (sum(limits) < global_batch_size)
    ):
        raise ValueError("invalid worker batch limits for global batch")
    return limits[:]


def valid_allocation(sizes, budget, limits):
    return (
        isinstance(sizes, list)
        and len(sizes) == len(limits)
        and all(
            (
                type(size) is int and 1 <= size <= limit
                for size, limit in zip(sizes, limits)
            )
        )
        and (sum(sizes) == budget)
    )


def even_allocation(budget, limits):
    """Fill equally where possible, favoring lower ranks on ties."""
    if not limits or budget < len(limits) or budget > sum(limits):
        raise ValueError("infeasible allocation budget")
    sizes = [0] * len(limits)
    active = list(range(len(limits)))
    while budget:
        share, extra = divmod(budget, len(active))
        for index, rank in enumerate(active):
            added = min(limits[rank] - sizes[rank], share + (index < extra))
            sizes[rank] += added
            budget -= added
        active = [rank for rank in active if sizes[rank] < limits[rank]]
    return sizes

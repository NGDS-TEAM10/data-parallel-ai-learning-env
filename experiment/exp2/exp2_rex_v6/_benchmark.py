"""Shared fixed-budget helpers for the proposal experiments."""

from bisect import bisect_right
from math import floor
from statistics import median

from calculator.batch import resolve_limits
from calculator.metrics import MetricRequirement


def requirement(field, aggregation, *, epoch=False, count=1):
    window = (('kind', 'current_epoch'),) if epoch else (('kind', 'completed_steps'), ('count', count))
    return MetricRequirement(f'worker.{field}', ('rank',), window, aggregation,
                             count, 'per_group', 'all_ranks')


def configuration(bundle):
    meta = bundle['run_metadata']
    budget, count = meta['global_batch_size'], meta['world_size']
    return meta['current_allocation'], budget, resolve_limits(meta.get('worker_batch_limits'), count, budget)


def decision(current, proposal):
    if proposal == current:
        return {'kind': 'NO_CHANGE'}
    return {'kind': 'NEW_COMPOSITION', 'local_batch_sizes': proposal}


def round_budget(target, budget, limits):
    """Project real-valued targets onto capped integer batches with a fixed sum."""
    low = min(1 - x for x in target)
    high = max(limit - x for limit, x in zip(limits, target))
    for _ in range(48):
        shift = (low + high) / 2
        bounded = [max(1, min(limit, x + shift)) for x, limit in zip(target, limits)]
        if sum(bounded) <= budget:
            low = shift
        else:
            high = shift
    bounded = [max(1, min(limit, x + low)) for x, limit in zip(target, limits)]
    sizes = [floor(x) for x in bounded]
    ranks = sorted(range(len(sizes)), key=lambda i: (-(bounded[i] - sizes[i]), i))
    for rank in ranks:
        if sum(sizes) == budget:
            break
        if sizes[rank] < limits[rank]:
            sizes[rank] += 1
    return sizes


def profiling_plan(context):
    current = context['initial_allocation']
    # Probe near the intended starting sizes without assuming memory grows with CPU.
    upper = min(min(context['worker_batch_limits']), max(current) * 2, 768)
    base = min(round(median(current)), upper)
    candidates = sorted({max(1, base // 4), max(1, base // 2), base, (base + upper) // 2, upper})
    return {'mode': 'local', 'batch_candidates': candidates, 'warmup_iterations': 1, 'repetitions': 3}


def profile_points(observations):
    profiles = []
    for rank in sorted(observations):
        groups = {}
        for row in observations[rank]:
            groups.setdefault(row['batch_size'], []).append(row['local_work_seconds'])
        profiles.append([[size, median(times)] for size, times in sorted(groups.items())])
    return profiles


def metrics(bundle, field):
    return [entry['value'] for entry in bundle['metrics'][f'worker.{field}']]


def solve(matrix, vector):
    """Solve a small dense system with partial pivoting."""
    rows = [row[:] + [value] for row, value in zip(matrix, vector)]
    n = len(rows)
    for col in range(n):
        pivot = max(range(col, n), key=lambda i: abs(rows[i][col]))
        rows[col], rows[pivot] = rows[pivot], rows[col]
        divisor = rows[col][col]
        rows[col] = [value / divisor for value in rows[col]]
        for i, row in enumerate(rows):
            if i != col:
                rows[i] = [a - row[col] * b for a, b in zip(row, rows[col])]
    return [row[-1] for row in rows]


def profiled_limits(profiles, budget, limits):
    # Keep proposed sizes within measured memory bounds whenever feasible.
    tested = [min(limit, points[-1][0]) for points, limit in zip(profiles, limits)]
    return tested if sum(tested) >= budget else limits


def minimize_slowest(curves, factors, budget, limits, current):
    # An integer feasibility search minimizes the slowest predicted rank under
    # the same budget constraints without an external continuous SLSQP solver.
    scaled = [[value * factor for value in curve] for curve, factor in zip(curves, factors)]
    values = sorted({value for curve in scaled for value in curve})
    low, high = 0, len(values) - 1
    while low < high:
        mid = (low + high) // 2
        possible = [bisect_right(curve, values[mid]) for curve in scaled]
        if min(possible) >= 1 and sum(possible) >= budget:
            high = mid
        else:
            low = mid + 1
    possible = [min(limit, bisect_right(curve, values[low])) for curve, limit in zip(scaled, limits)]
    return round_budget(current, budget, possible)

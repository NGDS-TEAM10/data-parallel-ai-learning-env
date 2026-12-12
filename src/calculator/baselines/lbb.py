"""LBB v2 with fine and rapid tuning under NGDS constraints."""

from bisect import bisect_left, bisect_right
from itertools import accumulate
from statistics import fmean

from calculator.api import AllocationCalculator
from ._benchmark import configuration, decision, metrics, requirement, solve


def cubic_fit(points):
    scale = points[-1][0]
    degree = min(3, len(points) - 1)
    powers = [[(size / scale) ** k for k in range(degree + 1)] for size, _ in points]
    matrix = [
        [sum(row[i] * row[j] for row in powers) for j in range(degree + 1)]
        for i in range(degree + 1)
    ]
    vector = [
        sum(row[k] * t for row, (_, t) in zip(powers, points))
        for k in range(degree + 1)
    ]
    coefficients = solve(matrix, vector)
    return scale, coefficients


def cubic_curve(points, limit):
    scale, coefficients = cubic_fit(points)

    def predict(size):
        x = min(size / scale, 1.0)
        inside = sum(a * x**k for k, a in enumerate(coefficients))
        tail = max(0.0, sum(k * a for k, a in enumerate(coefficients)))
        return max(1e-9, inside + tail * max(0, size / scale - 1))

    return list(accumulate((predict(size) for size in range(1, limit + 1)), max))


def minimize_spread(curves, budget, current):
    """Find the smallest feasible max-minus-min time on monotone integer curves."""
    times = sorted({time for curve in curves for time in curve})
    best = float("inf")
    allocation = current
    for low in times:
        lower = [bisect_left(curve, low) + 1 for curve in curves]
        if sum(lower) > budget or any(
            size > len(curve) for size, curve in zip(lower, curves)
        ):
            break
        lo, hi = bisect_left(times, low), len(times) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            upper = [bisect_right(curve, times[mid]) for curve in curves]
            if sum(upper) >= budget and all(a <= b for a, b in zip(lower, upper)):
                hi = mid
            else:
                lo = mid + 1
        if times[lo] - low >= best:
            continue
        best = times[lo] - low
        upper = [bisect_right(curve, times[lo]) for curve in curves]
        allocation = lower[:]
        remaining = budget - sum(allocation)
        for targets in (current, upper):
            for rank, target in enumerate(targets):
                amount = min(
                    remaining, max(0, min(target, upper[rank]) - allocation[rank])
                )
                allocation[rank] += amount
                remaining -= amount
    return allocation


def lbb_profiling_plan(context):
    upper = min(min(context["worker_batch_limits"]), 256)
    candidates = [2**power for power in range(1, 9) if 2**power <= upper]
    return {
        "mode": "local",
        "batch_candidates": candidates or [1],
        "warmup_iterations": 0,
        "repetitions": 9,
    }


def lbb_profile_points(observations):
    profiles = []
    for rank in sorted(observations):
        grouped = {}
        for row in observations[rank]:
            grouped.setdefault(row["batch_size"], []).append(row["local_work_seconds"])
        profiles.append(
            [
                [size, representative_profile_time(values)]
                for size, values in sorted(grouped.items())
            ]
        )
    return profiles


def representative_profile_time(values):
    if len(values) in (5, 7, 9):
        middle = len(values) // 2
        return fmean(sorted(values)[middle - 1 : middle + 2])
    return fmean(values)


def rapid_curves(startup_costs, times, current, limits):
    curves = []
    for offset, time, batch, limit in zip(startup_costs, times, current, limits):
        startup = min(max(0.0, offset), time * (1 - 1e-9))
        slope = (time - startup) / batch
        curves.append([startup + slope * size for size in range(1, limit + 1)])
    return curves


class LBBCalculator(AllocationCalculator):
    """LBB's spread objective and fine/rapid tuning under NGDS constraints."""

    ngds_id = "lbb-author-aligned"
    ngds_label = "LBB (fine and rapid tuning)"
    name = "lbb_author_aligned"
    version = 2
    evaluation_policy = {"kind": "every_completed_step", "version": 1}
    requirements = (requirement("local_work_seconds", "latest"),)
    fine_threshold = 0.06
    rapid_threshold = 0.15
    rapid_cooldown = 30

    def __init__(self):
        self.profiles = []
        self.last_rapid_step = None

    def profiling_plan(self, context):
        return lbb_profiling_plan(context)

    def prepare(self, context, observations):
        self.profiles = lbb_profile_points(observations)
        curves = [
            cubic_curve(points, limit)
            for points, limit in zip(self.profiles, context["worker_batch_limits"])
        ]
        return minimize_spread(
            curves, context["global_batch_size"], context["initial_allocation"]
        )

    def calculate(self, bundle):
        current, budget, limits = configuration(bundle)
        times = metrics(bundle, "local_work_seconds")
        slow = max(range(len(times)), key=times.__getitem__)
        fast = min(range(len(times)), key=times.__getitem__)
        spread = (times[slow] - times[fast]) / fmean(times)
        if spread <= self.fine_threshold:
            return decision(current, current)

        step = bundle["step"]
        can_rapid = (
            self.last_rapid_step is None
            or step - self.last_rapid_step >= self.rapid_cooldown
        )
        if spread > self.rapid_threshold and can_rapid:
            startup_costs = [cubic_fit(points)[1][0] for points in self.profiles]
            curves = rapid_curves(startup_costs, times, current, limits)
            self.last_rapid_step = step
            return decision(current, minimize_spread(curves, budget, current))

        if current[slow] <= 1 or current[fast] >= limits[fast]:
            return decision(current, current)
        proposal = current[:]
        proposal[slow] -= 1
        proposal[fast] += 1
        return decision(current, proposal)

    def state_dict(self):
        return {"profiles": self.profiles, "last_rapid_step": self.last_rapid_step}

    def load_state_dict(self, state):
        self.profiles = state["profiles"]
        self.last_rapid_step = state["last_rapid_step"]

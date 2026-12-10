"""Fixed-budget LBB adaptation: cubic warm-up model and event-driven rebalance."""

from itertools import accumulate
from statistics import median
from calculator.api import AllocationCalculator
from ._benchmark import (
    configuration,
    decision,
    metrics,
    profile_points,
    profiled_limits,
    profiling_plan,
    minimize_slowest,
    requirement,
    solve,
)


def cubic_curve(points, limit):
    scale = points[-1][0]
    degree = min(3, len(points) - 1)
    powers = [[(size / scale) ** k for k in range(degree + 1)] for size, _ in points]
    matrix = [
        [sum((row[i] * row[j] for row in powers)) for j in range(degree + 1)]
        for i in range(degree + 1)
    ]
    vector = [
        sum((row[k] * t for row, (_, t) in zip(powers, points)))
        for k in range(degree + 1)
    ]
    coefficients = solve(matrix, vector)

    def predict(size):
        x = min(size / scale, 1.0)
        inside = sum((a * x**k for k, a in enumerate(coefficients)))
        tail = max(0.0, sum((k * a for k, a in enumerate(coefficients))))
        return max(1e-09, inside + tail * max(0, size / scale - 1))

    return list(accumulate((predict(size) for size in range(1, limit + 1)), max))


class LBBCalculator(AllocationCalculator):
    ngds_id = "lbb-proposal"
    ngds_label = "LBB (integer solver)"
    name = "lbb_proposal"
    version = 1
    evaluation_policy = {"kind": "every_n_steps", "count": 8, "version": 1}
    requirements = (requirement("local_work_seconds", "raw", count=8),)

    def __init__(self):
        self.profiles = []

    def profiling_plan(self, context):
        return profiling_plan(context)

    def prepare(self, context, observations):
        self.profiles = profile_points(observations)
        current, budget = (context["initial_allocation"], context["global_batch_size"])
        limits = profiled_limits(self.profiles, budget, context["worker_batch_limits"])
        curves = [
            cubic_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        return minimize_slowest(curves, [1.0] * len(curves), budget, limits, current)

    def calculate(self, bundle):
        current, budget, limits = configuration(bundle)
        limits = profiled_limits(self.profiles, budget, limits)
        windows = metrics(bundle, "local_work_seconds")
        samples = [
            [
                time
                for time, row in zip(times, rank["observations"])
                if row["allocation_version"]
                == rank["observations"][-1]["allocation_version"]
            ]
            for times, rank in zip(
                windows, bundle["metrics"]["worker.local_work_seconds"]
            )
        ]
        if min(map(len, samples)) < 4:
            return decision(current, current)
        actual = [median(times) for times in samples]
        if max(actual) < 1.1 * min(actual):
            return decision(current, current)
        curves = [
            cubic_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        factors = [
            time / curve[min(size, len(curve)) - 1]
            for time, size, curve in zip(actual, current, curves)
        ]
        proposal = minimize_slowest(curves, factors, budget, limits, current)
        estimated = max(
            (
                curve[size - 1] * factor
                for curve, size, factor in zip(curves, proposal, factors)
            )
        )
        return decision(
            current, proposal if estimated < 0.97 * max(actual) else current
        )

    def state_dict(self):
        return {"profiles": self.profiles}

    def load_state_dict(self, state):
        self.profiles = state["profiles"]

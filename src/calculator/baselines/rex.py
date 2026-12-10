"""REX local scheduling: cubic spline, GP acquisition, and distribution shifts."""

from bisect import bisect_right
from itertools import accumulate, groupby
from math import erfc, exp, sqrt
from statistics import median
from calculator.api import AllocationCalculator
from ._benchmark import (
    configuration,
    decision,
    minimize_slowest,
    profile_points,
    profiled_limits,
    profiling_plan,
    requirement,
    solve,
)

SHORT = 8
LONG = 24


def spline_curve(points, limit):
    """Natural cubic spline inside measured knots, with linear tails."""
    x, y = zip(*points)
    n = len(x)
    if n == 1:
        return [y[0]] * limit
    widths = [right - left for left, right in zip(x, x[1:])]
    slopes = [(right - left) / width for left, right, width in zip(y, y[1:], widths)]
    matrix = [[0.0] * n for _ in x]
    matrix[0][0] = matrix[-1][-1] = 1.0
    rhs = [0.0] * n
    for i in range(1, n - 1):
        lo, hi = widths[i - 1 : i + 1]
        matrix[i][i - 1 : i + 2] = (lo, 2 * (lo + hi), hi)
        rhs[i] = 6 * (slopes[i] - slopes[i - 1])
    second = solve(matrix, rhs)

    def predict(size):
        if size <= x[0]:
            return y[0] + max(0, slopes[0]) * (size - x[0])
        if size >= x[-1]:
            return y[-1] + max(0, slopes[-1]) * (size - x[-1])
        i = bisect_right(x, size) - 1
        h = widths[i]
        b = (size - x[i]) / h
        a = 1 - b
        return (
            a * y[i]
            + b * y[i + 1]
            + ((a**3 - a) * second[i] + (b**3 - b) * second[i + 1]) * h * h / 6
        )

    return list(
        accumulate((max(1e-09, predict(size)) for size in range(1, limit + 1)), max)
    )


def mann_whitney_p(first, second):
    """Two-sided asymptotic U test with continuity and tie corrections."""
    values = sorted([(x, 0) for x in first] + [(x, 1) for x in second])
    m, n = (len(first), len(second))
    rank_sum = ties = seen = 0
    for _, group in groupby(values, key=lambda item: item[0]):
        group = list(group)
        k = len(group)
        rank_sum += sum((tag == 0 for _, tag in group)) * (seen + (k + 1) / 2)
        ties += k**3 - k
        seen += k
    u = rank_sum - m * (m + 1) / 2
    variance = m * n / 12 * (seen + 1 - ties / (seen * (seen - 1)))
    if variance <= 0:
        return 1.0
    z = max(0, abs(u - m * n / 2) - 0.5) / sqrt(variance)
    return erfc(z / sqrt(2))


def acquisition(curve, points, factor, sizes):
    """Rank-wise GP residual around the spline mean, using an LCB acquisition."""
    points = sorted(points.items())
    scale = max(8, len(curve) / 4)

    def kernel(x, y):
        return exp(-0.5 * ((x - y) / scale) ** 2)

    matrix = [
        [kernel(x, y) + (0.025 if x == y else 0) for y, _ in points] for x, _ in points
    ]
    residual = [value / (curve[x - 1] * factor) - 1 for x, value in points]
    weights = solve(matrix, residual)
    result = {}
    for size in sizes:
        covariance = [kernel(x, size) for x, _ in points]
        inv = solve(matrix, covariance)
        deviation = sqrt(max(0, 1 - sum((a * b for a, b in zip(covariance, inv)))))
        mean = 1 + sum((a * b for a, b in zip(covariance, weights)))
        result[size] = max(0.1, mean - 0.1 * deviation) * curve[size - 1] * factor
    return result


def candidate_allocations(current, suggested, limits):
    candidates = {tuple(current), tuple(suggested)}
    for base in (current, suggested):
        for source in range(len(base)):
            for target in range(len(base)):
                if source == target:
                    continue
                cap = min(base[source] - 1, limits[target] - base[target])
                for amount in {
                    min(cap, max(1, sum(base) // 48)),
                    min(cap, max(1, sum(base) // 12)),
                }:
                    if amount > 0:
                        candidate = base[:]
                        candidate[source] -= amount
                        candidate[target] += amount
                        candidates.add(tuple(candidate))
    return candidates


class REXCalculator(AllocationCalculator):
    ngds_id = "rex-proposal"
    ngds_label = "REX (proposal scope)"
    name = "rex_proposal"
    version = 1
    evaluation_policy = {"kind": "every_n_steps", "count": 4, "version": 1}
    requirements = (requirement("local_work_seconds", "raw", count=SHORT + LONG),)

    def __init__(self):
        self.profiles = []
        self.online = []
        self.hits = 0

    def profiling_plan(self, context):
        return profiling_plan(context)

    def prepare(self, context, observations):
        self.profiles = profile_points(observations)
        self.online = [[] for _ in self.profiles]
        current, budget = (context["initial_allocation"], context["global_batch_size"])
        limits = profiled_limits(self.profiles, budget, context["worker_batch_limits"])
        curves = [
            spline_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        return minimize_slowest(curves, [1.0] * len(curves), budget, limits, current)

    def calculate(self, bundle):
        current, budget, limits = configuration(bundle)
        groups = bundle["metrics"]["worker.local_work_seconds"]
        if any(
            (
                rank["observations"][0]["allocation_version"]
                != rank["observations"][-1]["allocation_version"]
                for rank in groups
            )
        ):
            self.hits = 0
            return decision(current, current)
        recent = [median(rank["value"][-SHORT:]) for rank in groups]
        baseline = [median(rank["value"][:LONG]) for rank in groups]
        changed = any(
            (
                abs(now / before - 1) >= 0.08
                and mann_whitney_p(rank["value"][:LONG], rank["value"][-SHORT:])
                < 0.05 / len(groups)
                for rank, now, before in zip(groups, recent, baseline)
            )
        )
        self.hits = self.hits + 1 if changed else 0
        if self.hits < 2:
            return decision(current, current)
        self.hits = 0
        limits = profiled_limits(self.profiles, budget, limits)
        curves = [
            spline_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        factors = [
            now / curve[min(size, len(curve)) - 1]
            for now, curve, size in zip(recent, curves, current)
        ]
        suggested = minimize_slowest(curves, factors, budget, limits, current)
        if any((size > limit for size, limit in zip(current, limits))):
            return decision(current, suggested)
        candidates = candidate_allocations(current, suggested, limits)
        scores = []
        for i, (curve, factor) in enumerate(zip(curves, factors)):
            self.online[i] = [pair for pair in self.online[i] if pair[0] != current[i]][
                -5:
            ] + [[current[i], recent[i]]]
            known = {
                size: value * factor
                for size, value in self.profiles[i]
                if size <= len(curve)
            }
            known.update(
                ((size, value) for size, value in self.online[i] if size <= len(curve))
            )
            scores.append(
                acquisition(
                    curve, known, factor, {candidate[i] for candidate in candidates}
                )
            )
        best = min(
            candidates,
            key=lambda sizes: (
                max((score[size] for score, size in zip(scores, sizes))),
                sum((abs(a - b) for a, b in zip(current, sizes))),
                sizes,
            ),
        )
        return decision(current, list(best))

    def state_dict(self):
        return {"profiles": self.profiles, "online": self.online, "hits": self.hits}

    def load_state_dict(self, state):
        self.profiles, self.online, self.hits = (
            state["profiles"],
            state["online"],
            state["hits"],
        )

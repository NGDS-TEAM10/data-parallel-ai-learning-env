"""REX local scheduling: cubic spline, GP acquisition, and distribution shifts."""

from bisect import bisect_right
from copy import deepcopy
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

# Project window lengths; paper Table 5 instead uses epoch length and ~10%.
SHORT = 8
LONG = 24
ALPHA_SHORT = 0.10
ALPHA_LONG = 0.05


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
        matrix[i][i - 1 : i + 2] = lo, 2 * (lo + hi), hi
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
        accumulate((max(1e-9, predict(size)) for size in range(1, limit + 1)), max)
    )


def mann_whitney_p(first, second):
    """Two-sided asymptotic U test with continuity and tie corrections."""
    values = sorted([(x, 0) for x in first] + [(x, 1) for x in second])
    m, n = len(first), len(second)
    rank_sum = ties = seen = 0
    for _, group in groupby(values, key=lambda item: item[0]):
        group = list(group)
        k = len(group)
        rank_sum += sum(tag == 0 for _, tag in group) * (seen + (k + 1) / 2)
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
        deviation = sqrt(max(0, 1 - sum(a * b for a, b in zip(covariance, inv))))
        mean = 1 + sum(a * b for a, b in zip(covariance, weights))
        result[size] = max(0.1, mean - 0.10 * deviation) * curve[size - 1] * factor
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
    version = 2
    calculator_api_version = 1
    evaluation_policy = {"kind": "every_completed_step", "version": 1}
    requirements = (requirement("local_work_seconds", "raw", count=LONG),)

    def __init__(self):
        self.profiles = []
        self.online = []
        self.reset_detection()

    def reset_detection(self):
        self.detection_stream = None
        self.last_step = None
        self.detected_until = {}
        self.last_changes = []

    def profiling_plan(self, context):
        return profiling_plan(context)

    def prepare(self, context, observations):
        self.reset_detection()
        self.profiles = profile_points(observations)
        self.online = [[] for _ in self.profiles]
        current, budget = context["initial_allocation"], context["global_batch_size"]
        limits = profiled_limits(self.profiles, budget, context["worker_batch_limits"])
        curves = [
            spline_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        return minimize_slowest(curves, [1.0] * len(curves), budget, limits, current)

    def should_reallocate(self, bundle):
        """Algorithm 3: AND the two within-window tests for each worker."""
        groups = bundle["metrics"]["worker.local_work_seconds"]
        step, attempt = bundle["step"], bundle["run_id"]
        if (
            self.detection_stream is not None
            and attempt == self.detection_stream[0]
            and step <= self.last_step
        ):
            return False
        if not groups or any(not group["observations"] for group in groups):
            return False
        versions = [group["observations"][-1]["allocation_version"] for group in groups]
        if len(set(versions)) != 1:
            return False
        stream = [attempt, versions[0]]
        if stream != self.detection_stream:
            self.reset_detection()
            self.detection_stream = stream
        self.last_step = step
        self.last_changes = []
        for group in groups:
            rank = str(group["rank"])  # Stable keys across JSON checkpoints.
            rows = [
                row
                for row in group["observations"]
                if row["allocation_version"] == versions[0]
                and row["step"] > self.detected_until.get(rank, -1)
            ][-LONG:]
            if len(rows) < LONG or [row["step"] for row in rows] != list(
                range(step - LONG + 1, step + 1)
            ):
                continue
            long = [row["local_work_seconds"] for row in rows]
            short = long[-SHORT:]
            p_short = mann_whitney_p(short[: SHORT // 2], short[SHORT // 2 :])
            p_long = mann_whitney_p(long[: LONG // 2], long[LONG // 2 :])
            if p_short <= ALPHA_SHORT and p_long <= ALPHA_LONG:
                direction = (
                    "straggler"
                    if sum(long[LONG // 2 :]) > sum(long[: LONG // 2])
                    else "recovered"
                )
                self.last_changes.append(
                    {
                        "rank": group["rank"],
                        "p_short": p_short,
                        "p_long": p_long,
                        "direction": direction,
                        "long_window": LONG,
                    }
                )
                # Ignore old observations still present in overlapping RAW bundles.
                self.detected_until[rank] = step
        return bool(self.last_changes)

    def calculate(self, bundle):
        """Choose an allocation after should_reallocate approves this bundle."""
        current, budget, limits = configuration(bundle)
        groups = bundle["metrics"]["worker.local_work_seconds"]
        recent = [median(rank["value"][-SHORT:]) for rank in groups]
        limits = profiled_limits(self.profiles, budget, limits)
        curves = [
            spline_curve(points, limit) for points, limit in zip(self.profiles, limits)
        ]
        factors = [
            now / curve[min(size, len(curve)) - 1]
            for now, curve, size in zip(recent, curves, current)
        ]
        suggested = minimize_slowest(curves, factors, budget, limits, current)
        if any(size > limit for size, limit in zip(current, limits)):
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
                (size, value) for size, value in self.online[i] if size <= len(curve)
            )
            scores.append(
                acquisition(
                    curve, known, factor, {candidate[i] for candidate in candidates}
                )
            )
        best = min(
            candidates,
            key=lambda sizes: (
                max(score[size] for score, size in zip(scores, sizes)),
                sum(abs(a - b) for a, b in zip(current, sizes)),
                sizes,
            ),
        )
        return decision(current, list(best))

    def state_dict(self):
        return deepcopy(
            {
                "schema_version": 2,
                "profiles": self.profiles,
                "online": self.online,
                "detection_stream": self.detection_stream,
                "last_step": self.last_step,
                "detected_until": self.detected_until,
                "last_changes": self.last_changes,
            }
        )

    def load_state_dict(self, state):
        if state.get("schema_version") != 2:
            raise ValueError("REX checkpoint schema mismatch")
        for name in (
            "profiles",
            "online",
            "detection_stream",
            "last_step",
            "detected_until",
            "last_changes",
        ):
            setattr(self, name, deepcopy(state[name]))

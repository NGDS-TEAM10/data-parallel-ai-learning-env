"""Standalone NGDS calculator for the remote cluster SDK."""

from calculator.api import AllocationCalculator, MetricRequirement

from bisect import bisect_left
from bisect import bisect_right
from copy import deepcopy
from dataclasses import replace
from itertools import accumulate
from itertools import groupby
from math import erfc
from math import floor
from math import sqrt
from statistics import fmean
from statistics import median

# Source: batch_limits.py

def resolve_limits(limits, world_size, global_batch_size):
    if limits is None:
        return [global_batch_size] * world_size
    if (not isinstance(limits, list) or len(limits) != world_size
            or any(type(limit) is not int or limit < 1 for limit in limits)
            or sum(limits) < global_batch_size):
        raise ValueError("invalid worker batch limits for global batch")
    return limits[:]

# Source: _benchmark.py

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

# Source: _profile_interpolation.py

def endpoint_slope(width, other_width, slope, other_slope):
    derivative = ((2 * width + other_width) * slope - width * other_slope) / (width + other_width)
    if derivative * slope <= 0:
        return 0.0
    if slope * other_slope <= 0 and abs(derivative) > 3 * abs(slope):
        return 3 * slope
    return derivative

def batch_time_curve(points, limit, *, cubic):
    sizes, times = zip(*points)
    if len(points) == 1:
        return [times[0]] * limit
    widths = [b - a for a, b in zip(sizes, sizes[1:])]
    slopes = [(b - a) / width for a, b, width in zip(times, times[1:], widths)]
    derivatives = [slopes[0]]
    for left, right, h_left, h_right in zip(slopes, slopes[1:], widths, widths[1:]):
        w_left, w_right = 2 * h_right + h_left, h_right + 2 * h_left
        derivatives.append((w_left + w_right) / (w_left / left + w_right / right)
                           if left * right > 0 else 0.0)
    derivatives.append(slopes[-1])
    if len(slopes) > 1:
        derivatives[0] = endpoint_slope(widths[0], widths[1], slopes[0], slopes[1])
        derivatives[-1] = endpoint_slope(widths[-1], widths[-2], slopes[-1], slopes[-2])

    def predict(size):
        index = min(len(widths) - 1, max(0, bisect_right(sizes, size) - 1))
        fraction = (size - sizes[index]) / widths[index]
        start, end = times[index:index + 2]
        if not cubic or not 0 <= fraction <= 1:
            return max(1e-9, start + fraction * (end - start))
        u = fraction
        return ((1 + 2 * u) * (1 - u) ** 2 * start + u ** 2 * (3 - 2 * u) * end
                + widths[index] * u * (1 - u)
                * ((1 - u) * derivatives[index] - u * derivatives[index + 1]))

    return [predict(size) for size in range(1, limit + 1)]

# Source: rex.py

SHORT = 8

LONG = 24

def mann_whitney_p(first, second):
    """Two-sided asymptotic U test with continuity and tie corrections."""
    values = sorted([(x, 0) for x in first] + [(x, 1) for x in second])
    m, n = len(first), len(second)
    rank_sum = ties = seen = 0
    for _, group in groupby(values, key=lambda item: item[0]):
        group = list(group)
        k = len(group)
        rank_sum += sum(tag == 0 for _, tag in group) * (seen + (k + 1) / 2)
        ties += k ** 3 - k
        seen += k
    u = rank_sum - m * (m + 1) / 2
    variance = m * n / 12 * (seen + 1 - ties / (seen * (seen - 1)))
    if variance <= 0:
        return 1.0
    z = max(0, abs(u - m * n / 2) - .5) / sqrt(variance)
    return erfc(z / sqrt(2))

# Source: lbb.py

def cubic_fit(points):
    scale = points[-1][0]
    degree = min(3, len(points) - 1)
    powers = [[(size / scale) ** k for k in range(degree + 1)] for size, _ in points]
    matrix = [[sum(row[i] * row[j] for row in powers) for j in range(degree + 1)]
              for i in range(degree + 1)]
    vector = [sum(row[k] * t for row, (_, t) in zip(powers, points)) for k in range(degree + 1)]
    coefficients = solve(matrix, vector)
    return scale, coefficients

def cubic_curve(points, limit):
    scale, coefficients = cubic_fit(points)

    def predict(size):
        x = min(size / scale, 1.0)
        inside = sum(a * x ** k for k, a in enumerate(coefficients))
        tail = max(0.0, sum(k * a for k, a in enumerate(coefficients)))
        return max(1e-9, inside + tail * max(0, size / scale - 1))

    return list(accumulate((predict(size) for size in range(1, limit + 1)), max))

def minimize_spread(curves, budget, current):
    """Find the smallest feasible max-minus-min time on monotone integer curves."""
    times = sorted({time for curve in curves for time in curve})
    best = float('inf')
    allocation = current
    for low in times:
        lower = [bisect_left(curve, low) + 1 for curve in curves]
        if sum(lower) > budget or any(size > len(curve) for size, curve in zip(lower, curves)):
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
                amount = min(remaining, max(0, min(target, upper[rank]) - allocation[rank]))
                allocation[rank] += amount
                remaining -= amount
    return allocation

def lbb_profiling_plan(context):
    upper = min(min(context['worker_batch_limits']), 256)
    candidates = [2 ** power for power in range(1, 9) if 2 ** power <= upper]
    return {'mode': 'local', 'batch_candidates': candidates or [1],
            'warmup_iterations': 0, 'repetitions': 9}

def lbb_profile_points(observations):
    profiles = []
    for rank in sorted(observations):
        grouped = {}
        for row in observations[rank]:
            grouped.setdefault(row['batch_size'], []).append(row['local_work_seconds'])
        profiles.append([
            [size, representative_profile_time(values)]
            for size, values in sorted(grouped.items())
        ])
    return profiles

def representative_profile_time(values):
    if len(values) in (5, 7, 9):
        middle = len(values) // 2
        return fmean(sorted(values)[middle - 1:middle + 2])
    return fmean(values)

def rapid_curves(startup_costs, times, current, limits):
    curves = []
    for offset, time, batch, limit in zip(startup_costs, times, current, limits):
        startup = min(max(0.0, offset), time * (1 - 1e-9))
        slope = (time - startup) / batch
        curves.append([startup + slope * size for size in range(1, limit + 1)])
    return curves

# Source: omnilearn.py

SHORT_WINDOW = 8

LONG_WINDOW = 24

STEP_POLICY = {'kind': 'every_n_steps', 'count': 4, 'version': 1}

class OmniLearnCalculator(AllocationCalculator):
    ngds_id = 'omnilearn-proposal'
    ngds_label = 'OmniLearn (BSP deadband)'
    name = 'omnilearn_proposal'
    version = 2
    calculator_api_version = 1
    evaluation_policy = {'kind': 'every_completed_epoch', 'version': 1}
    requirements = (
        requirement('forward_seconds', 'mean', epoch=True),
        requirement('backward_seconds', 'mean', epoch=True),
    )
    deadband_threshold = 0.2

    def calculate(self, bundle):
        means = [forward + backward for forward, backward in zip(
            metrics(bundle, 'forward_seconds'), metrics(bundle, 'backward_seconds')
        )]
        return self.allocate(bundle, means)

    def allocate(self, bundle, means):
        current, budget, limits = configuration(bundle)
        if any(work <= 0 for work in means):
            return decision(current, current)

        average = fmean(means)
        targets = []
        for size, work in zip(current, means):
            candidate = size * (average / work)
            if abs(candidate - size) / candidate < self.deadband_threshold:
                candidate = size
            targets.append(candidate)
        return decision(current, round_budget(targets, budget, limits))

class StepOmniLearnCalculator(OmniLearnCalculator):
    """Shorter evaluation cadence with the original deadband as a control."""

    ngds_id = 'omnilearn-step'
    ngds_label = 'OmniLearn (step deadband)'
    name = 'omnilearn_step'
    evaluation_policy = STEP_POLICY
    requirements = (
        requirement('forward_seconds', 'raw', count=LONG_WINDOW),
        requirement('backward_seconds', 'raw', count=LONG_WINDOW),
    )

    def calculate(self, bundle):
        rows_by_rank = bundle['observations']
        windows = [[row['forward_seconds'] + row['backward_seconds'] for row in rows]
                   for _, rows in sorted(rows_by_rank.items())]
        return self.allocate(bundle, [fmean(window[-SHORT_WINDOW:]) for window in windows])

class PersistentOmniLearnCalculator(StepOmniLearnCalculator):
    """Confirm a new compute regime, then rebalance against that regime."""

    ngds_id = 'omnilearn-persistent'
    ngds_label = 'OmniLearn (persistent change)'
    name = 'omnilearn_persistent'
    deadband_threshold = 0.0
    observation_count = LONG_WINDOW
    minimum_shift = 0.08
    minimum_gain = 0.01
    search_on_change_only = False

    def __init__(self):
        self.reference = []

    def calculate(self, bundle):
        current, _, limits = configuration(bundle)
        windows = [
            [(row['forward_seconds'] + row['backward_seconds']) / row['local_batch_size']
             for row in rows[-self.observation_count:]]
            for _, rows in sorted(bundle['observations'].items())
        ]
        if any(len(window) < self.observation_count for window in windows):
            return decision(current, current)

        changed = self.update_reference(bundle, windows)
        if not self.should_search(changed):
            return decision(current, current)

        costs = self.allocation_costs()
        means = [size * cost for size, cost in zip(current, costs)]
        if any(work <= 0 for work in means):
            return decision(current, current)
        curves = self.time_curves(current, limits, means)
        result = self.choose_allocation(bundle, means, curves)
        proposal = result.get('local_batch_sizes', current)
        current_time = self.estimated_current_time(current, means, curves)
        proposed_time = (max(curve[size - 1] for curve, size in zip(curves, proposal))
                         if curves is not None else max(size * cost for size, cost in zip(proposal, costs)))
        if proposed_time >= current_time * (1 - self.minimum_gain):
            return decision(current, current)
        return result

    def estimated_current_time(self, current, means, curves):
        return max(means)

    def time_curves(self, current, limits, means):
        return None

    def should_search(self, changed):
        return changed or not self.search_on_change_only

    def allocation_costs(self):
        return [median(reference) for reference in self.reference]

    def choose_allocation(self, bundle, means, curves):
        return self.allocate(bundle, means)

    def update_reference(self, bundle, windows):
        return self.update_reference_windows(windows, windows, self.reference)

    def update_reference_windows(self, costs, signals, signal_reference):
        if not self.reference:
            self.reference[:] = costs
            signal_reference[:] = signals
            return True

        changed = False
        count = STEP_POLICY['count']
        for rank, (reference, signal, cost) in enumerate(zip(signal_reference, signals, costs)):
            recent = signal[-count:]
            baseline = median(reference)
            low = baseline * (1 - self.minimum_shift)
            high = baseline * (1 + self.minimum_shift)
            if low <= min(recent) <= max(recent) <= high:
                self.reference[rank] = (self.reference[rank] + cost[-count:])[-LONG_WINDOW:]
                signal_reference[rank] = (reference + recent)[-LONG_WINDOW:]
            elif ((min(recent) > high or max(recent) < low)
                  and mann_whitney_p(reference[-len(recent):], recent) <= .10
                  and mann_whitney_p(reference, recent) <= .05):
                self.reference[rank] = cost[-count:]
                signal_reference[rank] = recent
                changed = True
        return changed

    def state_dict(self):
        return {'reference': [samples[:] for samples in self.reference]}

    def load_state_dict(self, state):
        self.reference = [samples[:] for samples in state['reference']]

class SpreadAllocationOmniLearnCalculator(PersistentOmniLearnCalculator):
    """Use LBB's integer spread objective with the same observed costs."""

    ngds_id = 'omnilearn-persistent-spread'
    ngds_label = 'OmniLearn (persistent change, LBB allocation)'
    name = 'omnilearn_persistent_spread'

    def choose_allocation(self, bundle, means, curves):
        current, budget, limits = configuration(bundle)
        if curves is None:
            curves = [[size * (work / batch) for size in range(1, limit + 1)]
                      for work, batch, limit in zip(means, current, limits)]
        return decision(current, minimize_spread(curves, budget, current))

class LBBProfileOmniLearnCalculator(PersistentOmniLearnCalculator):
    """Use LBB probes, startup allocation, and an online affine cost model."""

    ngds_id = 'omnilearn-persistent-lbb-profile'
    ngds_label = 'OmniLearn (persistent change, LBB profile)'
    name = 'omnilearn_persistent_lbb_profile'
    profile_points = staticmethod(lbb_profile_points)

    def __init__(self):
        super().__init__()
        self.startup_costs = []

    def profiling_plan(self, context):
        return {**lbb_profiling_plan(context), 'compute_only': True}

    def prepare(self, context, observations):
        profiles = self.profile_points(observations)
        self.startup_costs = [cubic_fit(points)[1][0] for points in profiles]
        curves = self.startup_curves(profiles, context['worker_batch_limits'])
        return minimize_spread(curves, context['global_batch_size'], context['initial_allocation'])

    def startup_curves(self, profiles, limits):
        return [cubic_curve(points, limit) for points, limit in zip(profiles, limits)]

    def time_curves(self, current, limits, means):
        if not self.startup_costs:
            return None
        return rapid_curves(self.startup_costs, means, current, limits)

    def state_dict(self):
        return {**super().state_dict(), 'startup_costs': self.startup_costs}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.startup_costs = state['startup_costs']

class LBBProfileSpreadOmniLearnCalculator(LBBProfileOmniLearnCalculator, SpreadAllocationOmniLearnCalculator):
    ngds_id = 'omnilearn-persistent-lbb-profile-spread'
    ngds_label = 'OmniLearn (persistent change, LBB profile and allocation)'
    name = 'omnilearn_persistent_lbb_profile_spread'
    version = 3
    search_on_change_only = True

# Source: v5.py

class BoundedCorrection(LBBProfileSpreadOmniLearnCalculator):
    correction_observation_count = 4
    max_moves = 8
    max_transfer = 1

    def __init__(self):
        super().__init__()
        self.remaining = 0

    def should_search(self, changed):
        return not self.remaining and super().should_search(changed or self.deferred_change)

    def calculate(self, bundle):
        self.deferred_change = getattr(self, "deferred_change", False)
        current, _, limits = configuration(bundle)
        was_correcting = bool(self.remaining)
        proposal = super().calculate(bundle)
        if proposal["kind"] == "NEW_COMPOSITION":
            self.remaining = self.max_moves
            self.deferred_change = False
            self.anchor = None
            return proposal
        if not was_correcting:
            return proposal
        records = [rows[-self.correction_observation_count:]
                   for _, rows in sorted(bundle["observations"].items())]
        if not self.correction_ready(records, current):
            return proposal
        samples = list(zip(*[[r["local_work_seconds"] for r in rows] for rows in records]))
        med = [median(times) for times in zip(*samples)]
        slow = max(range(len(current)), key=med.__getitem__)
        fast = min(range(len(current)), key=med.__getitem__)
        breaches = sum(row[slow] - row[fast] > .06 * fmean(row) for row in samples)
        if not self.continue_correction(breaches):
            return proposal
        if self.should_rollback(current, med):
            previous = self.anchor[1]
            self.anchor = None
            self.remaining = 0
            return decision(current, previous)
        candidate = self.correction_candidate(current, limits, med, slow, fast)
        if candidate == current:
            self.remaining = 0
            return proposal
        self.anchor = (max(med), current[:])
        self.remaining -= 1
        return decision(current, candidate)

    def continue_correction(self, breaches):
        if breaches == 4:
            return True
        self.remaining = 0
        return False

    def correction_ready(self, records, current):
        return all(len(rows)==self.correction_observation_count and all(r["local_batch_size"]==b for r in rows)
                   for rows,b in zip(records,current))

    def should_rollback(self, current, med):
        return self.anchor is not None and max(med) > self.anchor[0] * 1.02

    def correction_candidate(self, current, limits, med, slow, fast):
        per_sample = med[slow] / current[slow] + med[fast] / current[fast]
        move = min(current[slow] - 1, limits[fast] - current[fast], self.max_transfer,
                   max(1, int((med[slow] - med[fast]) / per_sample)))
        candidate = current[:]
        candidate[slow] -= move
        candidate[fast] += move
        return candidate

    def update_reference(self, bundle, windows):
        changed = super().update_reference(bundle, windows)
        if changed and self.remaining:
            self.deferred_change = True
        return changed

def monotone(values):
    out = []
    for value in values:
        out.append(max(value, out[-1]) if out else value)
    return out

def read_times(bundle, count):
    return [[row["local_work_seconds"] for row in rows[-count:]]
            for _, rows in sorted(bundle["observations"].items())]

class ProfiledFirst(BoundedCorrection):
    """Retain startup curves and rescale using measurements on the current batch."""
    profiled_first = True
    use_pchip_profile_curve = False

    def prepare(self, context, observations):
        points = self.profile_points(observations)
        self.profile_minimums = [p[0][0] for p in points]
        self.profile_maximums = [p[-1][0] for p in points]
        self.profile_curves = [
            self.profile_time_curve(p, cap)
            for p, cap in zip(points, context["worker_batch_limits"])
        ]
        return super().prepare(context, observations)

    def profile_time_curve(self, points, limit):
        return monotone(batch_time_curve(points, limit, cubic=self.use_pchip_profile_curve))

    def time_curves(self, current, limits, means):
        if not self.profiled_first or not self.profile_ready:
            return super().time_curves(current, limits, means)
        return self.scaled_curves

    def prepare_live_curves(self, bundle):
        current, _, _ = configuration(bundle)
        records = [rows[-4:] for _, rows in sorted(bundle["observations"].items())]
        self.profile_ready = bool(getattr(self, "profile_curves", None)) and all(
            len(rows) == 4 and all(row["local_batch_size"] == batch for row in rows)
            for rows, batch in zip(records, current)
        )
        if self.profile_ready:
            self.scaled_curves = []
            for curve, batch, values in zip(self.profile_curves, current, read_times(bundle, 4)):
                factor = median(values) / curve[batch-1]
                self.scaled_curves.append([value * factor for value in curve])

    def calculate(self, bundle):
        self.prepare_live_curves(bundle)
        return super().calculate(bundle)

    def choose_allocation(self, bundle, means, curves):
        if not self.profiled_first or not self.profile_ready:
            return super().choose_allocation(bundle, means, curves)
        current, budget, limits = configuration(bundle)
        upper = [min(cap, max(batch, high) + (3 if batch >= high else 0))
                 for batch, high, cap in zip(current, self.profile_maximums, limits)]
        # Limit unsupported moves below the measured interval as well.
        lower = [max(1, min(batch, low) - 3)
                 for batch, low in zip(current, self.profile_minimums)]
        targets = sorted({value for curve,lo,hi in zip(curves,lower,upper)
                          for value in curve[lo-1:hi]})
        left, right = 0, len(targets)-1
        while left < right:
            mid = (left+right)//2
            caps = [min(hi, bisect_right(curve, targets[mid])) for curve,hi in zip(curves,upper)]
            if sum(caps) >= budget and all(cap >= lo for cap,lo in zip(caps,lower)):
                right = mid
            else:
                left = mid+1
        caps = [min(hi, bisect_right(curve, targets[left])) for curve,hi in zip(curves,upper)]
        best = [min(batch, cap) for batch,cap in zip(current,caps)]
        missing = budget-sum(best)
        for rank,cap in enumerate(caps):
            take = min(missing, cap-best[rank])
            best[rank] += take
            missing -= take
        return decision(current, best)

    def estimated_current_time(self, current, means, curves):
        if self.profiled_first and self.profile_ready:
            return max(curve[batch-1] for curve,batch in zip(curves,current))
        return super().estimated_current_time(current, means, curves)

class MeasuredSlope(ProfiledFirst):
    """Estimate local marginal costs from applied allocations in this episode."""
    adaptive = False

    def __init__(self):
        super().__init__()
        self.samples = []
        self.radius = 3
        self.expected = None

    def calculate(self, bundle):
        before = self.remaining
        result = super().calculate(bundle)
        if result["kind"] == "NEW_COMPOSITION" and self.anchor is None:
            self.samples = []
            self.expected = None
            self.radius = 3
        elif before and not self.remaining:
            self.expected = None
        return result

    def correction_candidate(self, current, limits, med, slow, fast):
        if self.adaptive and self.expected is not None:
            previous, predicted = self.expected
            observed = (previous - max(med)) / predicted
            if observed > .75:
                self.radius = min(6, self.radius + 1)
            elif observed < .25:
                self.radius = max(1, self.radius // 2)

        if not self.samples:
            self.samples = [{} for _ in current]
        slopes = []
        for batch, value, samples in zip(current, med, self.samples):
            slopes.append((
                self.slope(batch, value, samples, direction=-1),
                self.slope(batch, value, samples, direction=1),
            ))
            samples[batch] = value
        radius = self.radius if self.adaptive else 3
        best, best_time = self.search_correction(current, limits, med, slopes, radius)
        self.expected = (max(med), max(med)-best_time) if best != current else None
        return best

    @staticmethod
    def slope(batch, value, samples, direction):
        points = [n for n in samples if (n-batch)*direction > 0]
        if not points:
            points = [n for n in samples if n != batch]
        if not points:
            return value / batch
        nearest = min(points, key=lambda n: abs(n-batch))
        return max(.1*value/batch, (samples[nearest]-value)/(nearest-batch))

def bounded_minimax(curves, lower, current, radius):
    """Minimize the maximum under monotone costs and a total move limit."""
    targets = sorted({value for curve in curves for value in curve})
    budget = sum(current)

    def capacities(time):
        return [lo + bisect_right(curve,time)-1 for lo,curve in zip(lower,curves)]

    left, right = 0, len(targets)-1
    while left < right:
        mid = (left+right)//2
        caps = capacities(targets[mid])
        if (sum(caps)>=budget and all(cap>=lo for cap,lo in zip(caps,lower))
                and sum(max(0,b-cap) for b,cap in zip(current,caps))<=radius):
            right = mid
        else:
            left = mid+1
    caps = capacities(targets[left])
    proposal = [min(b,cap) for b,cap in zip(current,caps)]
    missing = budget-sum(proposal)
    for rank, cap in enumerate(caps):
        add = min(cap-proposal[rank],missing)
        proposal[rank] += add
        missing -= add
    return proposal

def lexicographic_minimax(curves,lower,current,radius):
    optimum = bounded_minimax(curves,lower,current,radius)
    target = max(c[n-lo] for c,n,lo in zip(curves,optimum,lower))
    caps = [lo+bisect_right(c,target)-1 for lo,c in zip(lower,curves)]
    # Reconstruct the lexicographically first feasible allocation at this target.
    proposal, budget, moves = [],sum(current),radius
    for i,(lo,cap,b) in enumerate(zip(lower,caps,current)):
        later = slice(i+1,None)
        for n in range(lo,cap+1):
            remaining, available = budget-n,moves-max(0,n-b)
            min_moves = sum(max(0,l-base) for l,base in zip(lower[later],current[later]))
            zero_move_capacity = sum(min(limit,max(l,base)) for l,base,limit in
                                     zip(lower[later],current[later],caps[later]))
            required = min_moves+max(0,remaining-zero_move_capacity)
            if sum(lower[later])<=remaining<=sum(caps[later]) and required<=available:
                proposal.append(n)
                budget,moves = remaining,available
                break
    return proposal

class RelativeLimitV4(MeasuredSlope):
    """Use v4's adaptive radius in units of a 32-sample local batch."""

    def search_correction(self,current,limits,med,slopes,radius):
        local_moves = [max(1,round(b*radius/32)) for b in current]
        total_moves = max(1,round(sum(current)*radius/(32*len(current))))
        lower,curves = [],[]
        for rank,(b,cap,time,(down,up),move) in enumerate(zip(current,limits,med,slopes,local_moves)):
            lo,hi=self.worker_bounds(rank,b,cap,move)
            lower.append(lo)
            curves.append([time+(n-b)*(up if n>=b else down) for n in range(lo,hi+1)])
        best=lexicographic_minimax(curves,lower,current,total_moves)
        target=max(curve[b-lo] for curve,b,lo in zip(curves,best,lower))
        if target>=max(med)-1e-9:
            return current,max(med)
        return best,target


    def worker_bounds(self,rank,batch,cap,move):
        return max(1,batch-move),min(cap,batch+move)

class GuardedRelative(RelativeLimitV4):
    """Expand an extrapolation allowance only after its cost is measured."""

    def __init__(self):
        super().__init__()
        self.past_correction = None
        self.allowance = []

    def calculate(self,bundle):
        outcome=super().calculate(bundle)
        if outcome["kind"]=="NEW_COMPOSITION" and self.anchor is None:
            self.past_correction=None
            self.allowance=[]
        return outcome

    def should_rollback(self,current,med):
        failed=super().should_rollback(current,med)
        if failed:
            self.past_correction=None
            self.allowance=[]
        return failed

    def worker_bounds(self,rank,batch,cap,move):
        known=self.samples[rank]
        # The current point is added before search. Other points describe the same correction episode.
        extra=max(1,min(move,self.allowance[rank] or move//3))
        return max(1,batch-move,min(known)-extra),min(cap,batch+move,max(known)+extra)

    def search_correction(self,current,limits,med,slopes,radius):
        if not self.allowance:
            self.allowance=[0]*len(current)
        if self.past_correction is not None:
            old,_,new,estimated,extrapolated=self.past_correction
            if tuple(current)==new:
                for i,(outside,actual,predicted) in enumerate(zip(extrapolated,med,estimated)):
                    if outside:
                        if abs(actual-predicted)<=.025*predicted:
                            self.allowance[i]=max(self.allowance[i]+1,abs(new[i]-old[i])*2)
                        else:
                            self.allowance[i]=1

        def estimate(candidate):
            return [time+(n-b)*(up if n>=b else down)
                    for n,b,time,(down,up) in zip(candidate,current,med,slopes)]

        candidate,target=super().search_correction(current,limits,med,slopes,radius)
        if candidate!=current:
            outside=[n<min(known) or n>max(known) for n,known in zip(candidate,self.samples)]
            self.past_correction=(tuple(current),None,tuple(candidate),estimate(candidate),outside)
        return candidate,target

class V5(GuardedRelative, AllocationCalculator):
    """Use profiled allocation and scale-aware measured corrections."""

    ngds_id = "ngds-v5"
    ngds_label = "NGDS v5"
    name = "ngds_v5"
    version = 5
    adaptive = True
    calculator_api_version = 1

    _checkpoint_fields = (
        "profile_minimums", "profile_maximums", "profile_curves", "remaining", "deferred_change",
        "anchor", "radius", "expected", "past_correction", "allowance",
    )

    def state_dict(self):
        state = super().state_dict()
        state.update({name: getattr(self, name) for name in self._checkpoint_fields
                      if hasattr(self, name)})
        state["samples"] = [list(points.items()) for points in self.samples]
        return state

    def load_state_dict(self, state):
        super().load_state_dict(state)
        for name in self._checkpoint_fields:
            if name in state:
                setattr(self, name, state[name])
        self.samples = [dict(points) for points in state.get("samples", [])]
        if self.past_correction is not None:
            old, _, new, predicted, outside = self.past_correction
            self.past_correction = (tuple(old), None, tuple(new), predicted, outside)

    def profiling_plan(self, context):
        return {**super().profiling_plan(context), "repetitions": 3}

    def continue_correction(self, breaches):
        if breaches >= min(3, self.correction_observation_count):
            return True
        self.remaining = 0
        return False

# Source: v6.py

class V6PCHIP(V5, AllocationCalculator):
    """Rebalance on same-batch performance change or persistent measured imbalance."""

    ngds_id = "ngds-v6-pchip"
    ngds_label = "NGDS v6 (original PCHIP baseline)"
    name = "ngds_v6_pchip"
    version = 6
    use_pchip_profile_curve = True
    observation_count = STEP_POLICY["count"]
    reference_max_gap = 0
    requirements = (requirement("local_work_seconds", "raw", count=observation_count),)
    imbalance_threshold = .06
    persistent_slowdown_shift = .04
    persistent_slowdown_windows = 2
    short_direction_samples = observation_count
    persistent_direction_samples = observation_count
    rejection_retry_steps = 32
    rejection_time_tolerance = .02

    def __init__(self):
        super().__init__()
        self.work_references = {}
        self.rejected_search = None

    def startup_curves(self, profiles, limits):
        return self.profile_curves

    def calculate(self, bundle):
        self.search_context = None
        self.searched = False
        outcome = super().calculate(bundle)
        if outcome["kind"] == "NEW_COMPOSITION":
            self.rejected_search = None
        elif self.searched and self.search_context is not None:
            self.rejected_search = self.search_context
        return outcome

    def choose_allocation(self, bundle, means, curves):
        self.searched = True
        return super().choose_allocation(bundle, means, curves)

    def recent_rows(self, bundle, current):
        records = [rows[-self.observation_count:] for _, rows in sorted(bundle["observations"].items())]
        if len(records) != len(current) or not self.correction_ready(records, current):
            return None
        steps = [row["step"] for row in records[0]]
        if steps != list(range(steps[-1] - self.observation_count + 1, steps[-1] + 1)):
            return None
        if any([row["step"] for row in rows] != steps for rows in records):
            return None
        return records

    def update_reference(self, bundle, windows):
        current, _, limits = configuration(bundle)
        if not self.reference:
            self.reference = [window[:] for window in windows]
        changed = False
        for rank, ((_, rows), batch, costs) in enumerate(
            zip(sorted(bundle["observations"].items()), current, windows)
        ):
            rows = rows[-self.observation_count:]
            last = rows[-1]["step"]
            key = str(rank)
            saved = self.work_references.get(key)
            steps = [row["step"] for row in rows]
            if (any(row["local_batch_size"] != batch for row in rows)
                    or steps != list(range(last - self.observation_count + 1, last + 1))):
                self.work_references.pop(key, None)
                continue
            times = [row["local_work_seconds"] for row in rows]
            if (not saved or saved["batch"] != batch
                    or steps[0] > saved["last"] + 1 + self.reference_max_gap):
                self.work_references[key] = {"batch": batch, "last": last,
                                             "end": last, "times": times}
                self.reference[rank] = costs[:]
                continue
            previous_end = saved["last"]
            if last <= previous_end:
                continue
            saved["last"] = last
            if steps[0] <= saved["end"]:
                continue
            anchor = saved["times"]
            baseline = median(anchor)
            shift = baseline * self.minimum_shift
            separated = (
                sum(time > baseline + shift for time in times) >= self.short_direction_samples
                or sum(time < baseline - shift for time in times) >= self.short_direction_samples
            )
            short_change = separated and mann_whitney_p(anchor, times) <= .05
            sustained = False
            if steps[0] > previous_end:
                slow = (sum(time > baseline for time in times) >= self.persistent_direction_samples
                        and median(times) > baseline * (1 + self.persistent_slowdown_shift))
                saved["slow_windows"] = saved.get("slow_windows", 0) + 1 if slow else 0
                sustained = saved["slow_windows"] >= self.persistent_slowdown_windows
            if short_change or sustained:
                saved.update(end=last, times=times, slow_windows=0)
                self.reference[rank] = costs[:]
                changed = True
        rejected = self.rejected_search
        new_state = changed or self.deferred_change
        if rejected and (new_state or rejected["allocation"] != list(current)
                         or rejected["limits"] != list(limits)):
            self.rejected_search = None
        if changed and self.remaining:
            self.deferred_change = True

        records = self.recent_rows(bundle, current)
        if self.remaining or records is None:
            return changed
        samples = list(zip(*[[row["local_work_seconds"] for row in rows] for rows in records]))
        times = [median(values) for values in zip(*samples)]
        slow = max(range(len(current)), key=times.__getitem__)
        if not self.has_imbalance(samples, current, limits, slow):
            return changed

        step = records[0][-1]["step"]
        self.search_context = {"allocation": list(current), "limits": list(limits),
                               "step": step, "times": times}
        rejected = self.rejected_search
        if (rejected is not None and 0 <= step - rejected["step"] < self.rejection_retry_steps
                and all(abs(new - old) <= old * self.rejection_time_tolerance
                        for new, old in zip(times, rejected["times"]))):
            return changed
        self.reference = [window[:] for window in windows]
        return True

    def has_imbalance(self, samples, current, limits, slow):
        if current[slow] <= 1:
            return False
        return any(
            all(row[slow] == max(row)
                and row[slow] - row[fast] > self.imbalance_threshold * fmean(row)
                for row in samples)
            for fast in range(len(current))
            if fast != slow and current[fast] < limits[fast]
        )

    def state_dict(self):
        return {**super().state_dict(), "work_references": self.work_references,
                "rejected_search": self.rejected_search}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.work_references = state.get("work_references", {})
        self.rejected_search = state.get("rejected_search")

class V6REXProfile(V6PCHIP, AllocationCalculator):
    """Use the REX probe grid and median while keeping the v6 allocation policy."""

    ngds_id = "ngds-v6-rex-profile"
    ngds_label = "NGDS v6 (REX profile, PCHIP)"
    name = "ngds_v6_rex_profile"
    profile_points = staticmethod(profile_points)

    def profiling_plan(self, context):
        return {**profiling_plan(context), "compute_only": True}

class V6(V6REXProfile, AllocationCalculator):
    """Final v6 policy backed by the REX profiler and the LBB cubic fit."""

    ngds_id = "ngds-v6"
    ngds_label = "NGDS v6"
    name = "ngds_v6"

    profile_time_curve = staticmethod(cubic_curve)

# Source: v6_rex_confirmed.py

ALPHA_SHORT = .10

ALPHA_LONG = .05

def window_change(values):
    """Two-sided MW p-value and the direction of the change in half-window means."""
    half = len(values) // 2
    before, after = values[:half], values[half:]
    difference = sum(after) - sum(before)
    direction = 'straggler' if difference > 0 else 'recovered' if difference < 0 else None
    return mann_whitney_p(before, after), direction

class V6REXConfirmedCalculator(V6, AllocationCalculator):
    """Evaluate detection every step and keep measured correction on four-step windows."""

    ngds_id = "ngds-v6-rex-confirmed"
    ngds_label = "NGDS v6 / REX Confirmed detection"
    name = "ngds_v6_rex_confirmed"
    evaluation_policy = {"kind": "every_completed_step", "version": 1}
    requirements = (replace(requirement("local_work_seconds", "raw", count=LONG), min_samples=1),)
    confirmation_steps = 6

    def __init__(self):
        super().__init__()
        self.detector_stream = None
        self.detector_step = -1
        self.mann_whitney_rows = []
        self.short_candidates = []
        self.short_directions = []
        self.last_confirmations = []
        self.confirmed_ranks = []
        self.last_correction_step = None

    def calculate(self, bundle):
        self.observe_detector(bundle)
        return super().calculate(bundle)

    def observe_detector(self, bundle):
        current, _, _ = configuration(bundle)
        step = bundle["step"]
        records = [rows for _, rows in sorted(bundle["observations"].items())]
        if len(records) != len(current) or any(not rows or rows[-1]["step"] != step for rows in records):
            return
        versions = {rows[-1]["allocation_version"] for rows in records}
        if len(versions) != 1:
            raise ValueError("REX Confirmed requires the same allocation version across ranks")
        stream = [bundle["run_id"], versions.pop(), list(current)]
        if self.detector_stream is not None and self.detector_stream[0] == stream[0] and step <= self.detector_step:
            return

        indexed = [{row["step"]: row for row in rows if row["allocation_version"] == stream[1]}
                   for rows in records]
        shared = set.intersection(*(set(rows) for rows in indexed))
        if not shared:
            return
        # Never concatenate windows across either an allocation change or a missing step.
        start = step
        while start - 1 in shared:
            start -= 1
        new_stream = self.detector_stream != stream
        if new_stream or start > self.detector_step + 1:
            if self.detector_stream is not None and self.detector_stream[0] != stream[0]:
                self.last_correction_step = None
                self.deferred_change = False
            self.detector_stream = stream
            self.detector_step = start - 1
            self.mann_whitney_rows = [[] for _ in current]
            self.short_candidates = [None] * len(current)
            self.short_directions = [None] * len(current)
            self.last_confirmations = []
            self.confirmed_ranks = []

        for seen_step in range(max(start, self.detector_step + 1), step + 1):
            for rank, rows in enumerate(indexed):
                self.mann_whitney_rows[rank] = (self.mann_whitney_rows[rank] + [rows[seen_step]])[-LONG:]
            if self._mann_whitney_trigger(seen_step):
                self.confirmed_ranks = sorted(set(self.confirmed_ranks).union(
                    result["rank"] for result in self.last_confirmations))
        self.detector_step = step

    def update_reference(self, bundle, windows):
        if not self.reference:
            self.reference = [window[:] for window in windows]
        changed = bool(self.confirmed_ranks)
        for rank in self.confirmed_ranks:
            self.reference[rank] = windows[rank][:]
        self.confirmed_ranks = []
        if changed and self.remaining:
            self.deferred_change = True
        return changed

    def correction_ready(self, records, current):
        if len(records) != len(current) or not super().correction_ready(records, current):
            return False
        end = records[0][-1]["step"]
        steps = list(range(end - self.correction_observation_count + 1, end + 1))
        versions = {row["allocation_version"] for rows in records for row in rows}
        if len(versions) != 1 or any([row["step"] for row in rows] != steps for rows in records):
            return False
        if self.last_correction_step is not None and steps[0] <= self.last_correction_step:
            return False
        self.last_correction_step = end
        return True

    def _mann_whitney_trigger(self, step):
        confirmed = []
        for rank, rows in enumerate(self.mann_whitney_rows):
            candidate = self.short_candidates[rank]
            if candidate is not None and step > candidate['expires_step']:
                candidate = None
            if len(rows) < SHORT:
                self.short_candidates[rank] = candidate
                continue
            values = [row['local_work_seconds'] for row in rows]
            p_short, direction = window_change(values[-SHORT:])
            short_direction = direction if p_short <= ALPHA_SHORT else None
            if short_direction is not None:
                if candidate is not None and short_direction != candidate['direction']:
                    candidate = None  # A reversal invalidates the earlier candidate.
                # A continuous significant run cannot renew or reopen an expired candidate.
                if candidate is None and short_direction != self.short_directions[rank]:
                    candidate = {'detected_step': step, 'expires_step': step + self.confirmation_steps,
                                 'direction': short_direction, 'p_short': p_short}
            self.short_directions[rank] = short_direction
            self.short_candidates[rank] = candidate
            if candidate is None or len(values) < LONG:
                continue
            p_long, long_direction = window_change(values[-LONG:])
            if p_long <= ALPHA_LONG and long_direction == candidate['direction']:
                confirmed.append({'rank': rank, **candidate, 'confirmed_step': step, 'p_long': p_long})
                self.short_candidates[rank] = None
                self.short_directions[rank] = None
                self.mann_whitney_rows[rank] = []
        if confirmed:
            self.last_confirmations = confirmed
        return bool(confirmed)

    def state_dict(self):
        state = super().state_dict()
        state["rex_confirmed"] = deepcopy({
            key: getattr(self, key) for key in (
                "detector_stream", "detector_step", "mann_whitney_rows", "short_candidates",
                "short_directions", "last_confirmations", "confirmed_ranks", "last_correction_step",
            )
        })
        return state

    def load_state_dict(self, state):
        super().load_state_dict(state)
        for key, value in state["rex_confirmed"].items():
            setattr(self, key, deepcopy(value))


class V6REXConfirmedOneStepCorrectionCalculator(V6REXConfirmedCalculator, AllocationCalculator):
    """Experiment with one fresh observation per measured correction."""

    ngds_id = "ngds-v6-rex-confirmed-one-step-correction"
    ngds_label = "NGDS v6 / REX Confirmed / one-step correction"
    name = "ngds_v6_rex_confirmed_one_step_correction"
    correction_observation_count = 1


class V6REXConfirmedNoCorrectionCalculator(V6REXConfirmedCalculator, AllocationCalculator):
    """Run Confirmed-triggered v6 allocation without measured follow-up moves."""

    ngds_id = "ngds-v6-rex-confirmed-no-correction"
    ngds_label = "NGDS v6 / REX Confirmed / no correction"
    name = "ngds_v6_rex_confirmed_no_correction"
    max_moves = 0

"""OmniLearn BSP deadband control with NGDS fixed-budget projection."""

from statistics import fmean, median

from calculator.api import AllocationCalculator
from .._benchmark import (
    configuration, decision, metrics, profile_points, profiling_plan, requirement, round_budget,
)
from .lbb import (
    cubic_curve, cubic_fit, lbb_profile_points, lbb_profiling_plan, minimize_spread, rapid_curves,
)
from .rex import mann_whitney_p
from ._profile_interpolation import batch_time_curve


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


class TwoWindowOmniLearnCalculator(StepOmniLearnCalculator):
    """REX-inspired same-rank confirmation before proportional allocation."""

    ngds_id = 'omnilearn-two-window'
    ngds_label = 'OmniLearn (two-window confirmation)'
    name = 'omnilearn_two_window'
    deadband_threshold = 0.0

    def calculate(self, bundle):
        if self.has_shift(bundle):
            return super().calculate(bundle)
        return {'kind': 'NO_CHANGE'}

    def has_shift(self, bundle):
        for rows in bundle['observations'].values():
            if len(rows) < LONG_WINDOW:
                continue
            window = rows[-LONG_WINDOW:]
            times = self.detection_times(window)
            if times is None:
                continue
            short = self.shift_direction(times[-SHORT_WINDOW:], 0.10)
            if short and short == self.shift_direction(times, 0.05):
                return True
        return False

    def detection_times(self, window):
        if len({row['allocation_version'] for row in window}) != 1:
            return None
        return [row['forward_seconds'] + row['backward_seconds'] for row in window]

    @staticmethod
    def shift_direction(times, threshold):
        midpoint = len(times) // 2
        before, after = times[:midpoint], times[midpoint:]
        if mann_whitney_p(before, after) > threshold:
            return 0
        change = fmean(after) - fmean(before)
        return (change > 0) - (change < 0)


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


class ProfiledOmniLearnCalculator(PersistentOmniLearnCalculator):
    """Use a shared batch-time profile to accept proportional proposals."""

    ngds_id = 'omnilearn-persistent-profiled'
    ngds_label = 'OmniLearn (persistent change, profiled)'
    name = 'omnilearn_persistent_profiled'

    def __init__(self):
        super().__init__()
        self.profiles = []
        self.cached_curves = {}

    def profiling_plan(self, context):
        return profiling_plan(context)

    def prepare(self, context, observations):
        self.profiles = profile_points(observations)
        self.cached_curves.clear()
        return None  # Keep the common initial allocation.

    def time_curves(self, current, limits, means):
        if not self.profiles:
            return super().time_curves(current, limits, means)
        key = tuple(limits)
        if key not in self.cached_curves:
            self.cached_curves[key] = [cubic_curve(points, limit)
                                       for points, limit in zip(self.profiles, limits)]
        estimates = self.cached_curves[key]
        return [[time * (work / curve[batch - 1]) for time in curve]
                for curve, batch, work in zip(estimates, current, means)]

    def state_dict(self):
        return {**super().state_dict(), 'profiles': self.profiles}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.profiles = state['profiles']
        self.cached_curves.clear()


class ProfiledSpreadOmniLearnCalculator(ProfiledOmniLearnCalculator, SpreadAllocationOmniLearnCalculator):
    """Search the same profiled curves with the LBB spread objective."""

    ngds_id = 'omnilearn-persistent-profiled-spread'
    ngds_label = 'OmniLearn (persistent change, profiled LBB allocation)'
    name = 'omnilearn_persistent_profiled_spread'


class ProfiledStartupOmniLearnCalculator(ProfiledSpreadOmniLearnCalculator):
    """Use batch profiles for the initial allocation only."""

    ngds_id = 'omnilearn-persistent-profiled-startup'
    ngds_label = 'OmniLearn (persistent change, profiled startup)'
    name = 'omnilearn_persistent_profiled_startup'

    def prepare(self, context, observations):
        super().prepare(context, observations)
        curves = [cubic_curve(points, limit)
                  for points, limit in zip(self.profiles, context['worker_batch_limits'])]
        return minimize_spread(curves, context['global_batch_size'], context['initial_allocation'])

    def time_curves(self, current, limits, means):
        return None  # The online allocator uses the same linear estimate as its control.


class LBBProfileOmniLearnCalculator(PersistentOmniLearnCalculator):
    """Use LBB probes, startup allocation, and an online affine cost model."""

    ngds_id = 'omnilearn-persistent-lbb-profile'
    ngds_label = 'OmniLearn (persistent change, LBB profile)'
    name = 'omnilearn_persistent_lbb_profile'

    def __init__(self):
        super().__init__()
        self.startup_costs = []

    def profiling_plan(self, context):
        return {**lbb_profiling_plan(context), 'compute_only': True}

    def prepare(self, context, observations):
        profiles = lbb_profile_points(observations)
        self.startup_costs = [cubic_fit(points)[1][0] for points in profiles]
        curves = [cubic_curve(points, limit)
                  for points, limit in zip(profiles, context['worker_batch_limits'])]
        return minimize_spread(curves, context['global_batch_size'], context['initial_allocation'])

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


class RecoveryFollowupLBBProfileCalculator(LBBProfileSpreadOmniLearnCalculator):
    """Allow a bounded number of searches after an applied recovery allocation."""

    ngds_id = 'lbb-profile-recovery-followup'
    ngds_label = 'LBB profile with recovery follow-up'
    name = 'lbb_profile_recovery_followup'
    followup_evaluations = 2
    followup_delay_steps = STEP_POLICY['count']

    def __init__(self):
        super().__init__()
        self.remaining_followups = 0
        self.recovery_allocation = None
        self.followup_step = None
        self.recovery_detected = False

    def calculate(self, bundle):
        current, _, _ = configuration(bundle)
        self.evaluation_step = bundle['step']
        if self.recovery_allocation is not None:
            if current == self.recovery_allocation:
                self.remaining_followups = self.followup_evaluations
            self.recovery_allocation = None

        self.recovery_detected = False
        result = super().calculate(bundle)
        if self.recovery_detected and result['kind'] == 'NEW_COMPOSITION':
            self.recovery_allocation = result['local_batch_sizes'][:]
            self.followup_step = self.evaluation_step + self.followup_delay_steps
        return result

    def update_reference(self, bundle, windows):
        previous = self.reference[:]
        changed = super().update_reference(bundle, windows)
        if changed:
            self.remaining_followups = 0
            self.recovery_detected = any(
                len(new) == STEP_POLICY['count'] and new is not old and median(new) < median(old)
                for old, new in zip(previous, self.reference)
            )
        return changed

    def should_search(self, changed):
        if changed:
            return True
        if self.remaining_followups and self.evaluation_step >= self.followup_step:
            self.remaining_followups -= 1
            return True
        return False

    def state_dict(self):
        return {**super().state_dict(), 'remaining_followups': self.remaining_followups,
                'recovery_allocation': self.recovery_allocation, 'followup_step': self.followup_step}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.remaining_followups = state['remaining_followups']
        self.followup_step = state['followup_step']
        allocation = state['recovery_allocation']
        self.recovery_allocation = allocation[:] if allocation is not None else None


class FixedReferenceLBBProfileCalculator(LBBProfileSpreadOmniLearnCalculator):
    """Preserve the last confirmed state as a separate detection reference."""

    ngds_id = 'lbb-profile-fixed-reference'
    ngds_label = 'LBB profile with fixed detection reference'
    name = 'lbb_profile_fixed_reference'

    def __init__(self):
        super().__init__()
        self.detection_reference = []
        self.pending = []

    def detection_windows(self, bundle, windows):
        return windows

    def update_reference(self, bundle, windows):
        signals = self.detection_windows(bundle, windows)
        if not self.reference:
            self.reference = windows[:]
            self.detection_reference = signals[:]
            self.pending = [[] for _ in windows]
            return True
        changed = False
        for rank, (window, signal) in enumerate(zip(windows, signals)):
            recent = window[-STEP_POLICY['count']:]
            detection_recent = signal[-STEP_POLICY['count']:]
            anchor = self.detection_reference[rank]
            baseline = median(anchor)
            if baseline > 0 and self.confirm_change(rank, anchor, baseline, detection_recent):
                self.detection_reference[rank] = detection_recent
                self.reference[rank] = recent
                self.pending[rank] = []
                changed = True
            else:
                estimate = median(self.reference[rank])
                if all(abs(value - estimate) <= estimate * self.minimum_shift for value in recent):
                    self.reference[rank] = (self.reference[rank] + recent)[-LONG_WINDOW:]
        return changed

    def confirm_change(self, rank, anchor, baseline, recent):
        shift = self.minimum_shift * baseline
        separated = min(recent) > baseline + shift or max(recent) < baseline - shift
        return (separated and mann_whitney_p(anchor[-len(recent):], recent) <= .10
                and mann_whitney_p(anchor, recent) <= .05)

    def state_dict(self):
        return {**super().state_dict(), 'detection_reference': self.detection_reference,
                'pending': self.pending}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.detection_reference = [samples[:] for samples in state['detection_reference']]
        self.pending = [samples[:] for samples in state['pending']]


class AdaptiveThresholdLBBProfileCalculator(FixedReferenceLBBProfileCalculator):
    """Lower the shift threshold when deviations persist in one direction."""

    ngds_id = 'lbb-profile-adaptive-threshold'
    ngds_label = 'LBB profile with adaptive detection threshold'
    name = 'lbb_profile_adaptive_threshold'

    def confirm_change(self, rank, anchor, baseline, recent):
        if super().confirm_change(rank, anchor, baseline, recent):
            return True
        noise = median(abs(value - baseline) for value in anchor) / baseline
        floor = max(.03, 3 * noise)
        shift = median(recent) / baseline - 1
        if abs(shift) < floor:
            self.pending[rank] = []
            return False
        previous = self.pending[rank]
        if previous and (median(previous) > baseline) != (shift > 0):
            previous = []
        samples = (previous + recent)[-32:]
        self.pending[rank] = samples
        threshold = max(floor, self.minimum_shift - .05 * len(samples) / 32)
        return (len(samples) >= 8
                and abs(median(samples) / baseline - 1) >= threshold
                and mann_whitney_p(anchor, samples) <= .05)


class ProfileNormalizedLBBProfileCalculator(AdaptiveThresholdLBBProfileCalculator):
    """Detect changes relative to the profiled cost of the observed batch."""

    ngds_id = 'lbb-profile-normalized'
    ngds_label = 'LBB profile with batch-normalized detection'
    name = 'lbb_profile_normalized'
    refinement_budget = 8
    cubic_interpolation = True

    def __init__(self):
        super().__init__()
        self.detection_curves = []

    def profiling_plan(self, context):
        return {**super().profiling_plan(context), 'refinement_budget': self.refinement_budget}

    def prepare(self, context, observations):
        # Use the original probe sizes for allocation to isolate the detector.
        sizes = set(lbb_profiling_plan(context)['batch_candidates'])
        initial = super().prepare(context, {
            rank: [row for row in rows if row['batch_size'] in sizes]
            for rank, rows in observations.items()
        })
        profiles = lbb_profile_points(observations)
        self.detection_curves = [
            batch_time_curve(points, limit, cubic=self.cubic_interpolation)
            for points, limit in zip(profiles, context['worker_batch_limits'])
        ]
        return initial

    def detection_windows(self, bundle, windows):
        if not self.detection_curves:
            return windows
        return [[cost * row['local_batch_size'] / curve[row['local_batch_size'] - 1]
                 for cost, row in zip(window, rows[-LONG_WINDOW:])]
                for window, curve, (_, rows) in zip(
                    windows, self.detection_curves, sorted(bundle['observations'].items()))]

    def state_dict(self):
        return {**super().state_dict(), 'detection_curves': self.detection_curves}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.detection_curves = state['detection_curves']


class RexTriggerOmniLearnCalculator(PersistentOmniLearnCalculator):
    """Algorithm 3 detector ablation with the shared OmniLearn allocator."""

    ngds_id = 'omnilearn-rex-trigger'
    ngds_label = 'OmniLearn (REX trigger)'
    name = 'omnilearn_rex_trigger'
    requirements = (*StepOmniLearnCalculator.requirements,
                    requirement('iteration_seconds', 'raw', count=LONG_WINDOW))

    def __init__(self):
        super().__init__()
        self.reset_steps = {}

    def iteration_cost(self, row):
        return row['iteration_seconds']

    def update_reference(self, bundle, windows):
        if not self.reference:
            self.reference = windows
            return
        for rank, rows in sorted(bundle['observations'].items()):
            since = self.reset_steps.get(rank, -1)
            times = [self.iteration_cost(row) for row in rows if row['step'] > since][-LONG_WINDOW:]
            if len(times) < LONG_WINDOW:
                continue
            short = times[-SHORT_WINDOW:]
            if (mann_whitney_p(short[:SHORT_WINDOW // 2], short[SHORT_WINDOW // 2:]) <= .10
                    and mann_whitney_p(times[:LONG_WINDOW // 2], times[LONG_WINDOW // 2:]) <= .05):
                self.reset_steps[rank] = rows[-1]['step']
                self.reference[rank] = windows[rank][-STEP_POLICY['count']:]

    def state_dict(self):
        return {**super().state_dict(), 'reset_steps': dict(self.reset_steps)}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.reset_steps = {int(rank): step for rank, step in state['reset_steps'].items()}


class NormalizedRexTriggerOmniLearnCalculator(RexTriggerOmniLearnCalculator):
    """Change only the detector input to per-sample iteration time."""

    ngds_id = 'omnilearn-rex-trigger-normalized'
    ngds_label = 'OmniLearn (normalized REX trigger)'
    name = 'omnilearn_rex_normalized'

    def iteration_cost(self, row):
        return row['iteration_seconds'] / row['local_batch_size']

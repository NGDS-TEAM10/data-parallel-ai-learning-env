"""Experimental triggers from batch-adaptation-research.drawio (pages 2–12).

Detector state is separate from the REX performance model. All times are seconds.
"""
from copy import deepcopy
from dataclasses import replace
from statistics import median

from ._benchmark import configuration, requirement
from .rex import REXCalculator, SHORT, LONG, spline_curve


class REXTriggerMixin:
    """Shared REX model, streaming lifecycle, and conservative gain filter.

    Concrete catalog entries also directly inherit AllocationCalculator.
    Class attributes are experiment settings, frozen in an immutable artifact.
    Defaults are starting points for calibration, not tuned recommendations.
    """

    version = 4
    checkpoint_schema = 4
    evaluation_policy = {'kind': 'every_completed_step', 'version': 1}
    requirements = (replace(requirement('local_work_seconds', 'raw', count=LONG), min_samples=1),)
    period_steps = 64  # 0 disables periodic fallback; Mann–Whitney remains active.
    cooldown_steps = 8
    cusum_slack_seconds = .001
    cusum_threshold_seconds = .020
    integral_threshold_seconds = .030
    integral_decay = 1.0  # 1: pure positive-delay sum; <1: leaky integral.
    benefit_horizon_steps = 1000
    change_cost_seconds = .2
    prediction_margin = .05

    def __init__(self):
        if (any(type(value) is not int or value < 0 for value in (self.period_steps, self.cooldown_steps))
                or self.cusum_slack_seconds < 0 or self.cusum_threshold_seconds <= 0
                or self.integral_threshold_seconds <= 0 or not 0 < self.integral_decay <= 1
                or type(self.benefit_horizon_steps) is not int or self.benefit_horizon_steps < 1
                or self.change_cost_seconds < 0 or not 0 <= self.prediction_margin < 1):
            raise ValueError('invalid REX trigger settings')
        self.model = REXCalculator()
        self.stream = None
        self.last_step = None
        self.last_evaluation = None
        self.pending_step = None
        self.pending_reference = None
        self.reference_factors = []
        self.scores = []
        self.recent = []
        self.signal = False
        self.mann_whitney_signal = False
        self.mann_whitney_rows = []
        self.last_reason = []
        self.last_gain = None

    def profiling_plan(self, context):
        return self.model.profiling_plan(context)

    def prepare(self, context, observations):
        self.__init__()
        return self.model.prepare(context, observations)

    def _reset_stream(self, stream, first_step):
        count = len(stream[2])
        same_attempt = self.stream is not None and self.stream[0] == stream[0]
        pending = self.pending_reference if same_attempt else None
        self.reference_factors = (pending['factors'][:]
            if pending and pending['allocation'] == stream[2] else [1.0] * count)
        self.stream = deepcopy(stream)
        self.last_step = first_step - 1
        self.last_evaluation = first_step - 1
        self.pending_step = self.pending_reference = None
        self.scores = [0.0] * count
        self.recent = [[] for _ in range(count)]
        self.signal = False
        self.mann_whitney_signal = False
        self.mann_whitney_rows = [[] for _ in range(count)]
        self.model.reset_detection()
        self.last_reason, self.last_gain = [], None
        # Online observations from the preceding allocation/attempt are stale.
        self.model.online = [[] for _ in range(count)]

    def _observe(self, rank, error):
        if self.trigger == 'cusum':
            self.scores[rank] = max(0.0, self.scores[rank] + error - self.cusum_slack_seconds)
            return self.scores[rank] >= self.cusum_threshold_seconds
        if self.trigger == 'integral':
            self.scores[rank] = self.integral_decay * self.scores[rank] + max(0.0, error)
            return self.scores[rank] >= self.integral_threshold_seconds
        return False

    def _store_mann_whitney_row(self, rank, row):
        self.mann_whitney_rows[rank] = (self.mann_whitney_rows[rank] + [deepcopy(row)])[-LONG:]

    def _mann_whitney_trigger(self, step):
        """Reuse REX's short AND long internal tests on each completed step."""
        if not any(len(rows) >= LONG for rows in self.mann_whitney_rows):
            return False
        groups = [{'rank': rank, 'observations': rows,
                   'value': [row['local_work_seconds'] for row in rows]}
                  for rank, rows in enumerate(self.mann_whitney_rows)]
        return self.model.should_reallocate({'run_id': self.stream[0], 'step': step,
                                            'metrics': {'worker.local_work_seconds': groups}})

    def should_reallocate(self, bundle):
        if not bundle.get('ready'):
            return False
        current, _, _ = configuration(bundle)
        groups = bundle['metrics']['worker.local_work_seconds']
        if len(groups) != len(current) or [group['rank'] for group in groups] != list(range(len(current))):
            raise ValueError('REX triggers require rank-aligned observations')
        attempt = bundle['run_id']  # Coordinator run_id is scoped to the attempt.
        if self.stream is not None and attempt == self.stream[0] and bundle['step'] <= self.last_step:
            return False  # duplicate or stale bundle, including pre-change versions.
        versions = [group['observations'][-1]['allocation_version'] for group in groups]
        if len(set(versions)) != 1:
            raise ValueError('REX triggers require one allocation version across ranks')
        stream = [attempt, versions[0], current[:]]
        rows = [{row['step']: row for row in group['observations']
                 if row['allocation_version'] == versions[0]} for group in groups]
        if any(set(group) != set(rows[0]) for group in rows):
            raise ValueError('REX trigger windows must cover the same steps')
        steps = sorted(rows[0])
        if not steps or steps[-1] != bundle['step']:
            raise ValueError('REX trigger window must end at the current step')
        if self.stream != stream:
            self._reset_stream(stream, steps[0])
        new_steps = [step for step in steps if step > self.last_step]
        if not new_steps:
            return False
        if new_steps != list(range(new_steps[0], new_steps[-1] + 1)):
            raise ValueError('REX trigger window contains missing steps')
        if new_steps != list(range(self.last_step + 1, new_steps[-1] + 1)):
            # Missing samples cannot be silently counted as a sustained interval.
            self._reset_stream(stream, new_steps[0])
        curves = [spline_curve(points, max(current[i], max(row['local_batch_size'] for row in rows[i].values())))
                  for i, points in enumerate(self.model.profiles)]
        for step in new_steps:
            for rank, group in enumerate(rows):
                row = group[step]
                size = row['local_batch_size']
                work = row['local_work_seconds']
                reference = curves[rank][size - 1] * self.reference_factors[rank]
                detected = self._observe(rank, work - reference)
                self.signal = self.signal or detected
                self._store_mann_whitney_row(rank, row)
                # Tail batches inform detection at their actual size, but cannot
                # estimate time at the full allocation for candidate optimization.
                if size == current[rank]:
                    self.recent[rank] = (self.recent[rank] + [work])[-SHORT:]
            self.last_step = step
            # Always evaluate both detectors; OR must not skip either state update.
            mann_whitney = self._mann_whitney_trigger(step)
            self.mann_whitney_signal = self.mann_whitney_signal or mann_whitney
        elapsed = self.last_step - self.last_evaluation
        periodic = self.period_steps > 0 and elapsed >= self.period_steps
        reevaluate = self.mann_whitney_signal or self.signal or periodic
        if elapsed < self.cooldown_steps or not all(self.recent) or not reevaluate:
            return False
        self.pending_step = bundle['step']
        self.last_reason = (['mann_whitney'] if self.mann_whitney_signal else [])
        self.last_reason += ([self.trigger] if self.signal else []) + (['periodic'] if periodic else [])
        return True

    def calculate(self, bundle):
        if self.pending_step != bundle['step'] or self.pending_step is None:
            raise ValueError('call should_reallocate before calculating this bundle')
        current, _, limits = configuration(bundle)
        model_input = deepcopy(bundle)
        for group, recent in zip(model_input['metrics']['worker.local_work_seconds'], self.recent):
            group['value'] = recent[:]
        result = self.model.calculate(model_input)
        proposed = result.get('local_batch_sizes', current)
        curves = [spline_curve(points, limit) for points, limit in zip(self.model.profiles, limits)]
        times = [median(values) for values in self.recent]
        factors = [work / curve[size - 1] for work, curve, size in zip(times, curves, current)]
        predicted = [curve[size - 1] * factor for curve, factor, size in zip(curves, factors, proposed)]
        # Conservative multiplicative margin; a tunable heuristic, not a CI.
        saving = max(times) * (1 - self.prediction_margin) - max(predicted) * (1 + self.prediction_margin)
        benefit = self.benefit_horizon_steps * max(0.0, saving)
        accepted = proposed != current and benefit > self.change_cost_seconds
        self.last_gain = {'saving_seconds_per_step': saving, 'benefit_seconds': benefit,
                          'cost_seconds': self.change_cost_seconds, 'accepted': accepted}
        if accepted:
            self.pending_reference = {'allocation': proposed[:], 'factors': factors}
        else:
            result = {'kind': 'NO_CHANGE'}
        self.last_evaluation = bundle['step']
        self.pending_step = None
        self.signal = False
        self.mann_whitney_signal = False
        self.scores = [0.0] * len(current)
        return result

    def _settings(self):
        return {name: getattr(self, name) for name in (
            'trigger', 'period_steps', 'cooldown_steps', 'cusum_slack_seconds',
            'cusum_threshold_seconds', 'integral_threshold_seconds', 'integral_decay',
            'benefit_horizon_steps', 'change_cost_seconds', 'prediction_margin')}

    def state_dict(self):
        return deepcopy({'schema_version': self.checkpoint_schema, 'settings': self._settings(),
            'model': self.model.state_dict(),
            'state': {name: getattr(self, name) for name in (
                'stream', 'last_step', 'last_evaluation', 'pending_step', 'pending_reference',
                'reference_factors', 'scores', 'recent', 'signal', 'last_reason', 'last_gain',
                'mann_whitney_signal', 'mann_whitney_rows')}})

    def load_state_dict(self, state):
        if state.get('schema_version') != self.checkpoint_schema or state.get('settings') != self._settings():
            raise ValueError('REX trigger checkpoint settings mismatch')
        self.model.load_state_dict(deepcopy(state['model']))
        for name, value in state['state'].items():
            setattr(self, name, deepcopy(value))

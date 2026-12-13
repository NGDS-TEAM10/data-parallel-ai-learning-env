"""Base REX allocation with v6-style detection on rolling four-step windows."""

from copy import deepcopy
from dataclasses import replace
from statistics import fmean, median

from calculator.api import AllocationCalculator

from ._benchmark import configuration
from .rex import _REXCalculator as REXCalculator
from .rex import mann_whitney_p


class REXV6Calculator(REXCalculator, AllocationCalculator):
    ngds_id = 'rex-v6'
    ngds_label = 'REX / v6 rolling detection'
    name = 'rex_v6'
    version = 1
    detection_interval = 1
    requirements = tuple(replace(item, min_samples=4) for item in REXCalculator.requirements)

    def reset_detection(self):
        super().reset_detection()
        self.attempt = None
        self.references = {}

    def should_reallocate(self, bundle):
        if not bundle.get('ready'):
            return False
        step, attempt = bundle['step'], bundle['run_id']
        if (step + 1) % self.detection_interval:
            return False
        if attempt == self.attempt and self.last_step is not None and step <= self.last_step:
            return False
        if attempt != self.attempt or (self.last_step is not None
                                       and step != self.last_step + self.detection_interval):
            self.reset_detection()
        self.attempt, self.last_step = attempt, step
        current, _, limits = configuration(bundle)
        groups = bundle['metrics']['worker.local_work_seconds']
        changed = False
        windows = []
        for rank, (group, batch) in enumerate(zip(groups, current, strict=True)):
            rows = group['observations'][-4:]
            key = str(rank)
            if ([row['step'] for row in rows] != list(range(step - 3, step + 1))
                    or any(row['local_batch_size'] != batch for row in rows)):
                self.references.pop(key, None)
                continue
            times = [row['local_work_seconds'] for row in rows]
            windows.append(times)
            if self._worker_changed(key, batch, step, times):
                changed = True
        return changed or (len(windows) == len(current) and self._imbalanced(windows, current, limits))

    def _worker_changed(self, key, batch, step, times):
        anchor = self.references.get(key)
        if anchor is None or anchor['batch'] != batch:
            self.references[key] = {'batch': batch, 'step': step, 'times': times, 'slow_ends': []}
            return False
        if step - 3 <= anchor['step']:
            return False
        baseline = median(anchor['times'])
        separated = min(times) > 1.08 * baseline or max(times) < .92 * baseline
        short = separated and mann_whitney_p(anchor['times'], times) <= .05
        slow = min(times) > baseline and median(times) > 1.04 * baseline
        # Evaluate every step, but require two adjacent, non-overlapping windows
        # for sustained slowdown so overlapping samples cannot count twice.
        sustained = slow and step - 4 in anchor['slow_ends']
        anchor['slow_ends'] = [end for end in anchor['slow_ends'] if end > step - 4]
        if slow:
            anchor['slow_ends'].append(step)
        if short or sustained:
            anchor.update(step=step, times=times, slow_ends=[])
        return short or sustained

    @staticmethod
    def _imbalanced(windows, current, limits):
        slow = max(range(len(windows)), key=lambda rank: median(windows[rank]))
        return current[slow] > 1 and any(
            all(row[slow] == max(row) and row[slow] - row[fast] > .06 * fmean(row)
                for row in zip(*windows))
            for fast, cap in enumerate(limits) if fast != slow and current[fast] < cap
        )

    def state_dict(self):
        return {**super().state_dict(), 'attempt': self.attempt, 'references': deepcopy(self.references)}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.attempt = state['attempt']
        self.references = deepcopy(state['references'])


class REXV6FourStepCalculator(REXV6Calculator, AllocationCalculator):
    ngds_id = 'rex-v6-four-step'
    ngds_label = 'REX / v6 detection every four steps'
    name = 'rex_v6_four_step'
    detection_interval = 4

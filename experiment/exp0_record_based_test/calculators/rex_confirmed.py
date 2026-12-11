"""Confirm a short-window change with a later, same-direction long-window test."""
from copy import deepcopy

from calculator.api import AllocationCalculator
from ._rex_triggers import REXTriggerMixin
from .rex import ALPHA_LONG, ALPHA_SHORT, LONG, SHORT, mann_whitney_p


def window_change(values):
    """Two-sided MW p-value and the direction of the change in half-window means."""
    half = len(values) // 2
    before, after = values[:half], values[half:]
    difference = sum(after) - sum(before)
    direction = 'straggler' if difference > 0 else 'recovered' if difference < 0 else None
    return mann_whitney_p(before, after), direction


class REXConfirmedCalculator(REXTriggerMixin, AllocationCalculator):
    ngds_id = 'rex-confirmed'
    ngds_label = 'REX / short candidate AND long confirmation'
    calculator_api_version = 1
    name = 'rex_confirmed'
    trigger = 'confirmation'
    version = 2
    checkpoint_schema = 2
    period_steps = 0
    confirmation_steps = 6  # Candidate at t is valid through t+6, inclusively.

    def __init__(self):
        if type(self.confirmation_steps) is not int or not 0 <= self.confirmation_steps <= LONG:
            raise ValueError('confirmation_steps must be an integer within 0..24')
        super().__init__()
        self.short_candidates = []
        self.short_directions = []
        self.last_confirmations = []

    def _reset_stream(self, stream, first_step):
        super()._reset_stream(stream, first_step)
        self.short_candidates = [None] * len(stream[2])
        self.short_directions = [None] * len(stream[2])
        self.last_confirmations = []

    def _observe(self, rank, error):
        return False  # Only the two MW tests can create the default evaluation signal.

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

    def _settings(self):
        settings = {key: value for key, value in super()._settings().items()
                    if not key.startswith(('cusum_', 'integral_'))}
        return {**settings, 'confirmation_steps': self.confirmation_steps}

    def state_dict(self):
        return {**super().state_dict(), 'confirmation': deepcopy({
            'short_candidates': self.short_candidates, 'short_directions': self.short_directions,
            'last_confirmations': self.last_confirmations})}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        for name in ('short_candidates', 'short_directions', 'last_confirmations'):
            setattr(self, name, deepcopy(state['confirmation'][name]))

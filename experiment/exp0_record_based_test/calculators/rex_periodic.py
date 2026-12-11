"""REX with Mann–Whitney OR periodic reevaluation and the shared gain filter."""
from calculator.api import AllocationCalculator
from ._rex_triggers import REXTriggerMixin


class REXPeriodicCalculator(REXTriggerMixin, AllocationCalculator):
    ngds_id = 'rex-periodic'
    ngds_label = 'REX / Mann-Whitney OR periodic'
    calculator_api_version = 1
    name = 'rex_periodic'
    trigger = 'periodic'

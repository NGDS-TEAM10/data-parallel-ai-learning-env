"""REX with Mann–Whitney OR positive-delay integration OR periodic reevaluation."""
from calculator.api import AllocationCalculator
from ._rex_triggers import REXTriggerMixin


class REXIntegralCalculator(REXTriggerMixin, AllocationCalculator):
    ngds_id = 'rex-integral'
    ngds_label = 'REX / Mann-Whitney OR Integral OR periodic'
    calculator_api_version = 1
    name = 'rex_integral'
    trigger = 'integral'

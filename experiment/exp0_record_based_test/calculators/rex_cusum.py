"""REX with Mann–Whitney OR one-sided CUSUM OR periodic reevaluation."""
from calculator.api import AllocationCalculator
from ._rex_triggers import REXTriggerMixin


class REXCUSUMCalculator(REXTriggerMixin, AllocationCalculator):
    ngds_id = 'rex-cusum'
    ngds_label = 'REX / Mann-Whitney OR CUSUM OR periodic'
    calculator_api_version = 1
    name = 'rex_cusum'
    trigger = 'cusum'

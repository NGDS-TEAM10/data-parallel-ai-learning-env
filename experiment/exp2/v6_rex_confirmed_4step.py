from calculator.api import AllocationCalculator
from v6_rex_confirmed_upload import V6REXConfirmedCalculator


class V6REXConfirmedFourStepCalculator(V6REXConfirmedCalculator, AllocationCalculator):
    name = "ngds_v6_rex_confirmed_four_step"
    evaluation_policy = {"kind": "every_n_steps", "count": 4, "version": 1}

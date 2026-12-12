"""OmniLearn proportional control at an epoch boundary with a fixed global batch."""

from statistics import fmean

from calculator.api import AllocationCalculator
from ._benchmark import configuration, decision, requirement, round_budget


class OmniLearnCalculator(AllocationCalculator):
    ngds_id = "omnilearn-proposal"
    ngds_label = "OmniLearn (proposal scope)"
    name = "omnilearn_proposal"
    version = 1
    calculator_api_version = 1
    evaluation_policy = {"kind": "every_completed_epoch", "version": 1}
    requirements = (
        requirement("local_work_seconds", "mean", epoch=True),
        requirement("local_work_seconds", "sum", epoch=True),
        requirement("local_batch_size", "sum", epoch=True),
    )

    def calculate(self, bundle):
        current, budget, limits = configuration(bundle)
        # The SDK keeps repeated metrics in windows, in the declared order.
        means, totals, counts = (
            [rank["value"] for rank in window["samples"]]
            for window in bundle["windows"]
        )
        average = fmean(means)
        targets = [
            size - (samples / elapsed) * (work - average)
            for size, samples, elapsed, work in zip(current, counts, totals, means)
        ]
        return decision(current, round_budget(targets, budget, limits))

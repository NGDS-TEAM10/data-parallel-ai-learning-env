from calculator.api import AllocationCalculator


class FixedBatchCalculator(AllocationCalculator):
    name = "fixed_batch"
    version = 1
    requirements = ()
    evaluation_policy = {"kind": "never", "version": 1}

    def calculate(self, bundle):
        return {"kind": "NO_CHANGE"}

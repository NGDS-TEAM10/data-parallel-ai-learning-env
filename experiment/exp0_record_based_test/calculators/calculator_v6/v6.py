"""V6 same-batch detection and earlier experimental normalization variants."""

from statistics import fmean, median

from calculator.api import AllocationCalculator

from .._benchmark import configuration, requirement
from .omnilearn import (
    AdaptiveThresholdLBBProfileCalculator, FixedReferenceLBBProfileCalculator,
    LONG_WINDOW, STEP_POLICY,
)
from .rex import mann_whitney_p
from .v5 import V5


class ProfileNormalizedV6(V5):
    ngds_id = "ngds-v6-profile-normalized"
    ngds_label = "NGDS v6 (batch-normalized detection)"
    name = "ngds_v6_profile_normalized"
    version = 6

    def __init__(self):
        super().__init__()
        self.detection_reference = []

    def detection_windows(self, bundle, windows):
        curves = getattr(self, "profile_curves", None)
        if not curves:
            return windows
        return [
            [cost * row["local_batch_size"] / curve[row["local_batch_size"] - 1]
             for cost, row in zip(window, rows[-LONG_WINDOW:])]
            for window, curve, (_, rows) in zip(
                windows, curves, sorted(bundle["observations"].items())
            )
        ]

    def update_reference(self, bundle, windows):
        return self.update_reference_windows(
            windows, self.detection_windows(bundle, windows), self.detection_reference
        )

    def state_dict(self):
        return {**super().state_dict(), "detection_reference": self.detection_reference}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.detection_reference = state["detection_reference"]


class FixedReferenceV6(FixedReferenceLBBProfileCalculator, ProfileNormalizedV6):
    ngds_id = "ngds-v6-fixed-reference"
    ngds_label = "NGDS v6 (fixed detection reference)"
    name = "ngds_v6_fixed_reference"
    version = 6

    detection_windows = ProfileNormalizedV6.detection_windows


class AdaptiveThresholdV6(AdaptiveThresholdLBBProfileCalculator, ProfileNormalizedV6):
    ngds_id = "ngds-v6-adaptive-threshold"
    ngds_label = "NGDS v6 (fixed reference, adaptive threshold)"
    name = "ngds_v6_adaptive_threshold"
    version = 6

    detection_windows = ProfileNormalizedV6.detection_windows


class SameBatchAdaptiveThresholdV6(AdaptiveThresholdV6):
    """Use the sensitive path when reference and recent batches agree."""

    ngds_id = "ngds-v6-same-batch-adaptive"
    ngds_label = "NGDS v6 (same-batch adaptive threshold)"
    name = "ngds_v6_same_batch_adaptive"

    def __init__(self):
        super().__init__()
        self.reference_batches = []

    def update_reference(self, bundle, windows):
        previous = self.detection_reference[:]
        self.recent_batches = [
            {row["local_batch_size"] for row in rows[-STEP_POLICY["count"]:]}
            for _, rows in sorted(bundle["observations"].items())
        ]
        changed = super().update_reference(bundle, windows)
        if not previous:
            self.reference_batches = [
                self.unique_batch(rows[-LONG_WINDOW:])
                for _, rows in sorted(bundle["observations"].items())
            ]
        else:
            for rank, (old, new) in enumerate(zip(previous, self.detection_reference)):
                if old is not new:
                    batches = self.recent_batches[rank]
                    self.reference_batches[rank] = next(iter(batches)) if len(batches) == 1 else None
        return changed

    @staticmethod
    def unique_batch(rows):
        batches = {row["local_batch_size"] for row in rows}
        return next(iter(batches)) if len(batches) == 1 else None

    def confirm_change(self, rank, anchor, baseline, recent):
        if self.recent_batches[rank] == {self.reference_batches[rank]}:
            return super().confirm_change(rank, anchor, baseline, recent)
        self.pending[rank] = []
        return FixedReferenceLBBProfileCalculator.confirm_change(
            self, rank, anchor, baseline, recent
        )

    def state_dict(self):
        return {**super().state_dict(), "reference_batches": self.reference_batches}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.reference_batches = state["reference_batches"]


class V6(V5, AllocationCalculator):
    """Rebalance on same-batch performance change or persistent measured imbalance."""

    ngds_id = "ngds-v6"
    ngds_label = "NGDS v6"
    name = "ngds_v6"
    version = 6
    observation_count = STEP_POLICY["count"]
    requirements = (requirement("local_work_seconds", "raw", count=observation_count),)
    imbalance_threshold = .06
    persistent_slowdown_shift = .04
    persistent_slowdown_windows = 2
    rejection_retry_steps = 32
    rejection_time_tolerance = .02

    def __init__(self):
        super().__init__()
        self.work_references = {}
        self.rejected_search = None

    def calculate(self, bundle):
        self.search_context = None
        self.searched = False
        outcome = super().calculate(bundle)
        if outcome["kind"] == "NEW_COMPOSITION":
            self.rejected_search = None
        elif self.searched and self.search_context is not None:
            self.rejected_search = self.search_context
        return outcome

    def choose_allocation(self, bundle, means, curves):
        self.searched = True
        return super().choose_allocation(bundle, means, curves)

    def recent_rows(self, bundle, current):
        records = [rows[-self.observation_count:] for _, rows in sorted(bundle["observations"].items())]
        if len(records) != len(current) or not self.correction_ready(records, current):
            return None
        steps = [row["step"] for row in records[0]]
        if steps != list(range(steps[-1] - self.observation_count + 1, steps[-1] + 1)):
            return None
        if any([row["step"] for row in rows] != steps for rows in records):
            return None
        return records

    def update_reference(self, bundle, windows):
        current, _, limits = configuration(bundle)
        if not self.reference:
            self.reference = [window[:] for window in windows]
        changed = False
        for rank, ((_, rows), batch, costs) in enumerate(
            zip(sorted(bundle["observations"].items()), current, windows)
        ):
            rows = rows[-self.observation_count:]
            last = rows[-1]["step"]
            key = str(rank)
            saved = self.work_references.get(key)
            steps = [row["step"] for row in rows]
            if (any(row["local_batch_size"] != batch for row in rows)
                    or steps != list(range(last - self.observation_count + 1, last + 1))):
                self.work_references.pop(key, None)
                continue
            times = [row["local_work_seconds"] for row in rows]
            if not saved or saved["batch"] != batch or steps[0] > saved["last"] + 1:
                self.work_references[key] = {"batch": batch, "last": last,
                                             "end": last, "times": times}
                self.reference[rank] = costs[:]
                continue
            previous_end = saved["last"]
            if last <= previous_end:
                continue
            saved["last"] = last
            if steps[0] <= saved["end"]:
                continue
            anchor = saved["times"]
            baseline = median(anchor)
            shift = baseline * self.minimum_shift
            separated = min(times) > baseline + shift or max(times) < baseline - shift
            short_change = separated and mann_whitney_p(anchor, times) <= .05
            sustained = False
            if steps[0] > previous_end:
                slow = (min(times) > baseline
                        and median(times) > baseline * (1 + self.persistent_slowdown_shift))
                saved["slow_windows"] = saved.get("slow_windows", 0) + 1 if slow else 0
                sustained = saved["slow_windows"] >= self.persistent_slowdown_windows
            if short_change or sustained:
                saved.update(end=last, times=times, slow_windows=0)
                self.reference[rank] = costs[:]
                changed = True
        rejected = self.rejected_search
        new_state = changed or self.deferred_change
        if rejected and (new_state or rejected["allocation"] != list(current)
                         or rejected["limits"] != list(limits)):
            self.rejected_search = None
        if changed and self.remaining:
            self.deferred_change = True

        records = self.recent_rows(bundle, current)
        if self.remaining or records is None:
            return changed
        samples = list(zip(*[[row["local_work_seconds"] for row in rows] for rows in records]))
        times = [median(values) for values in zip(*samples)]
        slow = max(range(len(current)), key=times.__getitem__)
        if not self.has_imbalance(samples, current, limits, slow):
            return changed

        step = records[0][-1]["step"]
        self.search_context = {"allocation": list(current), "limits": list(limits),
                               "step": step, "times": times}
        rejected = self.rejected_search
        if (rejected is not None and 0 <= step - rejected["step"] < self.rejection_retry_steps
                and all(abs(new - old) <= old * self.rejection_time_tolerance
                        for new, old in zip(times, rejected["times"]))):
            return changed
        self.reference = [window[:] for window in windows]
        return True

    def has_imbalance(self, samples, current, limits, slow):
        if current[slow] <= 1:
            return False
        return any(
            all(row[slow] == max(row)
                and row[slow] - row[fast] > self.imbalance_threshold * fmean(row)
                for row in samples)
            for fast in range(len(current))
            if fast != slow and current[fast] < limits[fast]
        )

    def state_dict(self):
        return {**super().state_dict(), "work_references": self.work_references,
                "rejected_search": self.rejected_search}

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.work_references = state.get("work_references", {})
        self.rejected_search = state.get("rejected_search")

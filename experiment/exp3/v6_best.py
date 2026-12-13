from collections import deque
from statistics import median

from calculator.api import AllocationCalculator
from calculator.diagnostics import record
from implementations import load_implementation

from ._winner import WINNER
from .exp1_live_calculators._benchmark import profile_points
from .exp1_live_calculators.rex import spline_curve
from .v6_rex_profile import V6REXProfileLBBCubic


class V6REXBestDetectorCalculator(V6REXProfileLBBCubic, AllocationCalculator):
    name = "v6_rex_best_detector"
    ngds_id = "ngds-v6-rex-best-detector"
    ngds_label = "NGDS v6 / selected REX detector"

    def __init__(self):
        super().__init__()
        self.selected_detector = load_implementation(WINNER, AllocationCalculator)
        self.detector_window = max(
            dict(requirement.window).get("count", 4)
            for requirement in self.selected_detector.requirements
        )
        self.detector_rows = {}
        self.detector_stream = None
        self.detector_last_input = -1
        self.detector_last_triggers = []

    def prepare(self, context, observations):
        initial = super().prepare(context, observations)
        if hasattr(self.selected_detector, "model"):
            model = self.selected_detector.model
            model.profiles = profile_points(observations)
            model.online = [[] for _ in model.profiles]
        return initial

    def _detector_bundle(self, bundle, step):
        groups = []
        metric = self.selected_detector.requirements[0].metric
        field = metric.removeprefix("worker.")
        for rank, rows in sorted(self.detector_rows.items()):
            groups.append(
                {
                    "rank": rank,
                    "observations": list(rows),
                    "value": [row[field] for row in rows],
                }
            )
        return {**bundle, "step": step, "metrics": {metric: groups}, "ready": True}

    def _acknowledge(self, step):
        detector = self.selected_detector
        if not hasattr(detector, "pending_step"):
            return
        if detector.pending_step != step:
            raise ValueError("Unexpected REX detector acknowledgement")
        detector.last_evaluation = step
        detector.pending_step = None
        detector.signal = False
        detector.mann_whitney_signal = False
        detector.scores = [0.0] * len(detector.scores)

    def _detect(self, bundle):
        step = bundle["step"]
        attempt = bundle["run_id"]
        current = bundle["run_metadata"]["current_allocation"]
        recent = {
            rank: {row["step"]: row for row in rows}
            for rank, rows in bundle["observations"].items()
        }
        if len(recent) != len(current) or any(
            step not in rows for rows in recent.values()
        ):
            return []
        versions = {rows[step]["allocation_version"] for rows in recent.values()}
        if len(versions) != 1:
            return []
        version = versions.pop()
        stream = (attempt, version, tuple(current))
        if stream == self.detector_stream and step <= self.detector_last_input:
            return []
        common = set.intersection(*(set(rows) for rows in recent.values()))
        matching = {
            point
            for point in common
            if all(
                rows[point]["allocation_version"] == version for rows in recent.values()
            )
        }
        start = step
        while start - 1 in matching:
            start -= 1
        if stream != self.detector_stream or start > self.detector_last_input + 1:
            self.detector_rows = {
                rank: deque(maxlen=self.detector_window) for rank in recent
            }
            self.detector_stream = stream
            self.detector_last_input = start - 1
        detector = self.selected_detector
        minimum = max(requirement.min_samples for requirement in detector.requirements)
        signals = []
        for point in range(max(start, self.detector_last_input + 1), step + 1):
            for rank, rows in recent.items():
                self.detector_rows[rank].append(rows[point])
            self.detector_last_input = point
            if any(len(rows) < minimum for rows in self.detector_rows.values()):
                continue
            if detector.should_reallocate(self._detector_bundle(bundle, point)):
                signals.append(point)
                self._acknowledge(point)
        return signals

    def update_reference(self, bundle, windows):
        self.detector_last_triggers = self._detect(bundle)
        changed = bool(self.detector_last_triggers)
        if not self.reference or changed:
            self.reference = [window[:] for window in windows]
        if changed:
            self.rejected_search = None
            if self.remaining:
                self.deferred_change = True
        record(
            "selected_detector",
            detector=WINNER,
            trigger_steps=self.detector_last_triggers,
            changed=changed,
        )
        return changed

    def calculate(self, bundle):
        self.detector_last_triggers = []
        outcome = super().calculate(bundle)
        detector = self.selected_detector
        if (
            outcome["kind"] == "NEW_COMPOSITION"
            and self.detector_last_triggers
            and hasattr(detector, "pending_reference")
            and all(detector.recent)
        ):
            current = bundle["run_metadata"]["current_allocation"]
            factors = [
                median(rows) / spline_curve(points, batch)[batch - 1]
                for batch, rows, points in zip(
                    current, detector.recent, detector.model.profiles
                )
            ]
            detector.pending_reference = {
                "allocation": outcome["local_batch_sizes"][:],
                "factors": factors,
            }
        return outcome

    def state_dict(self):
        return {
            **super().state_dict(),
            "selected_detector": self.selected_detector.state_dict(),
            "detector_rows": {
                str(rank): list(rows) for rank, rows in self.detector_rows.items()
            },
            "detector_stream": self.detector_stream,
            "detector_last_input": self.detector_last_input,
        }

    def load_state_dict(self, state):
        super().load_state_dict(state)
        self.selected_detector.load_state_dict(state["selected_detector"])
        self.detector_rows = {
            int(rank): deque(rows, maxlen=self.detector_window)
            for rank, rows in state["detector_rows"].items()
        }
        stream = state["detector_stream"]
        self.detector_stream = (
            (stream[0], stream[1], tuple(stream[2])) if stream else None
        )
        self.detector_last_input = state["detector_last_input"]

"""V5 local-batch policy for the NGDS Calculator SDK."""
from bisect import bisect_right
from statistics import fmean, median

from calculator.api import AllocationCalculator
from .._benchmark import configuration, decision
from ._profile_interpolation import batch_time_curve
from .lbb import lbb_profile_points
from .omnilearn import LBBProfileSpreadOmniLearnCalculator


class BoundedCorrection(LBBProfileSpreadOmniLearnCalculator):
    max_moves = 8
    max_transfer = 1

    def __init__(self):
        super().__init__()
        self.remaining = 0

    def should_search(self, changed):
        return not self.remaining and super().should_search(changed or self.deferred_change)

    def calculate(self, bundle):
        self.deferred_change = getattr(self, "deferred_change", False)
        current, _, limits = configuration(bundle)
        was_correcting = bool(self.remaining)
        proposal = super().calculate(bundle)
        if proposal["kind"] == "NEW_COMPOSITION":
            self.remaining = self.max_moves
            self.deferred_change = False
            self.anchor = None
            return proposal
        if not was_correcting:
            return proposal
        records = [rows[-4:] for _, rows in sorted(bundle["observations"].items())]
        if not self.correction_ready(records, current):
            return proposal
        samples = list(zip(*[[r["local_work_seconds"] for r in rows] for rows in records]))
        med = [median(times) for times in zip(*samples)]
        slow = max(range(len(current)), key=med.__getitem__)
        fast = min(range(len(current)), key=med.__getitem__)
        breaches = sum(row[slow] - row[fast] > .06 * fmean(row) for row in samples)
        if not self.continue_correction(breaches):
            return proposal
        if self.should_rollback(current, med):
            previous = self.anchor[1]
            self.anchor = None
            self.remaining = 0
            return decision(current, previous)
        candidate = self.correction_candidate(current, limits, med, slow, fast)
        if candidate == current:
            self.remaining = 0
            return proposal
        self.anchor = (max(med), current[:])
        self.remaining -= 1
        return decision(current, candidate)

    def continue_correction(self, breaches):
        if breaches == 4:
            return True
        self.remaining = 0
        return False

    def correction_ready(self, records, current):
        return all(len(rows)==4 and all(r["local_batch_size"]==b for r in rows)
                   for rows,b in zip(records,current))

    def should_rollback(self, current, med):
        return self.anchor is not None and max(med) > self.anchor[0] * 1.02

    def correction_candidate(self, current, limits, med, slow, fast):
        per_sample = med[slow] / current[slow] + med[fast] / current[fast]
        move = min(current[slow] - 1, limits[fast] - current[fast], self.max_transfer,
                   max(1, int((med[slow] - med[fast]) / per_sample)))
        candidate = current[:]
        candidate[slow] -= move
        candidate[fast] += move
        return candidate

    def update_reference(self, bundle, windows):
        changed = super().update_reference(bundle, windows)
        if changed and self.remaining:
            self.deferred_change = True
        return changed


def monotone(values):
    out = []
    for value in values:
        out.append(max(value, out[-1]) if out else value)
    return out


def read_times(bundle, count):
    return [[row["local_work_seconds"] for row in rows[-count:]]
            for _, rows in sorted(bundle["observations"].items())]


class ProfiledFirst(BoundedCorrection):
    """Retain startup curves and rescale using measurements on the current batch."""
    profiled_first = True

    def prepare(self, context, observations):
        points = lbb_profile_points(observations)
        self.profile_minimums = [p[0][0] for p in points]
        self.profile_maximums = [p[-1][0] for p in points]
        self.profile_curves = [
            monotone(batch_time_curve(p, cap, cubic=False))
            for p, cap in zip(points, context["worker_batch_limits"])
        ]
        return super().prepare(context, observations)

    def time_curves(self, current, limits, means):
        if not self.profiled_first or not self.profile_ready:
            return super().time_curves(current, limits, means)
        return self.scaled_curves

    def prepare_live_curves(self, bundle):
        current, _, _ = configuration(bundle)
        records = [rows[-4:] for _, rows in sorted(bundle["observations"].items())]
        self.profile_ready = bool(getattr(self, "profile_curves", None)) and all(
            len(rows) == 4 and all(row["local_batch_size"] == batch for row in rows)
            for rows, batch in zip(records, current)
        )
        if self.profile_ready:
            self.scaled_curves = []
            for curve, batch, values in zip(self.profile_curves, current, read_times(bundle, 4)):
                factor = median(values) / curve[batch-1]
                self.scaled_curves.append([value * factor for value in curve])

    def calculate(self, bundle):
        self.prepare_live_curves(bundle)
        return super().calculate(bundle)

    def choose_allocation(self, bundle, means, curves):
        if not self.profiled_first or not self.profile_ready:
            return super().choose_allocation(bundle, means, curves)
        current, budget, limits = configuration(bundle)
        upper = [min(cap, max(batch, high) + (3 if batch >= high else 0))
                 for batch, high, cap in zip(current, self.profile_maximums, limits)]
        # Limit unsupported moves below the measured interval as well.
        lower = [max(1, min(batch, low) - 3)
                 for batch, low in zip(current, self.profile_minimums)]
        targets = sorted({value for curve,lo,hi in zip(curves,lower,upper)
                          for value in curve[lo-1:hi]})
        left, right = 0, len(targets)-1
        while left < right:
            mid = (left+right)//2
            caps = [min(hi, bisect_right(curve, targets[mid])) for curve,hi in zip(curves,upper)]
            if sum(caps) >= budget and all(cap >= lo for cap,lo in zip(caps,lower)):
                right = mid
            else:
                left = mid+1
        caps = [min(hi, bisect_right(curve, targets[left])) for curve,hi in zip(curves,upper)]
        best = [min(batch, cap) for batch,cap in zip(current,caps)]
        missing = budget-sum(best)
        for rank,cap in enumerate(caps):
            take = min(missing, cap-best[rank])
            best[rank] += take
            missing -= take
        return decision(current, best)

    def estimated_current_time(self, current, means, curves):
        if self.profiled_first and self.profile_ready:
            return max(curve[batch-1] for curve,batch in zip(curves,current))
        return super().estimated_current_time(current, means, curves)


class MeasuredSlope(ProfiledFirst):
    """Estimate local marginal costs from applied allocations in this episode."""
    adaptive = False

    def __init__(self):
        super().__init__()
        self.samples = []
        self.radius = 3
        self.expected = None

    def calculate(self, bundle):
        before = self.remaining
        result = super().calculate(bundle)
        if result["kind"] == "NEW_COMPOSITION" and self.anchor is None:
            self.samples = []
            self.expected = None
            self.radius = 3
        elif before and not self.remaining:
            self.expected = None
        return result

    def correction_candidate(self, current, limits, med, slow, fast):
        if self.adaptive and self.expected is not None:
            previous, predicted = self.expected
            observed = (previous - max(med)) / predicted
            if observed > .75:
                self.radius = min(6, self.radius + 1)
            elif observed < .25:
                self.radius = max(1, self.radius // 2)

        if not self.samples:
            self.samples = [{} for _ in current]
        slopes = []
        for batch, value, samples in zip(current, med, self.samples):
            slopes.append((
                self.slope(batch, value, samples, direction=-1),
                self.slope(batch, value, samples, direction=1),
            ))
            samples[batch] = value
        radius = self.radius if self.adaptive else 3
        best, best_time = self.search_correction(current, limits, med, slopes, radius)
        self.expected = (max(med), max(med)-best_time) if best != current else None
        return best

    @staticmethod
    def slope(batch, value, samples, direction):
        points = [n for n in samples if (n-batch)*direction > 0]
        if not points:
            points = [n for n in samples if n != batch]
        if not points:
            return value / batch
        nearest = min(points, key=lambda n: abs(n-batch))
        return max(.1*value/batch, (samples[nearest]-value)/(nearest-batch))


def bounded_minimax(curves, lower, current, radius):
    """Minimize the maximum under monotone costs and a total move limit."""
    targets = sorted({value for curve in curves for value in curve})
    budget = sum(current)

    def capacities(time):
        return [lo + bisect_right(curve,time)-1 for lo,curve in zip(lower,curves)]

    left, right = 0, len(targets)-1
    while left < right:
        mid = (left+right)//2
        caps = capacities(targets[mid])
        if (sum(caps)>=budget and all(cap>=lo for cap,lo in zip(caps,lower))
                and sum(max(0,b-cap) for b,cap in zip(current,caps))<=radius):
            right = mid
        else:
            left = mid+1
    caps = capacities(targets[left])
    proposal = [min(b,cap) for b,cap in zip(current,caps)]
    missing = budget-sum(proposal)
    for rank, cap in enumerate(caps):
        add = min(cap-proposal[rank],missing)
        proposal[rank] += add
        missing -= add
    return proposal


def lexicographic_minimax(curves,lower,current,radius):
    optimum = bounded_minimax(curves,lower,current,radius)
    target = max(c[n-lo] for c,n,lo in zip(curves,optimum,lower))
    caps = [lo+bisect_right(c,target)-1 for lo,c in zip(lower,curves)]
    # Reconstruct the lexicographically first feasible allocation at this target.
    proposal, budget, moves = [],sum(current),radius
    for i,(lo,cap,b) in enumerate(zip(lower,caps,current)):
        later = slice(i+1,None)
        for n in range(lo,cap+1):
            remaining, available = budget-n,moves-max(0,n-b)
            min_moves = sum(max(0,l-base) for l,base in zip(lower[later],current[later]))
            zero_move_capacity = sum(min(limit,max(l,base)) for l,base,limit in
                                     zip(lower[later],current[later],caps[later]))
            required = min_moves+max(0,remaining-zero_move_capacity)
            if sum(lower[later])<=remaining<=sum(caps[later]) and required<=available:
                proposal.append(n)
                budget,moves = remaining,available
                break
    return proposal


class RelativeLimitV4(MeasuredSlope):
    """Use v4's adaptive radius in units of a 32-sample local batch."""

    def search_correction(self,current,limits,med,slopes,radius):
        local_moves = [max(1,round(b*radius/32)) for b in current]
        total_moves = max(1,round(sum(current)*radius/(32*len(current))))
        lower,curves = [],[]
        for rank,(b,cap,time,(down,up),move) in enumerate(zip(current,limits,med,slopes,local_moves)):
            lo,hi=self.worker_bounds(rank,b,cap,move)
            lower.append(lo)
            curves.append([time+(n-b)*(up if n>=b else down) for n in range(lo,hi+1)])
        best=lexicographic_minimax(curves,lower,current,total_moves)
        target=max(curve[b-lo] for curve,b,lo in zip(curves,best,lower))
        if target>=max(med)-1e-9:
            return current,max(med)
        return best,target


    def worker_bounds(self,rank,batch,cap,move):
        return max(1,batch-move),min(cap,batch+move)


class GuardedRelative(RelativeLimitV4):
    """Expand an extrapolation allowance only after its cost is measured."""

    def __init__(self):
        super().__init__()
        self.past_correction = None
        self.allowance = []

    def calculate(self,bundle):
        outcome=super().calculate(bundle)
        if outcome["kind"]=="NEW_COMPOSITION" and self.anchor is None:
            self.past_correction=None
            self.allowance=[]
        return outcome

    def should_rollback(self,current,med):
        failed=super().should_rollback(current,med)
        if failed:
            self.past_correction=None
            self.allowance=[]
        return failed

    def worker_bounds(self,rank,batch,cap,move):
        known=self.samples[rank]
        # The current point is added before search. Other points describe the same correction episode.
        extra=max(1,min(move,self.allowance[rank] or move//3))
        return max(1,batch-move,min(known)-extra),min(cap,batch+move,max(known)+extra)

    def search_correction(self,current,limits,med,slopes,radius):
        if not self.allowance:
            self.allowance=[0]*len(current)
        if self.past_correction is not None:
            old,_,new,estimated,extrapolated=self.past_correction
            if tuple(current)==new:
                for i,(outside,actual,predicted) in enumerate(zip(extrapolated,med,estimated)):
                    if outside:
                        if abs(actual-predicted)<=.025*predicted:
                            self.allowance[i]=max(self.allowance[i]+1,abs(new[i]-old[i])*2)
                        else:
                            self.allowance[i]=1

        def estimate(candidate):
            return [time+(n-b)*(up if n>=b else down)
                    for n,b,time,(down,up) in zip(candidate,current,med,slopes)]

        candidate,target=super().search_correction(current,limits,med,slopes,radius)
        if candidate!=current:
            outside=[n<min(known) or n>max(known) for n,known in zip(candidate,self.samples)]
            self.past_correction=(tuple(current),None,tuple(candidate),estimate(candidate),outside)
        return candidate,target


class V5(GuardedRelative, AllocationCalculator):
    """Use profiled allocation and scale-aware measured corrections."""

    ngds_id = "ngds-v5"
    ngds_label = "NGDS v5"
    name = "ngds_v5"
    version = 5
    adaptive = True
    calculator_api_version = 1

    _checkpoint_fields = (
        "profile_minimums", "profile_maximums", "profile_curves", "remaining", "deferred_change",
        "anchor", "radius", "expected", "past_correction", "allowance",
    )

    def state_dict(self):
        state = super().state_dict()
        state.update({name: getattr(self, name) for name in self._checkpoint_fields
                      if hasattr(self, name)})
        state["samples"] = [list(points.items()) for points in self.samples]
        return state

    def load_state_dict(self, state):
        super().load_state_dict(state)
        for name in self._checkpoint_fields:
            if name in state:
                setattr(self, name, state[name])
        self.samples = [dict(points) for points in state.get("samples", [])]
        if self.past_correction is not None:
            old, _, new, predicted, outside = self.past_correction
            self.past_correction = (tuple(old), None, tuple(new), predicted, outside)

    def profiling_plan(self, context):
        return {**super().profiling_plan(context), "repetitions": 3}

    def continue_correction(self, breaches):
        if breaches >= 3:
            return True
        self.remaining = 0
        return False

import argparse
import csv
import hashlib
import json
from pathlib import Path
import sys
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

from calculator.batch import resolve_limits, valid_allocation
from calculator.metrics import evaluation_due
from calculator.validation import profile_for, validate_decision
from coordinator.observations import build_bundle, validate_rows
from worker.observations import ObservationBuffer

from calculators.calculator_v6.v6 import V6
from calculators.lbb import LBBCalculator
from calculators.omnilearn import OmniLearnCalculator
from calculators.rex import REXCalculator
from calculators.rex_confirmed import REXConfirmedCalculator
from calculators.rex_cusum import REXCUSUMCalculator
from calculators.rex_integral import REXIntegralCalculator
from calculators.rex_periodic import REXPeriodicCalculator


CALCULATORS = {
    "rex": REXCalculator,
    "rex_cusum": REXCUSUMCalculator,
    "rex_integral": REXIntegralCalculator,
    "rex_confirmed": REXConfirmedCalculator,
    "rex_periodic": REXPeriodicCalculator,
    "omnilearn": OmniLearnCalculator,
    "lbb": LBBCalculator,
    "v6": V6,
}
SCHEDULED_TRIGGERS = {"omnilearn": "epoch_boundary", "lbb": "scheduled_step"}
CONTROL_FIELDS = (
    "step",
    "epoch_index",
    "allocation_version",
    "local_batch_size",
    "planned_local_batch_size",
    "local_work_seconds",
    "iteration_seconds",
    "gradient_sync_seconds",
)
COMPUTE_FIELDS = ("forward_seconds", "backward_seconds")
V6_PROPOSAL_REASONS = ("v6_profile_search", "v6_correction", "v6_rollback")
CSV_FIELDS = (
    "calculator",
    "step",
    "epoch_index",
    "allocation_version",
    "recorded_allocation",
    "recorded_local_work_seconds",
    "trigger_reasons",
    "decision",
    "proposed_allocation",
    "estimated_benefit_seconds",
)


def load_fixture():
    data = HERE / "data"
    metadata = json.loads((data / "metadata.json").read_text(encoding="utf-8"))
    for name, expected in metadata["data_sha256"].items():
        actual = hashlib.sha256((data / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"Archived input checksum mismatch: {name}")

    world_size = metadata["source"]["world_size"]
    budget = metadata["source"]["global_batch_size"]
    journals = [
        [
            json.loads(line)
            for line in (data / f"rank-{rank}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        for rank in range(world_size)
    ]
    with (data / "compute-timings.csv").open(encoding="utf-8", newline="") as stream:
        for row, timing in zip(
            (row for journal in journals for row in journal), csv.DictReader(stream), strict=True
        ):
            if (row["rank"], row["step"]) != (int(timing["rank"]), int(timing["step"])):
                raise ValueError("Archived compute timings disagree with the rank journals")
            row.update({field: float(timing[field]) for field in COMPUTE_FIELDS})
    steps = list(zip(*journals, strict=True))
    if not steps:
        raise ValueError("No recorded steps")
    previous = None
    for step, rows in enumerate(steps):
        version = rows[0]["allocation_version"]
        epoch = rows[0]["epoch_index"]
        allocation = [row["planned_local_batch_size"] for row in rows]
        for rank, row in enumerate(rows):
            if (
                row["rank"] != rank
                or row["step"] != step
                or row["global_step"] != step
                or row["allocation_version"] != version
                or row["epoch_index"] != epoch
                or not 0 <= row["local_batch_size"] <= allocation[rank]
            ):
                raise ValueError(f"Misaligned rank {rank} at step {step}")
            if row["local_batch_size"]:
                validate_rows(
                    [{key: row[key] for key in CONTROL_FIELDS + COMPUTE_FIELDS}], step
                )
        if sum(allocation) != budget or any(size < 1 for size in allocation):
            raise ValueError(f"Invalid recorded allocation at step {step}")
        if previous and (version, allocation) != previous:
            if version != previous[0] + 1 or allocation == previous[1]:
                raise ValueError(f"Invalid allocation transition at step {step}")
        previous = (version, allocation)

    archived = json.loads((data / "profile.json").read_text(encoding="utf-8"))
    profiles = archived["state"]["profiles"]
    initial = archived["archived_initial_allocation"]
    if (
        len(profiles) != world_size
        or not all(profiles)
        or [row["planned_local_batch_size"] for row in steps[0]] != initial
        or initial != metadata["archived_initial_allocation"]
    ):
        raise ValueError("Initial spline profile and rank journals disagree")
    measurements = {
        rank: [
            {"batch_size": size, "local_work_seconds": seconds}
            for size, seconds in points
        ]
        for rank, points in enumerate(profiles)
    }
    return metadata, steps, measurements


def replay(name, steps, context, measurements, disable_periodic_fallback):
    calculator = CALCULATORS[name]()
    if disable_periodic_fallback and name in {"rex_cusum", "rex_integral"}:
        calculator.period_steps = 0
    profile = profile_for(calculator)
    if profile.get("resource_requirements"):
        raise ValueError("Recorded fixture has no live resource observations")
    initialized = calculator.prepare(context, measurements)
    buffers = [ObservationBuffer(profile["requirements"]) for _ in steps[0]]
    budget = context["global_batch_size"]
    limits = context["worker_batch_limits"]
    policy = profile["evaluation_policy"]
    decisions = []

    for index, rows in enumerate(steps):
        first = rows[0]
        step = first["step"]
        epoch = first["epoch_index"]
        partial = sum(row["local_batch_size"] for row in rows) != budget
        if not partial:
            for buffer, row in zip(buffers, rows, strict=True):
                observation = (
                    row if name == "v6" else {field: row[field] for field in CONTROL_FIELDS}
                )
                buffer.append(observation)
        if index == len(steps) - 1:
            continue
        epoch_end = steps[index + 1][0]["epoch_index"] != epoch
        epoch_policy = policy["kind"] in {"every_completed_epoch", "every_n_epochs"}
        if (partial and not epoch_policy) or not evaluation_due(
            policy, step, epoch, epoch_end
        ):
            continue

        allocation = [row["planned_local_batch_size"] for row in rows]
        descriptor = {**context, "current_allocation": allocation}
        submissions = {
            rank: [
                row for row in buffer.rows if not partial or row["epoch_index"] == epoch
            ]
            for rank, buffer in enumerate(buffers)
        }
        summaries = {
            rank: buffer.epoch_summary() for rank, buffer in enumerate(buffers)
        }
        bundle = (
            build_bundle(descriptor, step, submissions, profile, summaries)
            if all(submissions.values())
            else None
        )
        event = {
            "calculator": name,
            "step": step,
            "epoch_index": epoch,
            "allocation_version": first["allocation_version"],
            "recorded_allocation": allocation,
            "recorded_local_work_seconds": [row["local_work_seconds"] for row in rows],
            "trigger_reasons": [],
            "decision": "INPUT_NOT_READY",
            "proposed_allocation": None,
            "estimated_benefit_seconds": None,
        }

        if bundle is not None:
            bundle["run_metadata"].update(
                current_allocation=allocation[:], worker_batch_limits=limits[:]
            )
            event["decision"] = "TRIGGER_FALSE"
            if calculator.should_reallocate(bundle):
                default_reason = SCHEDULED_TRIGGERS.get(name, "mann_whitney")
                reasons = getattr(calculator, "last_reason", [default_reason])
                event["trigger_reasons"] = list(reasons)
                previous_anchor = getattr(calculator, "anchor", None)
                result = calculator.calculate(bundle)
                kind, proposed = validate_decision(result, allocation, budget, limits)
                event["decision"] = "NO_CHANGE" if proposed == allocation else kind
                if name == "v6":
                    if calculator.searched:
                        event["trigger_reasons"] = ["v6_profile_search"]
                    elif event["decision"] == "NEW_COMPOSITION":
                        rolled_back = (
                            previous_anchor is not None
                            and getattr(calculator, "anchor", None) is None
                            and proposed == previous_anchor[1]
                        )
                        event["trigger_reasons"] = [
                            "v6_rollback" if rolled_back else "v6_correction"
                        ]
                    else:
                        event["decision"] = "TRIGGER_FALSE"
                        event["trigger_reasons"] = []
                if event["decision"] == "NEW_COMPOSITION":
                    event["proposed_allocation"] = proposed
                gain = getattr(calculator, "last_gain", None)
                if gain is not None:
                    event["estimated_benefit_seconds"] = gain["benefit_seconds"]
        decisions.append(event)

    return {
        "profile": profile,
        "calculated_initial_allocation": initialized,
        "decisions": decisions,
    }


def count_decisions(decisions):
    triggers = [
        event
        for event in decisions
        if event["decision"] in {"NO_CHANGE", "NEW_COMPOSITION"}
    ]
    proposals = [event for event in triggers if event["decision"] == "NEW_COMPOSITION"]
    return {
        "evaluations": len(decisions),
        "inputs_ready": sum(
            event["decision"] != "INPUT_NOT_READY" for event in decisions
        ),
        "triggers": len(triggers),
        "proposals": len(proposals),
        "first_trigger_step": triggers[0]["step"] if triggers else None,
        "first_proposal_step": proposals[0]["step"] if proposals else None,
        "first_proposed_allocation": proposals[0]["proposed_allocation"]
        if proposals
        else None,
    }


def write_results(output, summary, events):
    output.mkdir(parents=True, exist_ok=True)
    with (output / "decisions.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for event in events:
            writer.writerow(
                {
                    key: json.dumps(value) if isinstance(value, list) else value
                    for key, value in event.items()
                }
            )
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def main():
    parser = argparse.ArgumentParser(description="Replay recorded batch allocation observations.")
    parser.add_argument("--out", type=Path, default=HERE / "results")
    parser.add_argument("--focus", nargs=2, type=int, metavar=("START", "END"))
    parser.add_argument("--limits", nargs="+", type=int, metavar="BATCH_LIMIT")
    parser.add_argument(
        "--no-periodic-fallback",
        action="store_true",
        help="Disable the periodic fallback for CUSUM and integral only.",
    )
    args = parser.parse_args()
    metadata, steps, measurements = load_fixture()
    focus_start, focus_end = args.focus or metadata["focus_steps_inclusive"]
    if not 0 <= focus_start <= focus_end < len(steps):
        parser.error("focus must be within the archived step range")

    world_size = metadata["source"]["world_size"]
    budget = metadata["source"]["global_batch_size"]
    recorded_limits = metadata["configured_worker_batch_limits"]
    try:
        limits = resolve_limits(args.limits or recorded_limits, world_size, budget)
    except ValueError as error:
        parser.error(str(error))
    if any(
        not valid_allocation(
            [row["planned_local_batch_size"] for row in rows], budget, limits
        )
        for rows in steps
    ):
        parser.error("limits must cover all recorded allocations")

    context = {
        "run_id": metadata["attempt_id"],
        "world_size": world_size,
        "global_batch_size": budget,
        "initial_allocation": [metadata["nominal_local_batch_size"]] * world_size,
        "worker_batch_limits": limits,
    }
    focus_steps = [
        rows
        for rows in steps[focus_start : focus_end + 1]
        if sum(row["local_batch_size"] for row in rows) == budget
    ]
    summary = {
        "source_run": metadata["source"]["run_id"],
        "calculator_revision": metadata["calculator_source_commit"],
        "v6_source": metadata["v6_source"],
        "worker_batch_limits": limits,
        "limit_source": (
            "explicit_override"
            if args.limits
            else "archived_configuration"
            if recorded_limits
            else "runtime_default_assumption"
        ),
        "global_batch_size": budget,
        "steps_in_archive": len(steps),
        "full_batch_steps": sum(
            sum(row["local_batch_size"] for row in rows) == budget for rows in steps
        ),
        "focus": {
            "steps_inclusive": [focus_start, focus_end],
            "full_batch_steps": len(focus_steps),
            "recorded_median_local_work_seconds": [
                median(rows[rank]["local_work_seconds"] for rows in focus_steps)
                for rank in range(world_size)
            ]
            if focus_steps
            else [],
        },
        "periodic_fallback_disabled_for_cusum_and_integral": args.no_periodic_fallback,
        "calculators": {},
    }
    events = []
    print(
        f"{'Calculator':<16} {'First trigger':>13} "
        f"{'First proposal':>14} {'Proposals':>10}"
    )
    for name in CALCULATORS:
        result = replay(name, steps, context, measurements, args.no_periodic_fallback)
        decisions = result.pop("decisions")
        events.extend(decisions)
        within_focus = [
            event for event in decisions if focus_start <= event["step"] <= focus_end
        ]
        focus = count_decisions(within_focus)
        summary["calculators"][name] = {
            **result,
            "all_steps": count_decisions(decisions),
            "focus": focus,
        }
        if name == "v6":
            breakdown = {}
            for reason in V6_PROPOSAL_REASONS:
                proposals = [
                    event
                    for event in within_focus
                    if reason in event["trigger_reasons"]
                    and event["decision"] == "NEW_COMPOSITION"
                ]
                first = proposals[0] if proposals else None
                breakdown[reason] = {
                    "proposals": len(proposals),
                    "first_step": first["step"] if first else None,
                    "first_allocation": first["proposed_allocation"] if first else None,
                }
            focus["proposal_breakdown"] = breakdown
        print(
            f"{name:<16} {str(focus['first_trigger_step']):>13} "
            f"{str(focus['first_proposal_step']):>14} {focus['proposals']:>10}"
        )

    write_results(args.out, summary, events)
    print(f"Focus: steps {focus_start}–{focus_end}; reports: {args.out}")


if __name__ == "__main__":
    main()

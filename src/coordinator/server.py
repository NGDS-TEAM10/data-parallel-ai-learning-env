"""Run-scoped batch composition coordination."""

import argparse
import logging
from contextlib import nullcontext
from copy import deepcopy
import json
import math
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from calculator.api import AllocationCalculator
from calculator.validation import profile_for, validate_decision
from calculator.batch import even_allocation, resolve_limits, valid_allocation
from calculator.diagnostics import capture
from calculator.metrics import evaluation_due
from coordinator.decision_trace import DecisionTrace, observation_windows
from coordinator.observations import validate_rows, build_bundle
from observability.prometheus import ResourceMetricCache
from implementations import load_implementation


class Conflict(Exception):
    pass


class ProfilingBatchLimitExceeded(ValueError):
    pass


class CoordinatorServer(ThreadingHTTPServer):

    def __init__(
        self,
        address,
        *,
        run_id,
        world_size,
        global_batch_size,
        calculator=None,
        worker_batch_limits=None,
        initial_allocation=None,
        node_batch_limits=None,
        evaluation_timeout=60,
        max_run_seconds=7200,
        restore_snapshot=None,
        resource_url=None,
        resource_poll_seconds=15,
        resource_query_timeout=3,
        decision_trace_path=None,
    ):
        if not isinstance(run_id, str) or not re.fullmatch(
            "[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id
        ):
            raise ValueError("invalid run_id")
        if (
            type(world_size) is not int
            or world_size < 1
            or type(global_batch_size) is not int
            or (global_batch_size < world_size)
        ):
            raise ValueError("invalid run configuration")
        if (
            any(
                (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or value <= 0
                    for value in (evaluation_timeout, max_run_seconds)
                )
            )
            or world_size > 16
        ):
            raise ValueError("invalid coordinator limits or world_size exceeds 16")
        if node_batch_limits is not None and (
            worker_batch_limits is not None
            or initial_allocation is not None
            or (not isinstance(node_batch_limits, dict))
            or any(
                (
                    not isinstance(node, str)
                    or not node
                    or type(limit) is not int
                    or (limit < 1)
                    for node, limit in node_batch_limits.items()
                )
            )
        ):
            raise ValueError("invalid node batch limits")
        self.node_batch_limits = node_batch_limits
        self.submissions = {}
        self.epoch_summaries = {}
        self.evaluation_running = False
        self.calculator = calculator
        self.decision_trace = (
            DecisionTrace(decision_trace_path) if decision_trace_path else None
        )
        profile = profile_for(self.calculator)
        resources = profile.get("resource_requirements")
        self.resource_cache = (
            ResourceMetricCache(
                resources, resource_url, resource_poll_seconds, resource_query_timeout
            )
            if resources
            else None
        )
        limits = resolve_limits(worker_batch_limits, world_size, global_batch_size)
        initial = (
            even_allocation(global_batch_size, limits)
            if initial_allocation is None
            else initial_allocation
        )
        if not valid_allocation(initial, global_batch_size, limits):
            raise ValueError("invalid initial allocation")
        self.descriptor = {
            "run_id": run_id,
            "world_size": world_size,
            "global_batch_size": global_batch_size,
            "calculator_profile": profile,
            "initial_allocation": initial[:],
            "worker_batch_limits": limits,
            "node_batch_limits_pending": node_batch_limits is not None,
            "status": "running",
            "run_token": secrets.token_urlsafe(24),
            "registered_ranks": [],
            "all_workers_registered": False,
            "current_allocation_version": 0,
            "current_allocation": initial[:],
        }
        self.probes = {}
        self.prepared = False
        self.descriptor["prepared"] = self.prepared
        self.restore_snapshot = restore_snapshot
        self.preparing = False
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.wake_evaluator = threading.Event()
        self.bindings = {}
        self.evaluations = {}
        self.next_step = 0
        self.version = 0
        self.current_sizes = self.descriptor["initial_allocation"][:]
        self.evaluation_timeout = evaluation_timeout
        self.pending_since = None
        self.metrics = {
            "evaluation_requests": 0,
            "decisions": 0,
            "new_compositions": 0,
            "applied_acks": 0,
            "releases": 0,
            "calculate_seconds_count": 0,
            "calculate_seconds_sum": 0.0,
        }
        self.max_run_seconds = max_run_seconds
        self.run_started = self.last_progress = self.completion_since = None
        self.completions = {}
        self.stop_evaluator = threading.Event()
        super().__init__(address, CoordinatorHandler)
        self.evaluator_thread = threading.Thread(target=self._evaluate, daemon=True)
        self.evaluator_thread.start()

    def snapshot(self):
        with self.lock:
            return deepcopy(self.descriptor)

    def _set_status(self, status):
        self.descriptor["status"] = status
        if status != "running":
            if self.resource_cache is not None:
                self.resource_cache.stop.set()
            if self.decision_trace is not None:
                self.decision_trace.close()
        self.changed.notify_all()

    def _active(self):
        if self.descriptor["status"] != "running":
            raise Conflict("run is " + self.descriptor["status"])

    def _member(self, rank, epoch):
        if (
            type(rank) is not int
            or rank not in self.bindings
            or self.bindings[rank]["worker_epoch"] != epoch
        ):
            raise Conflict("unknown rank or worker epoch")

    def register(self, payload):
        if not isinstance(payload, dict) or set(payload) != {
            "rank",
            "worker_epoch",
            "identity",
        }:
            raise ValueError("invalid registration object")
        rank, epoch, identity = (
            payload.get("rank"),
            payload.get("worker_epoch"),
            payload.get("identity"),
        )
        if (
            type(rank) is not int
            or not 0 <= rank < self.descriptor["world_size"]
            or (not isinstance(epoch, str))
            or (not epoch)
            or (len(epoch) > 256)
            or (not isinstance(identity, dict))
            or (set(identity) != {"namespace", "pod_name", "pod_uid", "node_name"})
            or any(
                (
                    v is not None and (not isinstance(v, str) or not v or len(v) > 256)
                    for v in identity.values()
                )
            )
        ):
            raise ValueError("invalid worker identity")
        binding = {"worker_epoch": epoch, "identity": deepcopy(identity)}
        with self.lock:
            self._active()
            if rank in self.bindings and self.bindings[rank] != binding:
                self._set_status("failed")
                raise Conflict("worker binding changed")
            if any(
                (
                    other != rank and value["worker_epoch"] == epoch
                    for other, value in self.bindings.items()
                )
            ):
                self._set_status("failed")
                raise Conflict("worker epoch is already bound")
            self.bindings[rank] = binding
            self.descriptor["registered_ranks"] = sorted(self.bindings)
            self.descriptor["registered_workers"] = [
                {"rank": r, **self.bindings[r]["identity"]}
                for r in sorted(self.bindings)
            ]
            self.descriptor["all_workers_registered"] = (
                len(self.bindings) == self.descriptor["world_size"]
            )
            if self.descriptor["all_workers_registered"] and self.run_started is None:
                self.run_started = self.last_progress = time.monotonic()
                if self.node_batch_limits is not None:
                    nodes = [
                        worker["node_name"]
                        for worker in self.descriptor["registered_workers"]
                    ]
                    try:
                        if None in nodes or len(set(nodes)) != len(nodes):
                            raise ValueError("each rank must register a distinct Node")
                        budget = self.descriptor["global_batch_size"]
                        limits = resolve_limits(
                            [
                                self.node_batch_limits.get(node, budget)
                                for node in nodes
                            ],
                            len(nodes),
                            budget,
                        )
                        self.current_sizes = even_allocation(budget, limits)
                    except ValueError as exc:
                        self.descriptor["failure_reason"] = str(exc)
                        self._set_status("failed")
                        raise Conflict(str(exc)) from exc
                    self.descriptor.update(
                        node_batch_limits_pending=False,
                        worker_batch_limits=limits,
                        initial_allocation=self.current_sizes[:],
                        current_allocation=self.current_sizes[:],
                    )
                saved = self.restore_snapshot
                if (
                    saved
                    and saved.get("nodes")
                    == [
                        self.bindings[r]["identity"]["node_name"]
                        for r in sorted(self.bindings)
                    ]
                    and (saved.get("profile") == self.descriptor["calculator_profile"])
                    and valid_allocation(
                        saved.get("sizes"),
                        self.descriptor["global_batch_size"],
                        self.descriptor["worker_batch_limits"],
                    )
                ):
                    self.calculator.load_state_dict(saved["state"])
                    self.current_sizes = saved["sizes"][:]
                    self.descriptor.update(
                        initial_allocation=self.current_sizes[:],
                        current_allocation=self.current_sizes[:],
                        profiling_plan=None,
                        prepared=True,
                    )
                    self.prepared = True
                else:
                    try:
                        self.descriptor["profiling_plan"] = self._profiling_plan()
                    except Exception as exc:
                        if not isinstance(exc, ValueError):
                            logging.exception("Calculator profiling plan failed")
                        self.descriptor["failure_reason"] = (
                            str(exc) or type(exc).__name__
                        )
                        if isinstance(exc, ProfilingBatchLimitExceeded):
                            self.descriptor["failure_code"] = (
                                "profiling_batch_limit_exceeded"
                            )
                        self._set_status("failed")
                        raise Conflict(str(exc)) from exc
                if self.resource_cache is not None:
                    self.resource_cache.start(self.bindings)
            return deepcopy(self.descriptor)

    def _profiling_plan(self):
        plan = self.calculator.profiling_plan(deepcopy(self.descriptor))
        if plan is None:
            return None
        candidates = plan.get("batch_candidates") if isinstance(plan, dict) else None
        if (
            not isinstance(candidates, list)
            or not candidates
            or any((type(size) is not int or size < 1 for size in candidates))
        ):
            raise ValueError("invalid profiling batch candidates")
        rank, limit = min(
            enumerate(self.descriptor["worker_batch_limits"]), key=lambda pair: pair[1]
        )
        candidate = max(candidates)
        if candidate > limit:
            node = self.bindings[rank]["identity"]["node_name"]
            identity = f"rank {rank} ({node})" if node else f"rank {rank}"
            raise ProfilingBatchLimitExceeded(
                f"profiling batch {candidate} exceeds batch limit {limit} for {identity}"
            )
        return plan

    def submit(self, step, payload):
        with self.lock:
            self._active()
            rank = payload["rank"]
            self._member(rank, payload["worker_epoch"])
            if not self.prepared:
                raise Conflict("direct observations not ready")
            rows = payload["observations"]
            partial_epoch = payload.get("partial_epoch")
            if partial_epoch is not None:
                policy = self.descriptor["calculator_profile"]["evaluation_policy"]
                if (
                    type(partial_epoch) is not int
                    or partial_epoch < 0
                    or payload["epoch_end"] is not True
                    or (
                        policy["kind"]
                        not in ("every_completed_epoch", "every_n_epochs")
                    )
                    or (not isinstance(rows, list))
                ):
                    raise ValueError("invalid partial epoch boundary")
                if rows:
                    validate_rows(rows, step - 1)
                    if rows[-1]["epoch_index"] != partial_epoch:
                        raise ValueError(
                            "partial boundary observations belong to another epoch"
                        )
            else:
                validate_rows(rows, step)
            epoch = rows[-1]["epoch_index"] if partial_epoch is None else partial_epoch
            if step in self.evaluations:
                if (
                    self.evaluations[step]["bundle"].get("observations", {}).get(rank)
                    != rows
                ):
                    raise Conflict("observation retry conflict")
                return
            if step < self.next_step or (
                self.submissions and step not in self.submissions
            ):
                raise Conflict("unexpected evaluation boundary")
            if not evaluation_due(
                self.descriptor["calculator_profile"]["evaluation_policy"],
                step,
                epoch,
                payload["epoch_end"],
            ):
                raise Conflict("evaluation policy mismatch")
            if rows and (
                rows[-1].get("local_batch_size") != self.current_sizes[rank]
                or rows[-1].get("allocation_version") != self.version
            ):
                raise Conflict("allocation version mismatch")
            group = self.submissions.setdefault(step, {})
            if rank in group and group[rank] != rows:
                raise Conflict("observation retry conflict")
            group[rank] = deepcopy(rows)
            summary = payload.get("epoch_summary")
            if summary is not None:
                summaries = self.epoch_summaries.setdefault(step, {})
                if rank in summaries and summaries[rank] != summary:
                    raise Conflict("epoch summary retry conflict")
                summaries[rank] = deepcopy(summary)
            if self.pending_since is None:
                self.pending_since = time.monotonic()
            if len(group) == self.descriptor["world_size"] and (
                not self.evaluation_running
            ):
                if any(
                    (
                        window and window[-1]["epoch_index"] != epoch
                        for window in group.values()
                    )
                ):
                    self._set_status("failed")
                    raise Conflict("epoch boundary mismatch")
                self.next_step = step
                self.evaluation_running = True
                threading.Thread(
                    target=self._evaluate_direct, args=(step,), daemon=True
                ).start()

    def _evaluate_direct(self, step):
        try:
            with self.lock:
                profile = deepcopy(self.descriptor["calculator_profile"])
                descriptor = deepcopy(self.descriptor)
                group = deepcopy(self.submissions[step])
                summaries = deepcopy(self.epoch_summaries.get(step, {}))
            bundle = (
                build_bundle(descriptor, step, group, profile, summaries)
                if all(group.values())
                else None
            )
            if bundle is None:
                bundle = {
                    "schema_version": 1,
                    "ready": False,
                    "run_id": descriptor["run_id"],
                    "step": step,
                    "bundle_id": f"{descriptor['run_id']}:{step}",
                    "calculator_profile": f"{profile['name']}:v{profile['version']}",
                    "run_metadata": {
                        k: descriptor[k] for k in ("world_size", "global_batch_size")
                    },
                    "observations": group,
                }
            event = {
                "event_id": bundle["bundle_id"],
                "run_id": bundle["run_id"],
                "step": step,
                "bundle_id": bundle["bundle_id"],
                "calculator_profile": bundle["calculator_profile"],
            }
            calculator_input = deepcopy(bundle)
            if self.resource_cache is not None:
                calculator_input["resource_metrics"] = self.resource_cache.snapshot(
                    descriptor["world_size"]
                )
            calculator_input["run_metadata"]["worker_batch_limits"] = descriptor[
                "worker_batch_limits"
            ][:]
            calculator_input["run_metadata"]["current_allocation"] = descriptor[
                "current_allocation"
            ][:]
            computed = self._calculate(calculator_input)
            with self.lock:
                self.handle_evaluation_requested(
                    event, bundle, computed=computed
                )
                self.submissions.pop(step, None)
                self.epoch_summaries.pop(step, None)
                self.evaluation_running = False
                while len(self.evaluations) > 8:
                    self.evaluations.pop(min(self.evaluations))
        except Exception as exc:
            logging.exception("Calculator evaluation failed")
            with self.lock:
                if self.descriptor["status"] == "running":
                    self.descriptor["failure_reason"] = (
                        f"Calculator evaluation failed: {exc}"[:1000]
                    )
                    self._set_status("failed")
        finally:
            with self.lock:
                self.submissions.pop(step, None)
                self.epoch_summaries.pop(step, None)
                if not self.submissions:
                    self.evaluation_running = False

    def profile_worker(self, payload):
        with self.lock:
            self._active()
            rank = payload["rank"]
            self._member(rank, payload["worker_epoch"])
            if self.prepared:
                return deepcopy(self.descriptor)
            if rank in self.probes and self.probes[rank] != payload["observations"]:
                raise Conflict("profiling retry conflict")
            self.probes[rank] = payload["observations"]
            if not self.preparing and len(self.probes) == self.descriptor["world_size"]:
                self.preparing = True
                threading.Thread(target=self._prepare_direct, daemon=True).start()
            return None

    def _prepare_direct(self):
        diagnostics = None
        try:
            context = self.snapshot()
            scope = capture() if self.decision_trace is not None else nullcontext()
            with scope as diagnostics:
                sizes = self.calculator.prepare(context, deepcopy(self.probes))
            with self.lock:
                self._active()
                if sizes is not None:
                    if not valid_allocation(
                        sizes,
                        self.descriptor["global_batch_size"],
                        self.descriptor["worker_batch_limits"],
                    ):
                        raise ValueError("invalid initial allocation")
                    self.current_sizes = sizes[:]
                    self.descriptor["initial_allocation"] = sizes[:]
                    self.descriptor["current_allocation"] = sizes[:]
                self.prepared = self.descriptor["prepared"] = True
                if self.decision_trace is not None:
                    self.decision_trace.record(
                        {
                            "event": "prepared",
                            "run_id": context["run_id"],
                            "initial_allocation": self.current_sizes,
                            "allocation_before_profiling": context["initial_allocation"],
                            "profiling_plan": context.get("profiling_plan"),
                            "calculator_profile": context["calculator_profile"],
                            "calculator_diagnostics": diagnostics,
                            "worker_batch_limits": self.descriptor["worker_batch_limits"],
                            "probes": self.probes,
                        }
                    )
        except Exception as exc:
            logging.exception("Calculator preparation failed")
            with self.lock:
                self._record_calculator_error("prepare", diagnostics, exc)
                self.descriptor["failure_reason"] = (
                    f"Calculator preparation failed: {exc}"[:1000]
                )
                self._set_status("failed")

    def checkpoint_state(self):
        with self.lock:
            self._active()
            if (
                not self.prepared
                or self.evaluation_running
                or self.pending_since is not None
            ):
                raise Conflict("not a committed checkpoint boundary")
            result = {
                "nodes": [
                    self.bindings[r]["identity"]["node_name"]
                    for r in sorted(self.bindings)
                ],
                "profile": self.descriptor["calculator_profile"],
                "sizes": self.current_sizes[:],
                "state": self.calculator.state_dict(),
            }
            json.dumps(result, allow_nan=False)
            return result

    def decision(self, step, rank, epoch):
        with self.lock:
            self._active()
            self._member(rank, epoch)
            if (
                step >= self.next_step
                and step in self.submissions
                and (step not in self.evaluations)
            ):
                return None
            if step != self.next_step and step not in self.evaluations:
                raise Conflict("unexpected evaluation step")
            if step == self.next_step and self.pending_since is None:
                self.pending_since = time.monotonic()
                self.wake_evaluator.set()
            state = self.evaluations.get(step)
            return deepcopy(state["decision"]) if state else None

    def _record_calculator_error(self, phase, diagnostics, error, step=None):
        if self.decision_trace is not None:
            self.decision_trace.record(
                {
                    "event": "calculator_error",
                    "run_id": self.descriptor["run_id"],
                    "phase": phase,
                    "source_step": step,
                    "error_type": type(error).__name__,
                    "message": str(error)[:1000],
                    "calculator_diagnostics": diagnostics,
                }
            )

    def _calculate(self, bundle):
        tracing = self.decision_trace is not None
        windows = observation_windows(bundle) if tracing else None
        detect = bool(bundle.get("ready"))
        if not tracing:
            started = time.monotonic()
            result = (
                self.calculator.calculate(bundle)
                if detect and self.calculator.should_reallocate(bundle)
                else {"kind": "NO_CHANGE"}
            )
            return result, time.monotonic() - started, None
        gate = allocation = None
        phase = "should_reallocate"
        try:
            with capture() as gate:
                started = time.monotonic()
                requested = detect and bool(self.calculator.should_reallocate(bundle))
                gate_finished = time.monotonic()
            phase = "calculate"
            with (capture() if requested else nullcontext()) as allocation:
                allocation_started = time.monotonic() if requested else 0
                result = (
                    self.calculator.calculate(bundle) if requested else {"kind": "NO_CHANGE"}
                )
                finished = time.monotonic()
        except Exception as exc:
            with self.lock:
                self._record_calculator_error(
                    phase, {"gate": gate, "allocation": allocation}, exc, bundle["step"]
                )
            raise
        trace = None
        if windows is not None:
            trace = {
                "inputs_ready": detect,
                "calculation_requested": requested,
                "should_reallocate_seconds": gate_finished - started if detect else 0,
                "calculate_seconds": finished - allocation_started if requested else 0,
                "calculator_diagnostics": {"gate": gate, "allocation": allocation},
                "proposed_decision": result,
                **windows,
            }
            if requested:
                for field in (
                    "last_reason",
                    "last_gain",
                    "last_confirmations",
                    "searched",
                    "detector_step",
                    "last_correction_step",
                ):
                    value = getattr(self.calculator, field, None)
                    if value is not None:
                        trace[field] = value
        return result, finished - started, trace

    def handle_evaluation_requested(self, event, bundle, computed=None):
        with self.lock:
            self._active()
            step = event.get("step")
            expected_profile = f"{self.calculator.name}:v{self.calculator.version}"
            if (
                not isinstance(event.get("event_id"), str)
                or not event["event_id"]
                or event.get("run_id") != self.descriptor["run_id"]
                or (event.get("calculator_profile") != expected_profile)
                or (event.get("bundle_id") != bundle.get("bundle_id"))
                or (bundle.get("run_id") != event["run_id"])
                or (bundle.get("step") != step)
                or (bundle.get("calculator_profile") != expected_profile)
            ):
                raise Conflict("evaluation identity mismatch")
            if step in self.evaluations:
                state = self.evaluations[step]
                if state["event"] != event or state["bundle"] != bundle:
                    raise Conflict("evaluation input conflict")
                return deepcopy(state["decision"])
            if (
                type(step) is not int
                or step != self.next_step
                or len(self.bindings) != self.descriptor["world_size"]
            ):
                raise Conflict("unexpected evaluation boundary")
            if bundle.get("run_metadata") != {
                "world_size": self.descriptor["world_size"],
                "global_batch_size": self.descriptor["global_batch_size"],
            }:
                raise Conflict("bundle run settings mismatch")
            if computed is None:
                calculator_input = deepcopy(bundle)
                calculator_input["run_metadata"]["worker_batch_limits"] = self.descriptor[
                    "worker_batch_limits"
                ][:]
                calculator_input["run_metadata"]["current_allocation"] = self.current_sizes[
                    :
                ]
                computed = self._calculate(calculator_input)
            result, elapsed, trace = computed
            self.metrics["calculate_seconds_sum"] += elapsed
            self.metrics["calculate_seconds_count"] += 1
            try:
                kind, sizes = validate_decision(
                    result,
                    self.current_sizes,
                    self.descriptor["global_batch_size"],
                    self.descriptor["worker_batch_limits"],
                )
            except (TypeError, ValueError) as exc:
                diagnostics = trace["calculator_diagnostics"] if trace else None
                self._record_calculator_error("validate_decision", diagnostics, exc, step)
                raise
            if sizes == self.current_sizes:
                kind = "NO_CHANGE"
            version = self.version + (kind == "NEW_COMPOSITION")
            decision = {
                "evaluation_id": event["event_id"],
                "decision_id": event["event_id"] + ":decision",
                "run_id": event["run_id"],
                "source_step": step,
                "apply_at_step": step + 1,
                "kind": kind,
                "base_version": self.version,
                "allocation_version": version,
                "local_batch_sizes": sizes[:],
            }
            self.evaluations[step] = {
                "event": deepcopy(event),
                "bundle": deepcopy(bundle),
                "decision": decision,
                "acks": {},
                "release": None,
            }
            if trace is not None:
                self.decision_trace.record(
                    {
                        "event": "evaluation",
                        **decision,
                        "calculator_profile": expected_profile,
                        "evaluated_at_unix_ms": time.time_ns() // 1_000_000,
                        "current_local_batch_sizes": self.current_sizes,
                        "worker_batch_limits": self.descriptor["worker_batch_limits"],
                        **trace,
                    }
                )
            self.last_progress = time.monotonic()
            self.metrics["evaluation_requests"] += 1
            self.metrics["decisions"] += 1
            self.metrics["new_compositions"] += kind == "NEW_COMPOSITION"
            if kind == "NO_CHANGE":
                self.next_step = step + 1
                self.pending_since = None
                self.evaluations[step]["release"] = {
                    key: decision[key]
                    for key in (
                        "evaluation_id",
                        "decision_id",
                        "allocation_version",
                        "apply_at_step",
                    )
                }
            self.changed.notify_all()
            return deepcopy(decision)

    def ack(self, step, payload):
        if (
            not isinstance(payload, dict)
            or set(payload)
            != {
                "rank",
                "worker_epoch",
                "decision_id",
                "allocation_version",
                "apply_at_step",
            }
            or type(payload.get("rank")) is not int
            or (not isinstance(payload.get("worker_epoch"), str))
            or (not isinstance(payload.get("decision_id"), str))
            or (not payload["decision_id"])
            or (type(payload.get("allocation_version")) is not int)
            or (payload["allocation_version"] < 0)
            or (type(payload.get("apply_at_step")) is not int)
            or (payload["apply_at_step"] < 1)
        ):
            raise ValueError("invalid acknowledgment")
        rank = payload["rank"]
        with self.lock:
            self._active()
            self._member(rank, payload.get("worker_epoch"))
            state = self.evaluations.get(step)
            if state is None:
                raise Conflict("decision is not available")
            decision = state["decision"]
            if any(
                (
                    payload.get(key) != decision[key]
                    for key in ("decision_id", "allocation_version", "apply_at_step")
                )
            ):
                raise Conflict("acknowledgment does not match decision")
            if rank in state["acks"]:
                if state["acks"][rank] != payload:
                    raise Conflict("conflicting acknowledgment")
                return
            if step != self.next_step:
                raise Conflict("late acknowledgment")
            state["acks"][rank] = deepcopy(payload)
            self.last_progress = time.monotonic()
            self.metrics["applied_acks"] += 1
            if len(state["acks"]) == self.descriptor["world_size"]:
                state["release"] = {
                    key: decision[key]
                    for key in (
                        "evaluation_id",
                        "decision_id",
                        "allocation_version",
                        "apply_at_step",
                    )
                }
                self.version = decision["allocation_version"]
                self.current_sizes = decision["local_batch_sizes"][:]
                self.descriptor["current_allocation_version"] = self.version
                self.descriptor["current_allocation"] = self.current_sizes[:]
                self.next_step = step + 1
                self.pending_since = None
                self.metrics["releases"] += 1
                if self.decision_trace is not None:
                    self.decision_trace.record(
                        {
                            "event": "released",
                            "source_step": step,
                            "released_at_unix_ms": time.time_ns() // 1_000_000,
                            **state["release"],
                        }
                    )
                self.changed.notify_all()
                self.wake_evaluator.set()
                while len(self.evaluations) > 256:
                    oldest = min(self.evaluations)
                    if self.evaluations[oldest]["release"] is None:
                        break
                    del self.evaluations[oldest]

    def release(self, step, rank, epoch):
        with self.lock:
            self._active()
            self._member(rank, epoch)
            state = self.evaluations.get(step)
            if state is None:
                if step != self.next_step:
                    raise Conflict("unexpected evaluation step")
                return None
            return deepcopy(state["release"])

    def wait_for_result(self, step, rank, epoch, wait_seconds, *, release=False):
        deadline = time.monotonic() + wait_seconds
        with self.changed:
            while True:
                result = (
                    self.release(step, rank, epoch)
                    if release
                    else self.decision(step, rank, epoch)
                )
                remaining = deadline - time.monotonic()
                if result is not None or remaining <= 0:
                    return result
                self.changed.wait(remaining)

    def fail(self, rank, payload):
        if (
            set(payload) != {"worker_epoch", "reason"}
            or not isinstance(payload.get("worker_epoch"), str)
            or (not isinstance(payload.get("reason"), str))
            or (not payload["reason"])
            or (len(payload["reason"]) > 1000)
        ):
            raise ValueError("invalid failure report")
        with self.lock:
            self._member(rank, payload.get("worker_epoch"))
            if self.descriptor["status"] == "complete":
                raise Conflict("run already complete")
            self.descriptor.setdefault(
                "failure_reason", f"Worker {rank}: {payload['reason']}"
            )
            self._set_status("failed")

    def complete(self, rank, payload):
        if set(payload) != {
            "worker_epoch",
            "last_step",
            "epoch_count",
        } or not isinstance(payload.get("worker_epoch"), str):
            raise ValueError("invalid completion")
        with self.lock:
            self._member(rank, payload.get("worker_epoch"))
            if (
                self.descriptor["status"] == "complete"
                and self.completions.get(rank) == payload
            ):
                return True
            self._active()
            if (
                type(payload.get("last_step")) is not int
                or payload["last_step"] < 0
                or type(payload.get("epoch_count")) is not int
                or (payload["epoch_count"] < 1)
            ):
                raise ValueError("invalid completion")
            if rank in self.completions and self.completions[rank] != payload:
                raise Conflict("completion conflict")
            if rank not in self.completions:
                self.completions[rank] = deepcopy(payload)
                self.last_progress = time.monotonic()
                if self.completion_since is None:
                    self.completion_since = self.last_progress
            if len(self.completions) != self.descriptor["world_size"]:
                return False
            if (
                len(
                    {
                        (p["last_step"], p["epoch_count"])
                        for p in self.completions.values()
                    }
                )
                != 1
            ):
                self._set_status("failed")
                raise Conflict("completion step conflict")
            self._set_status("complete")
            return True

    def _evaluate(self):
        while not self.stop_evaluator.is_set():
            with self.lock:
                delay = 0.01 if self.pending_since is not None else 0.05
            self.wake_evaluator.wait(delay)
            self.wake_evaluator.clear()
            if self.stop_evaluator.is_set():
                break
            with self.lock:
                if self.descriptor["status"] != "running":
                    continue
                now = time.monotonic()
                if (
                    self.run_started is not None
                    and now - self.run_started >= self.max_run_seconds
                    or (
                        self.completion_since is not None
                        and now - self.completion_since >= self.evaluation_timeout
                    )
                ):
                    self._set_status("failed")
                    continue
                if (
                    self.pending_since is not None
                    and now - self.pending_since >= self.evaluation_timeout
                ):
                    self._set_status("failed")
                    continue

    def server_close(self):
        with self.lock:
            if self.decision_trace is not None:
                self.decision_trace.close()
        self.stop_evaluator.set()
        self.wake_evaluator.set()
        if self.resource_cache is not None:
            self.resource_cache.close()
        if hasattr(self, "evaluator_thread"):
            self.evaluator_thread.join(timeout=1)
        super().server_close()


class CoordinatorHandler(BaseHTTPRequestHandler):

    def respond(self, status, result):
        body = json.dumps(result, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def dispatch(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if self.command == "GET" and url.path in ("/healthz", "/readyz"):
            return (200, {"status": "ok"})
        if (
            len(parts) < 3
            or parts[:2] != ["internal", "runs"]
            or parts[2] != self.server.descriptor["run_id"]
        ):
            return (404, {"error": "unknown endpoint"})
        path = parts[3:]
        if self.command == "GET" and (not path):
            return (200, self.server.snapshot())
        if self.headers.get("X-NGDS-Run-Token") != self.server.descriptor["run_token"]:
            raise Conflict("run token mismatch")
        payload = None
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Content-Type must be application/json")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError("invalid body length")
            self.connection.settimeout(5)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete body")
            payload = json.loads(
                raw,
                parse_constant=lambda value: (_ for _ in ()).throw(
                    ValueError("invalid JSON number")
                ),
            )
            if not isinstance(payload, dict):
                raise ValueError("expected object")
        if self.command == "GET" and path == ["checkpoint"]:
            return (200, self.server.checkpoint_state())
        if self.command == "POST" and path == ["profiling"]:
            result = self.server.profile_worker(payload)
            return (200, result) if result else (202, {})
        if (
            self.command == "POST"
            and len(path) == 3
            and (path[0] == "evaluations")
            and (path[2] == "observations")
        ):
            self.server.submit(int(path[1]), payload)
            return (200, {})
        if self.command == "POST" and path == ["workers"]:
            return (200, self.server.register(payload))
        if (
            self.command == "POST"
            and len(path) == 3
            and (path[0] == "workers")
            and (path[2] in ("fail", "complete"))
        ):
            rank = int(path[1])
            if path[2] == "fail":
                self.server.fail(rank, payload)
                return (200, {})
            return (200 if self.server.complete(rank, payload) else 202, {})
        if len(path) in (2, 3) and path[0] == "evaluations":
            step = int(path[1])
            if step < 0:
                raise ValueError("invalid step")
            if self.command == "POST" and path[2:] == ["acks"]:
                self.server.ack(step, payload)
                return (200, {})
            if self.command == "GET" and path[2:] in ([], ["release"]):
                query = parse_qs(url.query, strict_parsing=True)
                if (
                    not {"rank", "worker_epoch"} <= set(query)
                    or set(query) - {"rank", "worker_epoch", "wait_seconds"}
                    or any((len(v) != 1 for v in query.values()))
                ):
                    raise ValueError("rank and worker_epoch required")
                rank, epoch = (int(query["rank"][0]), query["worker_epoch"][0])
                wait_seconds = float(query.get("wait_seconds", ["0"])[0])
                if not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 1:
                    raise ValueError("wait_seconds must be finite and between 0 and 1")
                result = self.server.wait_for_result(
                    step, rank, epoch, wait_seconds, release=bool(path[2:])
                )
                return (200, result) if result is not None else (202, {})
        return (404, {"error": "unknown endpoint"})

    def handle_request(self):
        if self.command == "GET" and urlsplit(self.path).path == "/metrics":
            with self.server.lock:
                values = dict(self.server.metrics)
                descriptor = deepcopy(self.server.descriptor)
                step = self.server.next_step
                state = self.server.evaluations.get(step)
                missing = (
                    set(range(descriptor["world_size"])) - set(state["acks"])
                    if state
                    else set()
                )
            label = "run_id=" + json.dumps(descriptor["run_id"])
            counters = (
                "evaluation_requests",
                "decisions",
                "new_compositions",
                "applied_acks",
                "releases",
            )
            lines = [
                f"ngds_coordinator_{key}_total{{{label}}} {values[key]}"
                for key in counters
            ]
            lines += [
                f"ngds_coordinator_calculate_seconds_{key}{{{label}}} {values['calculate_seconds_' + key]}"
                for key in ("sum", "count")
            ]
            lines += [
                f"ngds_coordinator_run_active{{{label}}} {int(descriptor['status'] == 'running')}",
                f"ngds_coordinator_run_failed{{{label}}} {int(descriptor['status'] == 'failed')}",
                f"ngds_coordinator_pending_step{{{label}}} {step}",
            ]
            lines += [
                f'ngds_coordinator_missing_ack{{{label},rank="{rank}"}} 1'
                for rank in sorted(missing)
            ]
            body = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            status, result = self.dispatch()
        except (ValueError, TypeError, KeyError, OSError) as exc:
            status, result = (400, {"error": str(exc)})
        except Conflict as exc:
            status, result = (409, {"error": str(exc)})
        except Exception as exc:
            self.log_error("processing failed: %s", exc)
            status, result = (500, {"error": "coordinator processing failed"})
        self.respond(status, result)

    do_GET = handle_request
    do_POST = handle_request

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--run-id", default=os.getenv("RUN_ID"))
    parser.add_argument(
        "--world-size", type=int, default=int(os.getenv("WORLD_SIZE", "0"))
    )
    parser.add_argument(
        "--global-batch-size",
        type=int,
        default=int(os.getenv("GLOBAL_BATCH_SIZE", "0")),
    )
    parser.add_argument(
        "--prometheus-url",
        default=os.getenv("PROMETHEUS_URL"),
        required=not bool(os.getenv("PROMETHEUS_URL")),
    )
    parser.add_argument(
        "--calculator",
        metavar="MODULE:CLASS",
        default=os.getenv("ALLOCATION_CALCULATOR"),
        required=not bool(os.getenv("ALLOCATION_CALCULATOR")),
        help="External AllocationCalculator class under NGDS_IMPLEMENTATIONS_DIR (or set ALLOCATION_CALCULATOR)",
    )
    parser.add_argument(
        "--worker-batch-limits",
        default=os.getenv("WORKER_BATCH_LIMITS"),
        type=lambda value: [int(limit) for limit in value.split(",")],
    )
    parser.add_argument(
        "--initial-allocation",
        default=os.getenv("INITIAL_ALLOCATION"),
        type=lambda value: [int(size) for size in value.split(",")],
    )
    args = parser.parse_args()
    if not args.prometheus_url.startswith(("http://", "https://")):
        parser.error("PROMETHEUS_URL must be an HTTP(S) URL")
    try:
        calculator = load_implementation(args.calculator, AllocationCalculator)
        profile_for(calculator)
    except (ImportError, AttributeError, TypeError, ValueError, OSError) as exc:
        parser.error(f"--calculator {args.calculator}: {exc}")
    restore = None
    if os.getenv("NGDS_CALCULATOR_STATE"):
        from pathlib import Path

        path = Path(os.environ["NGDS_CALCULATOR_STATE"])
        if path.is_file():
            restore = json.loads(path.read_text())
    with CoordinatorServer(
        (args.host, args.port),
        run_id=args.run_id,
        world_size=args.world_size,
        global_batch_size=args.global_batch_size,
        calculator=calculator,
        worker_batch_limits=args.worker_batch_limits,
        initial_allocation=args.initial_allocation,
        node_batch_limits=(
            json.loads(os.environ["NODE_BATCH_LIMITS"])
            if "NODE_BATCH_LIMITS" in os.environ
            else None
        ),
        restore_snapshot=restore,
        evaluation_timeout=float(os.getenv("NGDS_EVALUATION_TIMEOUT", "120")),
        max_run_seconds=float(os.getenv("NGDS_RUN_TIMEOUT", "86400")),
        resource_url=args.prometheus_url,
        decision_trace_path=os.getenv("NGDS_DECISION_TRACE_PATH"),
        resource_poll_seconds=float(os.getenv("NGDS_RESOURCE_POLL_SECONDS", "15")),
        resource_query_timeout=float(os.getenv("NGDS_RESOURCE_QUERY_TIMEOUT", "3")),
    ) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()

"""Direct, bounded worker-to-coordinator control requests."""

import json
import math
import os
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from calculator.batch import resolve_limits, valid_allocation


class CoordinatorClient:

    def __init__(
        self, base_url, run_id, *, timeout=5, attempts=3, retry_delay=0.05, deadline=60
    ):
        if not run_id or not run_id.strip():
            raise ValueError("run_id must be nonempty")
        if (
            not math.isfinite(timeout)
            or timeout <= 0
            or attempts < 1
            or (not math.isfinite(deadline))
            or (deadline <= 0)
        ):
            raise ValueError("timeout, deadline and attempts must be positive")
        if not math.isfinite(retry_delay) or retry_delay < 0:
            raise ValueError("retry_delay must be finite and nonnegative")
        self.url = base_url.rstrip("/") + "/internal/runs/" + quote(run_id, safe="")
        self.run_id, self.timeout, self.attempts = (run_id, timeout, attempts)
        self.retry_delay, self.deadline = (retry_delay, deadline)
        self.token = None
        self.access_token = None
        self.rank = self.worker_epoch = None

    def _request(self, path="", payload=None, *, deadline=None):
        deadline = deadline or time.monotonic() + self.deadline
        data = (
            None if payload is None else json.dumps(payload, allow_nan=False).encode()
        )
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if self.token is not None:
            headers["X-NGDS-Run-Token"] = self.token
        for attempt in range(self.attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("coordinator boundary deadline exceeded")
            try:
                request = Request(self.url + path, data=data, headers=headers)
                with urlopen(request, timeout=min(self.timeout, remaining)) as response:
                    status, result = (response.status, json.load(response))
                if status not in (200, 201, 202):
                    raise RuntimeError(f"unexpected coordinator status: {status}")
                if not isinstance(result, dict):
                    raise ValueError("invalid coordinator response")
                return (status, result)
            except HTTPError as exc:
                status = exc.code
                exc.close()
                if not 500 <= status < 600:
                    raise RuntimeError(
                        f"coordinator rejected request: HTTP {status}"
                    ) from exc
                failure = exc
            except (OSError, HTTPException) as exc:
                failure = exc
            if attempt + 1 < self.attempts:
                time.sleep(min(self.retry_delay, max(0, deadline - time.monotonic())))
        raise RuntimeError("coordinator request failed after retries") from failure

    def register(self, rank, worker_epoch, identity, world_size, global_batch_size):
        self.rank, self.worker_epoch = (rank, worker_epoch)
        _, descriptor = self._request()
        if (
            descriptor.get("run_id") != self.run_id
            or descriptor.get("world_size") != world_size
            or type(descriptor.get("world_size")) is not int
            or (type(descriptor.get("global_batch_size")) is not int)
            or (descriptor.get("global_batch_size") != global_batch_size)
            or (not isinstance(descriptor.get("run_token"), str))
            or (not descriptor["run_token"])
        ):
            raise ValueError("coordinator descriptor mismatch")
        profile = descriptor.get("calculator_profile")
        if (
            not isinstance(profile, dict)
            or not isinstance(profile.get("name"), str)
            or (not profile["name"].strip())
            or (type(profile.get("version")) is not int)
            or (profile["version"] < 1)
            or (not isinstance(profile.get("requirements"), list))
        ):
            raise ValueError("unsupported coordinator profile")
        from calculator.metrics import validate_profile

        validate_profile(profile)
        self.profile = profile
        self.world_size, self.global_batch_size = (world_size, global_batch_size)
        sizes = descriptor.get("initial_allocation")
        self.worker_batch_limits = resolve_limits(
            descriptor.get("worker_batch_limits"), world_size, global_batch_size
        )
        self._validate_sizes(
            sizes, world_size, global_batch_size, self.worker_batch_limits
        )
        self.node_batch_limits_pending = descriptor.get(
            "node_batch_limits_pending", False
        )
        self.token = descriptor["run_token"]
        self.rank, self.worker_epoch = (rank, worker_epoch)
        self._request(
            "/workers",
            {"rank": rank, "worker_epoch": worker_epoch, "identity": identity},
        )
        return descriptor

    def wait_for_workers(self, world_size):
        deadline = time.monotonic() + self.deadline
        while True:
            _, descriptor = self._request(deadline=deadline)
            if (
                descriptor.get("run_token") != self.token
                or descriptor.get("run_id") != self.run_id
                or descriptor.get("calculator_profile") != self.profile
                or (type(descriptor.get("world_size")) is not int)
                or (descriptor["world_size"] != self.world_size)
                or (type(descriptor.get("global_batch_size")) is not int)
                or (descriptor["global_batch_size"] != self.global_batch_size)
            ):
                raise ValueError("coordinator restarted or descriptor changed")
            limits = resolve_limits(
                descriptor.get("worker_batch_limits"),
                self.world_size,
                self.global_batch_size,
            )
            if limits != self.worker_batch_limits and (
                not getattr(self, "node_batch_limits_pending", False)
            ):
                raise ValueError("coordinator batch limits changed")
            if descriptor.get("status") != "running":
                raise RuntimeError("coordinator run is not active")
            if descriptor.get("all_workers_registered") is True:
                if descriptor.get("registered_ranks") != list(range(world_size)) or any(
                    (type(rank) is not int for rank in descriptor["registered_ranks"])
                ):
                    raise ValueError("invalid registered rank set")
                if descriptor.get("node_batch_limits_pending"):
                    raise ValueError(
                        "coordinator batch limits are pending after registration"
                    )
                self._validate_sizes(
                    descriptor["initial_allocation"],
                    self.world_size,
                    self.global_batch_size,
                    limits,
                )
                self.worker_batch_limits = limits
                self.node_batch_limits_pending = False
                return descriptor
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("worker registration deadline exceeded")
            time.sleep(min(0.05, remaining))

    @staticmethod
    def _validate_sizes(sizes, world_size, global_batch_size, limits=None):
        if not valid_allocation(
            sizes, global_batch_size, limits or [global_batch_size] * world_size
        ):
            raise ValueError("invalid coordinator allocation")

    def _poll(self, path, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("coordinator boundary deadline exceeded")
            wait = min(1.0, self.timeout / 2, remaining / 2)
            query = urlencode(
                {
                    "rank": self.rank,
                    "worker_epoch": self.worker_epoch,
                    "wait_seconds": wait,
                }
            )
            started = time.monotonic()
            status, result = self._request(path + "?" + query, deadline=deadline)
            if status == 200:
                return result
            if time.monotonic() - started < 0.01:
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))

    def submit_observations(
        self,
        step,
        observations,
        epoch_end,
        deadline,
        epoch_summary=None,
        *,
        partial_epoch=None,
    ):
        payload = {
            "rank": self.rank,
            "worker_epoch": self.worker_epoch,
            "observations": observations,
            "epoch_end": epoch_end,
            "epoch_summary": epoch_summary,
        }
        if partial_epoch is not None:
            payload["partial_epoch"] = partial_epoch
        self._request(f"/evaluations/{step}/observations", payload, deadline=deadline)

    def profile_worker(self, observations):
        deadline = time.monotonic() + max(self.deadline, 300)
        payload = {
            "rank": self.rank,
            "worker_epoch": self.worker_epoch,
            "observations": observations,
        }
        while True:
            status, descriptor = self._request("/profiling", payload, deadline=deadline)
            if status == 200:
                self._validate_sizes(
                    descriptor["initial_allocation"],
                    self.world_size,
                    self.global_batch_size,
                    self.worker_batch_limits,
                )
                return descriptor["initial_allocation"]
            if time.monotonic() >= deadline:
                raise TimeoutError("profiling deadline")
            time.sleep(0.2)

    def checkpoint_state(self):
        return self._request("/checkpoint")[1]

    def decision(self, step, version, sizes, deadline):
        decision = self._poll(f"/evaluations/{step}", deadline)
        if (
            any(
                (
                    type(decision.get(key)) is not int
                    for key in (
                        "source_step",
                        "apply_at_step",
                        "base_version",
                        "allocation_version",
                    )
                )
            )
            or decision.get("run_id") != self.run_id
            or decision.get("source_step") != step
            or (decision.get("apply_at_step") != step + 1)
            or (decision.get("base_version") != version)
            or (not isinstance(decision.get("evaluation_id"), str))
            or (not decision["evaluation_id"])
            or (not isinstance(decision.get("decision_id"), str))
            or (not decision["decision_id"])
        ):
            raise ValueError("invalid coordinator decision identity")
        kind, new_version = (decision.get("kind"), decision.get("allocation_version"))
        if kind == "NEW_COMPOSITION":
            if type(new_version) is not int or new_version != version + 1:
                raise ValueError("invalid new allocation version")
            self._validate_sizes(
                decision.get("local_batch_sizes"),
                len(sizes),
                sum(sizes),
                getattr(self, "worker_batch_limits", None),
            )
        elif kind == "NO_CHANGE":
            if new_version != version or decision.get("local_batch_sizes") != sizes:
                raise ValueError("invalid unchanged allocation")
        else:
            raise ValueError("invalid decision kind")
        return decision

    def acknowledge_and_wait(self, step, decision, deadline):
        self._request(
            f"/evaluations/{step}/acks",
            {
                "rank": self.rank,
                "worker_epoch": self.worker_epoch,
                "decision_id": decision["decision_id"],
                "allocation_version": decision["allocation_version"],
                "apply_at_step": decision["apply_at_step"],
            },
            deadline=deadline,
        )
        release = self._poll(f"/evaluations/{step}/release", deadline)
        for key in (
            "evaluation_id",
            "decision_id",
            "apply_at_step",
            "allocation_version",
        ):
            if release.get(key) != decision.get(key) or (
                key in ("apply_at_step", "allocation_version")
                and type(release.get(key)) is not int
            ):
                raise ValueError("invalid release identity")

    def fail(self, reason):
        if self.rank is not None and self.token is not None:
            self._request(
                f"/workers/{self.rank}/fail",
                {"worker_epoch": self.worker_epoch, "reason": str(reason)[:1000]},
            )

    def complete(self, step, epoch_count):
        deadline = time.monotonic() + self.deadline
        payload = {
            "worker_epoch": self.worker_epoch,
            "last_step": step,
            "epoch_count": epoch_count,
        }
        while True:
            status, result = self._request(
                f"/workers/{self.rank}/complete", payload, deadline=deadline
            )
            if status == 200:
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("coordinator completion deadline exceeded")
            time.sleep(min(0.05, remaining))

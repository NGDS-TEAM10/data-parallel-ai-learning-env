"""Optional Prometheus inputs for the direct-observation Coordinator."""

from http.client import HTTPException
import json
import logging
import math
import threading
import time
from urllib.parse import urlencode
from urllib.request import urlopen

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SCOPE_LABELS = {
    "pod": (("namespace", "namespace"), ("pod", "pod_name")),
    "node": (("node_name", "node_name"),),
    "global": (),
}


def _rank_targets(scope, bindings):
    if scope == "global":
        return {(): (None,)}
    targets = {}
    for rank, binding in bindings.items():
        identity = tuple(
            (binding["identity"][field] for _, field in SCOPE_LABELS[scope])
        )
        if all(identity):
            targets.setdefault(identity, []).append(rank)
    return targets


def _snapshot_entry(samples, now, window, max_age):
    samples = tuple(((t, v) for t, v in samples if t <= now + 0.0011))
    if not samples:
        status, selected = ("missing", ())
    elif now - samples[-1][0] > max_age:
        status, selected = ("stale", ())
    else:
        selected = (
            tuple(((t, v) for t, v in samples if now - t <= window))
            if window
            else samples[-1:]
        )
        status = "available" if selected else "missing"
    return {
        "status": status,
        "samples": [{"timestamp": t, "value": v} for t, v in selected],
    }


class ResourceMetricCache:

    def __init__(self, requirements, base_url, poll_seconds=15, timeout=3):
        if any(
            (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
                for value in (poll_seconds, timeout)
            )
        ):
            raise ValueError("invalid resource metric polling configuration")
        self.requirements = requirements
        self.url = base_url.rstrip("/") + "/api/v1/query_range" if base_url else None
        self.poll_seconds, self.timeout = (poll_seconds, timeout)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.series = {}
        self.thread = None

    def start(self, bindings):
        if not self.url or self.stop.is_set():
            return
        targets = {
            req["scope"]: _rank_targets(req["scope"], bindings)
            for req in self.requirements
        }
        if not any(targets.values()):
            return
        self.thread = threading.Thread(
            target=self._poll, args=(targets, time.time()), daemon=True
        )
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=1)

    def _poll(self, targets, registered_at):
        failures = set()
        while not self.stop.is_set():
            for requirement in self.requirements:
                if self.stop.is_set():
                    return
                metric = requirement["metric"]
                ranks = targets[requirement["scope"]]
                if not ranks:
                    continue
                try:
                    series = self._query(requirement, ranks, registered_at)
                except (
                    OSError,
                    HTTPException,
                    ValueError,
                    TypeError,
                    KeyError,
                    OverflowError,
                ) as exc:
                    if metric not in failures:
                        logging.warning(
                            "Optional resource metric %s unavailable: %s", metric, exc
                        )
                    failures.add(metric)
                    continue
                failures.discard(metric)
                with self.lock:
                    self.series[metric] = series
            self.stop.wait(self.poll_seconds)

    def _query(self, requirement, ranks, registered_at):
        end = time.time()
        resolution = requirement["resolution_seconds"]
        window = requirement["window_seconds"]
        start = end - resolution * int(
            max(0, min(window, end - registered_at)) / resolution
        )
        args = urlencode(
            {
                "query": requirement["promql"],
                "start": start,
                "end": end,
                "step": resolution,
                "timeout": f"{max(1, round(self.timeout * 1000))}ms",
            }
        ).encode("ascii")
        with urlopen(self.url, data=args, timeout=self.timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("resource query response exceeds capacity")
        payload = json.loads(body)
        if (
            not isinstance(payload, dict)
            or payload.get("status") != "success"
            or payload.get("warnings")
        ):
            raise ValueError("unsuccessful or incomplete resource query")
        data = payload["data"]
        if (
            not isinstance(data, dict)
            or data.get("resultType") != "matrix"
            or (not isinstance(data.get("result"), list))
        ):
            raise ValueError("unexpected resource query result type")
        result = {}
        identity_labels = tuple(
            (label for label, _ in SCOPE_LABELS[requirement["scope"]])
        )
        for series in data["result"]:
            labels = series["metric"]
            if not isinstance(labels, dict) or any(
                (not isinstance(labels.get(label), str) for label in identity_labels)
            ):
                raise ValueError("invalid resource series labels")
            identity = tuple((labels[label] for label in identity_labels))
            if identity not in ranks:
                continue
            values = series["values"]
            if identity in result or not isinstance(values, list) or len(values) > 241:
                raise ValueError("invalid resource series cardinality")
            samples = []
            previous = -math.inf
            for timestamp, raw in values:
                value = float(raw)
                if (
                    not math.isfinite(timestamp)
                    or timestamp < start - 0.0011
                    or timestamp > end + 0.0011
                    or (timestamp <= previous)
                ):
                    raise ValueError("invalid resource sample timestamp")
                previous = timestamp
                if math.isfinite(value):
                    samples.append((timestamp, value))
            result[identity] = tuple(samples)
        return {
            rank: samples
            for identity, samples in result.items()
            for rank in ranks[identity]
        }

    def snapshot(self, world_size):
        now = time.time()
        with self.lock:
            latest = self.series.copy()
        output = {}
        for requirement in self.requirements:
            metric = requirement["metric"]
            series = latest.get(metric, {})
            window, max_age = (
                requirement["window_seconds"],
                requirement["max_age_seconds"],
            )
            if requirement["scope"] == "global":
                output[metric] = _snapshot_entry(
                    series.get(None, ()), now, window, max_age
                )
            else:
                output[metric] = [
                    {
                        "rank": rank,
                        **_snapshot_entry(series.get(rank, ()), now, window, max_age),
                    }
                    for rank in range(world_size)
                ]
        return output

"""Direct, bounded OTLP/HTTP observation publisher."""

import json
import math
import os
import queue
import re
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from calculator.metrics import RUN_ID


class Publisher:

    def __init__(
        self,
        prometheus_url,
        run_id,
        rank,
        worker_epoch,
        identity,
        *,
        port=9101,
        capacity=256,
        timeout=5,
        attempts=3,
        max_timestamp_drift_ms=1000,
        best_effort=False,
        gpu_uuid=None,
    ):
        if (
            not RUN_ID.fullmatch(run_id)
            or type(rank) is not int
            or rank < 0
            or (not isinstance(worker_epoch, str))
            or (not worker_epoch)
            or (not isinstance(identity, dict))
            or (type(capacity) is not int)
            or (capacity < 1)
            or (type(attempts) is not int)
            or (attempts < 1)
            or isinstance(timeout, bool)
            or (not math.isfinite(timeout))
            or (timeout <= 0)
            or (type(max_timestamp_drift_ms) is not int)
            or (max_timestamp_drift_ms < 0)
            or (port is not None and (type(port) is not int or not 0 <= port <= 65535))
        ):
            raise ValueError("invalid publisher configuration")
        self.url = prometheus_url.rstrip("/") + "/api/v1/otlp/v1/metrics"
        self.headers = {"Content-Type": "application/json"}
        self.run_id, self.rank, self.worker_epoch = (run_id, rank, worker_epoch)
        self.identity = {
            k: identity[k]
            for k in ("namespace", "pod_name", "pod_uid", "node_name")
            if identity.get(k) is not None
        }
        if gpu_uuid is not None:
            self.identity["gpu_uuid"] = gpu_uuid
        if any((not isinstance(v, str) or not v for v in self.identity.values())):
            raise ValueError("invalid resource identity")
        self.timeout, self.attempts, self.max_drift = (
            timeout,
            attempts,
            max_timestamp_drift_ms,
        )
        self.queue = queue.Queue(capacity)
        self.best_effort = best_effort
        self.error = None
        self.sent = self.retries = self.failures = 0
        self.delivery_count = self.queue_count = 0
        self.delivery_seconds = self.queue_seconds = 0.0
        self.stop = threading.Event()
        self.drift_ms = 0
        self.last_time = {}
        self.last_key = {}
        self.history = OrderedDict()
        self.lock = threading.Lock()
        self.closed = False
        self.metrics_server = None
        if port is not None:
            publisher = self

            class Handler(BaseHTTPRequestHandler):

                def do_GET(self):
                    if self.path != "/metrics":
                        self.send_error(404)
                        return
                    body = publisher.metrics().encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            self.metrics_server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            threading.Thread(
                target=self.metrics_server.serve_forever, daemon=True
            ).start()
        self.thread = threading.Thread(target=self._send, daemon=True)
        self.thread.start()

    def publish(self, kind, observation):
        if (
            kind not in ("iteration", "epoch", "epoch_wait", "allocation_wait", "run")
            or not isinstance(observation, dict)
            or (not observation)
        ):
            raise ValueError("invalid observation")
        for field, value in observation.items():
            if (
                not isinstance(field, str)
                or not re.fullmatch("[a-z][a-z0-9_]*", field)
                or isinstance(value, bool)
                or (not isinstance(value, (int, float)))
                or (not math.isfinite(value))
                or (isinstance(value, int) and abs(value) > 2**53)
            ):
                raise ValueError("invalid observation field")
        key_name = {
            "iteration": "step",
            "allocation_wait": "step",
            "epoch": "epoch_index",
            "epoch_wait": "epoch_index",
        }.get(kind)
        key = observation.get(key_name) if key_name else 0
        if type(key) is not int or key < 0:
            raise ValueError("invalid observation key")
        canonical = json.dumps(
            observation, sort_keys=True, allow_nan=False, separators=(",", ":")
        )
        with self.lock:
            self.check()
            if self.closed:
                raise RuntimeError("publisher closed")
            history_key = (kind, key)
            if history_key in self.history:
                old, ts = self.history[history_key]
                if old != canonical:
                    raise ValueError("conflicting observation")
                return ts
            if key <= self.last_key.get(kind, -1):
                raise ValueError("old observation key")
            now = time.time_ns() // 1000000
            ts = max(now, self.last_time.get(kind, -1) + 1)
            drift = ts - now
            if drift > self.max_drift:
                if self.best_effort:
                    self.failures += 1
                    return None
                raise RuntimeError("transport timestamp drift exceeded")
            attrs = {
                "run_id": self.run_id,
                "rank": str(self.rank),
                "worker_epoch": self.worker_epoch,
                **self.identity,
            }
            if os.getenv("NGDS_LOGICAL_RUN_ID"):
                attrs["attempt_id"] = os.getenv("RUN_ID", self.run_id)
            attributes = [
                {"key": k, "value": {"stringValue": v}} for k, v in attrs.items()
            ]
            metrics = [
                {
                    "name": f"ngds_{kind}_{field}",
                    "gauge": {
                        "dataPoints": [
                            {
                                "attributes": attributes,
                                "timeUnixNano": str(ts * 1000000),
                                "asDouble": value,
                            }
                        ]
                    },
                }
                for field, value in sorted(observation.items())
            ]
            payload = {
                "resourceMetrics": [
                    {"scopeMetrics": [{"scope": {"name": "ngds"}, "metrics": metrics}]}
                ]
            }
            body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
            try:
                self.queue.put_nowait((body, time.monotonic()))
            except queue.Full as exc:
                self.failures += 1
                if self.best_effort:
                    return None
                self.error = RuntimeError("monitoring queue overflow")
                raise self.error from exc
            self.last_time[kind], self.last_key[kind], self.drift_ms = (ts, key, drift)
            self.history[history_key] = (canonical, ts)
            if len(self.history) > 512:
                self.history.popitem(last=False)
            return ts

    def _send(self):
        while True:
            item = self.queue.get()
            if item is None:
                self.queue.task_done()
                return
            body, queued_at = item
            self.queue_count += 1
            self.queue_seconds += time.monotonic() - queued_at
            success = False
            for attempt in range(self.attempts):
                if self.stop.is_set():
                    break
                started = time.monotonic()
                try:
                    req = Request(self.url, body, self.headers, method="POST")
                    with urlopen(req, timeout=self.timeout) as response:
                        data = response.read()
                        result = json.loads(data) if data else {}
                        if not isinstance(result, dict) or set(result) - {
                            "partialSuccess"
                        }:
                            raise ValueError("invalid OTLP response")
                        partial = result.get("partialSuccess", {})
                        if not isinstance(partial, dict) or set(partial) - {
                            "rejectedDataPoints",
                            "errorMessage",
                        }:
                            raise ValueError("invalid OTLP partial success")
                        rejected = partial.get("rejectedDataPoints", 0)
                        if (
                            isinstance(rejected, bool)
                            or not isinstance(rejected, (str, int))
                            or (not str(rejected).isdigit())
                        ):
                            raise ValueError("invalid OTLP rejected count")
                        if (
                            not isinstance(partial.get("errorMessage", ""), str)
                            or int(rejected)
                            or partial.get("errorMessage")
                        ):
                            raise ValueError("OTLP partial success: " + str(partial))
                        success = True
                    break
                except HTTPError as exc:
                    if exc.code < 500 and exc.code != 429:
                        break
                except (OSError, URLError):
                    pass
                except (ValueError, TypeError, AttributeError):
                    break
                finally:
                    self.delivery_count += 1
                    self.delivery_seconds += time.monotonic() - started
                if attempt + 1 < self.attempts:
                    self.retries += 1
                    time.sleep(0.1 * 2**attempt)
            if success:
                self.sent += 1
            else:
                self.failures += 1
                if not self.best_effort:
                    self.error = RuntimeError("monitoring delivery failed")
            self.queue.task_done()
            if not success and (not self.best_effort):
                return

    def check(self):
        if self.error:
            raise self.error

    def flush(self, timeout=15):
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks and time.monotonic() < deadline:
            self.check()
            time.sleep(0.01)
        self.check()
        if self.queue.unfinished_tasks:
            if self.best_effort:
                self.failures += self.queue.unfinished_tasks
                return
            raise RuntimeError("monitoring flush timeout")

    def close(self):
        if self.closed:
            return
        try:
            self.flush()
        finally:
            self.closed = True
            self.stop.set()
            if self.metrics_server:
                self.metrics_server.shutdown()
                self.metrics_server.server_close()
            while True:
                try:
                    self.queue.get_nowait()
                    self.queue.task_done()
                except queue.Empty:
                    break
            self.queue.put_nowait(None)
            self.thread.join(timeout=self.timeout + 1)

    def metrics(self):
        return f"ngds_worker_push_queue_depth {self.queue.qsize()}\nngds_worker_push_sent_total {self.sent}\nngds_worker_push_retries_total {self.retries}\nngds_worker_push_failures_total {self.failures}\nngds_worker_push_timestamp_drift_ms {self.drift_ms}\nngds_worker_push_delivery_seconds_count {self.delivery_count}\nngds_worker_push_delivery_seconds_sum {self.delivery_seconds}\nngds_worker_push_queue_seconds_count {self.queue_count}\nngds_worker_push_queue_seconds_sum {self.queue_seconds}\n"

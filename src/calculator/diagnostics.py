"""Optional structured diagnostics emitted by a Calculator during one call."""

from contextlib import contextmanager
from contextvars import ContextVar
import json


_events = ContextVar("calculator_diagnostics", default=None)


@contextmanager
def capture():
    events = {"events": [], "dropped": 0}
    token = _events.set((events, 0))
    try:
        yield events
    finally:
        _events.reset(token)


def record(event, **fields):
    active = _events.get()
    if active is None:
        return
    output, size = active
    if len(output["events"]) < 128 and size < 65536:
        try:
            encoded = json.dumps(
                {"event": event, **fields}, allow_nan=False, separators=(",", ":")
            )
            size += len(encoded.encode("utf-8"))
            if size <= 65536:
                output["events"].append(json.loads(encoded))
                _events.set((output, size))
                return
        except (TypeError, ValueError, OverflowError):
            pass
    output["dropped"] += 1

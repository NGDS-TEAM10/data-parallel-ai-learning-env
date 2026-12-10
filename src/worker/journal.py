"""Best-effort durable observation sink, separate from the training thread."""

import json
import queue
import threading
from pathlib import Path


class ObservationJournal:

    def __init__(self, path, capacity=1024):
        self.path = Path(path)
        self.queue = queue.Queue(capacity)
        self.dropped = 0
        self.failed = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def append(self, row):
        if self.failed:
            self.dropped += 1
            return
        try:
            self.queue.put_nowait(dict(row))
        except queue.Full:
            self.dropped += 1

    def _write(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", buffering=65536) as stream:
                while not self.stop.is_set() or not self.queue.empty():
                    try:
                        row = self.queue.get(timeout=0.1)
                    except queue.Empty:
                        stream.flush()
                        continue
                    stream.write(json.dumps(row, allow_nan=False) + "\n")
                stream.flush()
        except (OSError, ValueError):
            self.failed = True

    def close(self, timeout=5):
        self.stop.set()
        self.thread.join(timeout)
        if self.thread.is_alive() or self.failed:
            self.failed = True
        return self.dropped + self.queue.qsize() + int(self.failed)

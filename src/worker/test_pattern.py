import math
import os
import subprocess
import sys
from time import monotonic, sleep


class PatternLoad:
    def __init__(self, pattern, node, total_steps):
        self.windows = [
            (
                event["id"],
                total_steps * event["start_percent"] // 100,
                total_steps * event["end_percent"] // 100,
                event["load_percent"],
            )
            for event in pattern["events"]
            if event["node"] == node
        ]
        available_cpus = (
            len(os.sched_getaffinity(0))
            if hasattr(os, "sched_getaffinity")
            else (os.cpu_count() or 1)
        )
        self.process_count = min(available_cpus, math.ceil(pattern["cpu_cores"]))
        self.processes = []
        self.current = None

    def for_step(self, step):
        event, load = next(
            (
                (key, load)
                for key, begin, end, load in self.windows
                if begin <= step < end
            ),
            (None, None),
        )
        if event != self.current:
            self.close()
            if event is not None:
                for _ in range(self.process_count):
                    self.processes.append(
                        subprocess.Popen(
                            [
                                sys.executable,
                                "-m",
                                "worker.test_pattern",
                                str(load),
                            ]
                        )
                    )
                self.current = event
        if any(process.poll() is not None for process in self.processes):
            raise RuntimeError("Test pattern CPU process exited during its event")
        return event

    def close(self):
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self.processes.clear()
        self.current = None


def run_load(percent):
    period = 0.02
    busy_time = period * percent / 100
    while True:
        started = monotonic()
        while monotonic() < started + busy_time:
            pass
        idle = started + period - monotonic()
        if idle > 0:
            sleep(idle)


if __name__ == "__main__":
    run_load(int(sys.argv[1]))

import json
import os
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from calculator.baselines.local_batch import LocalBatchCalculator
from coordinator.server import CoordinatorServer


class OtlpSink(BaseHTTPRequestHandler):
    received = 0

    def do_POST(self):
        if self.path != "/api/v1/otlp/v1/metrics":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received += 1
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    run = "cpu-smoke-a1"
    with (
        TemporaryDirectory() as directory,
        ThreadingHTTPServer(("127.0.0.1", 0), OtlpSink) as otlp,
        CoordinatorServer(
            ("127.0.0.1", 0),
            run_id=run,
            world_size=2,
            global_batch_size=32,
            calculator=LocalBatchCalculator(),
        ) as coordinator,
    ):
        servers = (otlp, coordinator)
        for server in servers:
            Thread(target=server.serve_forever, daemon=True).start()
        try:
            root = Path(directory)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            command = [
                sys.executable,
                "-m",
                "torch.distributed.run",
                "--nnodes=1",
                "--nproc-per-node=2",
                f"--master-port={port}",
                "--module",
                "worker.train",
                "--task",
                "worker.tasks.synthetic:SyntheticTask",
                "--epochs",
                "1",
                "--global-batch-size",
                "32",
                "--run-id",
                run,
                "--prometheus-url",
                f"http://127.0.0.1:{otlp.server_port}",
                "--coordinator-url",
                f"http://127.0.0.1:{coordinator.server_port}",
                "--monitoring-port",
                "0",
                "--checkpoint-every",
                "2",
                "--checkpoint-dir",
                str(root / "checkpoints" / run),
                "--output",
                str(root / "model.pt"),
            ]
            result = subprocess.run(
                command,
                env={**os.environ, "OMP_NUM_THREADS": "1", "USE_LIBUV": "0"},
                capture_output=True,
                text=True,
                timeout=100,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert (root / "model.pt").stat().st_size > 0
            assert (root / "checkpoints" / run / "initial.json").is_file()
            assert (root / "checkpoints" / run / "step-000000000001.pt").is_file()
            snapshots = [
                [json.loads(line) for line in path.read_text().splitlines()]
                for path in sorted((root / "metrics" / run).glob("rank-*.jsonl"))
            ]
            assert len(snapshots) == 2
            assert (
                sum(row["local_batch_size"] for rank in snapshots for row in rank)
                == 257
            )
            assert all(len(rank) == 9 for rank in snapshots)
            assert coordinator.snapshot()["status"] == "complete"
            assert coordinator.metrics["decisions"] == 8
            assert OtlpSink.received > 0
            print(
                "CPU Gloo: 2 ranks, 257 samples, 8 decisions, model, checkpoints and OTLP"
            )
        finally:
            for server in servers:
                server.shutdown()


if __name__ == "__main__":
    main()

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import csv
import math
import re
import shutil
import subprocess


FIELDS = {
    "utilization.gpu": "ngds_device_gpu_utilization_percent",
    "memory.used": "ngds_device_gpu_memory_used_bytes",
    "memory.total": "ngds_device_gpu_memory_total_bytes",
}


def samples(executable):
    result = subprocess.run(
        [
            executable,
            "--query-gpu=uuid," + ",".join(FIELDS),
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=4,
    )
    lines = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != len(FIELDS) + 1:
            continue
        uuid, *values = row
        if not re.fullmatch(r"GPU-[0-9a-fA-F-]+", uuid):
            continue
        for (field, metric), value in zip(FIELDS.items(), values):
            try:
                number = float(value)
            except ValueError:
                continue
            if not math.isfinite(number) or number < 0:
                continue
            if field == "utilization.gpu" and number > 100:
                continue
            sample = (
                str(round(number * 1024 * 1024))
                if field.startswith("memory.")
                else f"{number:g}"
            )
            lines.append(f'{metric}{{gpu_uuid="{uuid}"}} {sample}')
    return lines


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            return
        if self.path != "/metrics":
            self.send_error(404)
            return
        try:
            lines = samples(self.server.executable)
        except (OSError, subprocess.SubprocessError):
            self.send_error(503, "GPU query unavailable")
            return
        if not lines:
            self.send_error(503, "GPU telemetry unavailable")
            return
        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    wsl_binary = Path("/usr/lib/wsl/lib/nvidia-smi")
    executable = shutil.which("nvidia-smi") or str(wsl_binary)
    with HTTPServer(("0.0.0.0", 9400), Handler) as server:
        server.executable = executable
        server.serve_forever()

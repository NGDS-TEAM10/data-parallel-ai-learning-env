import hashlib
import io
import os
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen
import json

root = Path("/implementations")
target = root / "exp2_rex_v6"
with urlopen("http://127.0.0.1:8080/runs", timeout=15) as response:
    view = json.load(response)
active = {"starting", "waiting", "running", "stopping"}
if any(r["status"] in active or r.get("cleanup_pending") for r in view["runs"]):
    raise RuntimeError("Wait for current training to finish before registering calculators")
expected = {"__init__.py", "_benchmark.py", "rex.py", "rex_v6.py"}
with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode="r:gz") as bundle:
    content = {
        member.name.rsplit("/", 1)[-1]: bundle.extractfile(member).read()
        for member in bundle
        if member.isfile() and member.name.rsplit("/", 1)[-1] in expected
    }
if content.keys() != expected:
    raise RuntimeError("The source bundle is incomplete")
if target.exists():
    if any((target / name).read_bytes() != data for name, data in content.items()):
        raise RuntimeError("The installed calculators already exist with different source")
else:
    with TemporaryDirectory(prefix=".exp2-rex-v6-", dir=root) as directory:
        package = Path(directory) / target.name
        package.mkdir()
        package.chmod(0o755)
        for name, data in content.items():
            (package / name).write_bytes(data)
            (package / name).chmod(0o644)
            compile(data, name, "exec")
        os.rename(package, target)
sys.path.append(str(root))
from calculator.api import AllocationCalculator
from implementations import discover_implementations, load_implementation

refs = [f"{target.name}.rex_v6:{name}" for name in ("REXV6Calculator", "REXV6FourStepCalculator")]
assert set(refs) <= set(discover_implementations()["calculator"])
variants = [load_implementation(ref, AllocationCalculator) for ref in refs]
assert [v.detection_interval for v in variants] == [1, 4]
assert variants[0].requirements == variants[1].requirements
assert variants[0].evaluation_policy == variants[1].evaluation_policy
assert variants[0].calculate.__func__ is variants[1].calculate.__func__
for name, data in sorted(content.items()):
    print(hashlib.sha256(data).hexdigest(), name)

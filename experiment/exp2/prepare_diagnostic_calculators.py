import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory


SNAPSHOTS = {
    "v6-rex-confirmed-source.py": "v6_rex_confirmed_upload.py",
    "v6-rex-confirmed-corrections-source.py": (
        "v6_rex_confirmed_correction_variants_upload.py"
    ),
}


def source_hashes(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.py"))
    }


def prepare(source, destination):
    if destination.exists():
        raise FileExistsError(destination)
    patch = Path(__file__).resolve().with_name("calculator-diagnostics.patch")
    with TemporaryDirectory(dir=destination.parent) as temporary:
        package = Path(temporary) / "implementations"
        package.mkdir()
        for filename in ("calculators.tar.gz", "rex-v6-calculators.tar.gz"):
            with tarfile.open(source / filename) as bundle:
                bundle.extractall(package, filter="data")
        for original, filename in SNAPSHOTS.items():
            shutil.copyfile(source / original, package / filename)
        before = source_hashes(package)
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=package, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=package, check=True)
        after = source_hashes(package)
        for path in package.rglob("*.py"):
            compile(path.read_bytes(), str(path), "exec")
        (package / "diagnostics-sources.json").write_text(
            json.dumps(
                {
                    "diagnostics_patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
                    "source_sha256": before,
                    "instrumented_sha256": after,
                },
                indent=2,
            ) + "\n"
        )
        package.rename(destination)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("results", type=Path, help="Exp2 results containing source snapshots")
    parser.add_argument("output", type=Path, help="New standalone implementations directory")
    args = parser.parse_args()
    prepare(args.results.resolve(), args.output.resolve())


if __name__ == "__main__":
    main()

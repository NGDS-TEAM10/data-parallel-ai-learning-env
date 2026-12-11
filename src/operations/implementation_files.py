from importlib.machinery import PathFinder
import keyword
import os
import re
import sys
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from implementations import DEFAULT_IMPLEMENTATION_DIRS
from operations.source_imports import inspect_upload


MAX_SOURCE_BYTES = 256 * 1024


def implementation_root():
    return Path(os.environ["NGDS_IMPLEMENTATIONS_DIR"]).resolve()


def source_path(name):
    if not isinstance(name, str) or not name or len(name) > 255:
        raise ValueError("Choose a Python source file")
    relative = PurePosixPath(name)
    if (
        relative.is_absolute()
        or relative.as_posix() != name
        or relative.suffix != ".py"
        or not all(part.isidentifier() for part in relative.with_suffix("").parts)
    ):
        raise ValueError("Use a Python module path ending in .py")
    root = implementation_root()
    target = root.joinpath(*relative.parts)
    if target.resolve() != target:
        raise ValueError("Symbolic links are unavailable")
    return target


def seed_default_implementations():
    root = implementation_root()
    installed = root / ".defaults-installed"
    if installed.is_file():
        return
    bundled = Path(
        os.getenv(
            "NGDS_DEFAULT_IMPLEMENTATIONS_DIR", Path(__file__).resolve().parents[1]
        )
    )
    for relative in DEFAULT_IMPLEMENTATION_DIRS:
        sources = sorted((bundled / relative).glob("*.py"))
        if not sources:
            raise FileNotFoundError(f"No bundled implementation files for {relative}")
        for source in sources:
            if source.name in {"__init__.py", "training_task.py"}:
                continue
            active = root / relative / source.name
            archived = root / ".removed" / relative / source.name
            if archived.is_file() and not archived.stat().st_size:
                archived.write_bytes(source.read_bytes())
            elif not active.exists() and not archived.exists():
                active.parent.mkdir(parents=True, exist_ok=True)
                publish_source(active, source.read_bytes())
    installed.touch()


def archive_path(path):
    root = implementation_root()
    archive = root / ".removed" / path.relative_to(root)
    if archive.resolve() != archive:
        raise ValueError("Symbolic links are unavailable")
    return archive


def read_source(name):
    path = source_path(name)
    if not path.is_file():
        path = archive_path(path)
    with path.open("rb") as stream:
        source = stream.read(MAX_SOURCE_BYTES + 1)
    if len(source) > MAX_SOURCE_BYTES:
        raise ValueError("Python source is larger than 256 KiB")
    return source.decode("utf-8")


def remove_source(name):
    path = source_path(name)
    if (
        path.relative_to(implementation_root()).parent
        not in DEFAULT_IMPLEMENTATION_DIRS
    ):
        path.unlink()
        return
    archived = archive_path(path)
    archived.parent.mkdir(parents=True, exist_ok=True)
    if archived.exists():
        raise ValueError("A removed copy of this implementation already exists")
    path.rename(archived)


def restore_source(name):
    path = source_path(name)
    archived = archive_path(path)
    if path.exists():
        raise ValueError("An implementation file with that name already exists")
    archived.rename(path)


def upload_name(name):
    if (
        not isinstance(name, str)
        or not name.endswith(".py")
        or len(name) > 255
        or "/" in name
        or "\\" in name
    ):
        raise ValueError("Choose a Python source file")
    stem = re.sub(r"[^\w]", "_", name[:-3])
    if not stem.isidentifier() or keyword.iskeyword(stem):
        stem = "_" + stem
    if not stem.isidentifier() or not name[:-3]:
        raise ValueError("Choose a valid Python filename")
    if (
        stem == "__init__"
        or stem in sys.stdlib_module_names
        or PathFinder.find_spec(stem) is not None
    ):
        raise ValueError("Choose a filename outside installed Python packages")
    return stem + ".py"


def write_source(name, source):
    name = upload_name(name)
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Upload a nonempty UTF-8 Python source file")
    content = source.encode("utf-8")
    if len(content) > MAX_SOURCE_BYTES:
        raise ValueError("Python source is larger than 256 KiB")
    path = source_path(name)
    content, changes = inspect_upload(source, name, implementation_root())
    if len(content) > MAX_SOURCE_BYTES:
        raise ValueError("Python source is larger than 256 KiB")
    publish_source(path, content)
    return {"path": name, "imports": changes}


def publish_source(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            temporary.chmod(0o644)
            try:
                os.link(temporary, path)
            except FileExistsError as error:
                raise ValueError(
                    "An implementation file with that path already exists"
                ) from error
        finally:
            temporary.unlink(missing_ok=True)

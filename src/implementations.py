import ast
import os
import sys
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


DEFAULT_IMPLEMENTATION_DIRS = (Path("worker/tasks"), Path("calculator/baselines"))


def parse_implementation(spec):
    if not isinstance(spec, str):
        raise ValueError("Expected module:ClassName")
    module_name, separator, class_name = spec.partition(":")
    if (
        not separator
        or not all(part.isidentifier() for part in module_name.split("."))
        or not class_name.isidentifier()
    ):
        raise ValueError("Expected module:ClassName")
    return module_name, class_name


def implementation_source(root, module):
    relative = Path(*module.split("."))
    for name in (relative / "__init__.py", relative.with_suffix(".py")):
        path = root / name
        if path.is_file() and path.resolve() == path:
            return path
    raise ValueError(f"{module} is not installed in the shared implementation volume")


def validate_implementation(spec):
    module, name = parse_implementation(spec)
    if root := os.getenv("NGDS_IMPLEMENTATIONS_DIR"):
        implementation_source(Path(root).resolve(), module)
    return module, name


def load_source(root, module_name):
    path = implementation_source(root, module_name)
    if str(root) not in sys.path:
        sys.path.append(str(root))
    parent, _, child = module_name.rpartition(".")
    if parent:
        package = import_module(parent)
        directory = path.parent.parent if path.name == "__init__.py" else path.parent
        search_path = str(directory)
        package.__path__ = [
            search_path,
            *(item for item in package.__path__ if item != search_path),
        ]

    existing = sys.modules.get(module_name)
    if getattr(existing, "__file__", None) == str(path):
        return existing
    spec = spec_from_file_location(module_name, path)
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if existing is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = existing
        raise
    if parent:
        setattr(package, child, module)
    return module


def load_implementation(spec, base_class):
    module_name, class_name = parse_implementation(spec)
    root = os.getenv("NGDS_IMPLEMENTATIONS_DIR")
    module = (
        load_source(Path(root).resolve(), module_name)
        if root
        else import_module(module_name)
    )
    implementation = getattr(module, class_name)
    if not isinstance(implementation, type) or not issubclass(
        implementation, base_class
    ):
        raise TypeError(f"{spec} must implement {base_class.__name__}")
    return implementation()


def discover_implementation_files():
    root = Path(os.environ["NGDS_IMPLEMENTATIONS_DIR"]).resolve()
    archive = root / ".removed"
    files = []
    contracts = {"TrainingTask": "task", "AllocationCalculator": "calculator"}
    for directory in (root, archive):
        for path in directory.rglob("*.py"):
            relative = path.relative_to(directory)
            builtin = relative.parent in DEFAULT_IMPLEMENTATION_DIRS
            parts = relative.with_suffix("").parts
            if not all(part.isidentifier() for part in parts) or path.resolve() != path:
                continue
            if not path.is_file():
                continue
            if parts[-1] == "__init__":
                parts = parts[:-1]
            implementations = {"task": [], "calculator": []}
            if parts:
                try:
                    statements = ast.parse(path.read_bytes(), filename=str(path)).body
                except (OSError, SyntaxError, ValueError):
                    statements = []
                bases = contracts.copy()
                module = ".".join(parts)
                for statement in statements:
                    if isinstance(statement, ast.ImportFrom):
                        for imported in statement.names:
                            if imported.asname and imported.name in contracts:
                                bases[imported.asname] = contracts[imported.name]
                    if not isinstance(statement, ast.ClassDef):
                        continue
                    for base in statement.bases:
                        name = (
                            base.id
                            if isinstance(base, ast.Name)
                            else getattr(base, "attr", None)
                        )
                        if kind := bases.get(name):
                            bases[statement.name] = kind
                            if not statement.name.startswith("_"):
                                implementations[kind].append(
                                    f"{module}:{statement.name}"
                                )
                            break
            if builtin and not any(implementations.values()):
                continue
            files.append(
                {
                    "path": relative.as_posix(),
                    "builtin": builtin,
                    "removed": directory == archive,
                    "implementations": implementations,
                }
            )
    return sorted(files, key=lambda file: (not file["builtin"], file["path"]))


def discover_implementations():
    choices = {"task": set(), "calculator": set()}
    for file in discover_implementation_files():
        if not file["removed"]:
            for kind, specs in file["implementations"].items():
                choices[kind].update(specs)
    return {kind: sorted(specs) for kind, specs in choices.items()}

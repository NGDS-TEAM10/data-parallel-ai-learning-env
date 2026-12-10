import ast
import os
import sys
from importlib import import_module
from pathlib import Path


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


def load_implementation(spec, base_class):
    module_name, class_name = parse_implementation(spec)
    root = os.getenv("NGDS_IMPLEMENTATIONS_DIR")
    if root and str(Path(root).resolve()) not in sys.path:
        sys.path.append(str(Path(root).resolve()))
    implementation = getattr(import_module(module_name), class_name)
    if not isinstance(implementation, type) or not issubclass(
        implementation, base_class
    ):
        raise TypeError(f"{spec} must implement {base_class.__name__}")
    return implementation()


def discover_implementations():
    source = Path(__file__).resolve().parent
    directories = [
        (source, source / "worker" / "tasks"),
        (source, source / "calculator" / "baselines"),
    ]
    if external := os.getenv("NGDS_IMPLEMENTATIONS_DIR"):
        root = Path(external)
        directories.append((root, root))

    choices = {"task": set(), "calculator": set()}
    contracts = {"TrainingTask": "task", "AllocationCalculator": "calculator"}
    for root, directory in directories:
        for path in directory.rglob("*.py"):
            parts = path.relative_to(root).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if not parts or not all(part.isidentifier() for part in parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            try:
                statements = ast.parse(path.read_bytes(), filename=str(path)).body
            except (OSError, SyntaxError, ValueError):
                continue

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
                            choices[kind].add(f"{module}:{statement.name}")
                        break

    return {kind: sorted(specs) for kind, specs in choices.items()}

import ast
import io
import sys
import tokenize
from importlib import import_module
from importlib.machinery import PathFinder

from implementations import declared_implementations


LEGACY_IMPORTS = {
    "ngds.calculator": "calculator",
    "ngds.calculator.api": "calculator.api",
    "ngds.batch_limits": "calculator.batch",
    "ngds.monitoring.contracts": "calculator.metrics",
}
CALCULATOR_MODULES = {
    "calculator",
    "calculator.api",
    "calculator.batch",
    "calculator.metrics",
    "calculator.validation",
}


def normalize_imports(source, tree):
    lines = source.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    token_indices = {
        (row, len(lines[row - 1][:column].encode("utf-8"))): index
        for index, token in enumerate(tokens)
        for row, column in (token.start,)
        if row <= len(lines)
    }

    edits = []
    changes = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level:
            candidates = ((node.module, node, 1),)
        elif isinstance(node, ast.Import):
            candidates = (
                (alias.name, alias, 0) for alias in node.names if alias.asname
            )
        else:
            continue
        for old, position, skip in candidates:
            if old not in LEGACY_IMPORTS:
                continue
            index = token_indices[position.lineno, position.col_offset] + skip
            final = index + 2 * old.count(".")
            start_row, start_col = tokens[index].start
            end_row, end_col = tokens[final].end
            replacement = LEGACY_IMPORTS[old]
            edits.append(
                (
                    offsets[start_row - 1] + start_col,
                    offsets[end_row - 1] + end_col,
                    replacement,
                )
            )
            changes[old] = replacement
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source, changes


def find_module(name, root):
    parts = name.split(".")
    if len(parts) == 1 and parts[0] in sys.builtin_module_names:
        return True
    locations = [*sys.path, str(root)]
    for index in range(len(parts)):
        spec = PathFinder.find_spec(".".join(parts[: index + 1]), locations)
        if spec is None:
            return False
        locations = spec.submodule_search_locations
        if locations is None and index < len(parts) - 1:
            return False
    return True


def direct_imports(statements):
    for node in statements:
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            yield node
        elif isinstance(node, ast.ClassDef):
            yield from direct_imports(node.body)


def inspect_upload(source, name, root):
    source = source.replace("\r\n", "\n").replace("\r", "\n").removeprefix("\ufeff")
    try:
        tree = ast.parse(source, filename=name)
        source, changes = normalize_imports(source, tree)
        tree = ast.parse(source, filename=name)
        content = source.encode("utf-8")
        encoding, _ = tokenize.detect_encoding(io.BytesIO(content).readline)
        if encoding not in {"utf-8", "utf-8-sig"}:
            raise ValueError(
                "Use a UTF-8 encoding declaration or remove the encoding declaration."
            )
        compile(content, name, "exec")
    except SyntaxError as error:
        raise ValueError(
            f"Python syntax error on line {error.lineno}: {error.msg}"
        ) from error

    kinds = declared_implementations(tree.body, name[:-3])
    if kinds["task"] and not kinds["calculator"]:
        return content, changes
    for node in direct_imports(tree.body):
        if isinstance(node, ast.ImportFrom) and node.level:
            package = "." * node.level + (node.module or "")
            raise ValueError(
                f"Line {node.lineno}: relative import '{package}' needs a package. "
                "Upload a standalone file or import from the full name of an installed module."
            )
        if isinstance(node, ast.ImportFrom):
            modules = (node.module,)
        else:
            modules = (item.name for item in node.names)
        for module in modules:
            if module in LEGACY_IMPORTS:
                replacement = LEGACY_IMPORTS[module]
                raise ValueError(
                    f"Line {node.lineno}: use 'import {replacement} as <alias>' "
                    f"and update references to '{module}'."
                )
            if module == name[:-3]:
                continue
            if not find_module(module, root):
                raise ValueError(
                    f"Line {node.lineno}: module '{module}' is not installed. "
                    "Install the dependency or correct the import before uploading."
                )
        if isinstance(node, ast.ImportFrom) and node.module in CALCULATOR_MODULES:
            module = import_module(node.module)
            for alias in node.names:
                if (
                    alias.name != "*"
                    and not hasattr(module, alias.name)
                    and not find_module(f"{node.module}.{alias.name}", root)
                ):
                    raise ValueError(
                        f"Line {node.lineno}: '{alias.name}' is not exported by '{node.module}'. "
                        "Update this import to the current Calculator API."
                    )
    return content, changes

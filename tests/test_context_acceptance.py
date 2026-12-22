"""Acceptance of the context manager (Context 2).

``ayder_cli/context/`` imports the standard library and itself, nothing from the rest of ayder:
the application hands it everything else.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

from ayder_cli.context import facts

CONTEXT = Path(facts.__file__).resolve().parent
PACKAGE = "ayder_cli.context"

_IMPORT_ALL = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
for name in sys.argv[2:]:
    importlib.import_module(name)
print(json.dumps({name: getattr(module, "__file__", None) or ""
                  for name, module in sys.modules.items()}))
"""


def _name_of(path: Path) -> str:
    """The dotted name of a file below the package folder."""
    parts = path.relative_to(CONTEXT).with_suffix("").parts
    return ".".join([PACKAGE, *(part for part in parts if part != "__init__")])


def _imports(path: Path) -> set[str]:
    """Every module ``path`` imports by name: relative, nested and type-only imports too."""
    package = _name_of(path) if path.name == "__init__.py" else _name_of(path).rpartition(".")[0]
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            names.add(".".join([*(base if node.level else ()), *filter(None, [node.module])]))
    return names


def test_context_imports_in_isolation(tmp_path):
    """Preservation: every module of the package loads in an interpreter that has nothing else of
    ayder, and names no import outside the standard library and the package."""
    files = sorted(CONTEXT.rglob("*.py"))
    outward = {
        (path.name, name)
        for path in files
        for name in _imports(path)
        if name != PACKAGE
        and not name.startswith(f"{PACKAGE}.")
        and name.split(".")[0] not in sys.stdlib_module_names
    }
    assert not outward

    alone = tmp_path / "alone" / "ayder_cli"
    shutil.copytree(CONTEXT, alone / "context", ignore=shutil.ignore_patterns("__pycache__"))
    (alone / "__init__.py").write_text("", encoding="utf-8")
    modules = [_name_of(path) for path in files]

    # -I ignores the environment and the working directory, -S leaves site-packages out, where
    # ayder is installed.
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _IMPORT_ALL, str(alone.parent), *modules],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    loaded = {
        name: Path(file)
        for name, file in json.loads(run.stdout).items()
        if name.split(".")[0] == "ayder_cli"
    }
    assert set(loaded) == {"ayder_cli", *modules}
    assert all(file.is_relative_to(alone) for file in loaded.values()), loaded

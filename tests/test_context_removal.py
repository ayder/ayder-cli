"""What Context 2 replaced is gone (Context 2, step 18, A45, A46). Environment: real files, a fresh
interpreter. Layer: unit.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
RETIRED = [
    f"ayder_cli.core.{name}" for name in (
        "default_context_manager", "ollama_context_manager", "cache_monitor",
        "context_manager_factory",
    )
]
LOOK = """
import importlib, inspect, json, sys
from ayder_cli import ui
missing = []
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except ModuleNotFoundError as exc:
        missing.append(exc.name)
helpers = [name for name, _ in inspect.getmembers(ui, inspect.isfunction)
           if not name.startswith("_") and inspect.getmodule(getattr(ui, name)) is ui]
print(json.dumps({"missing": missing, "helpers": helpers}))
"""


def test_retired_context_code_absent():
    """Baseline regression (A46): the managers, their factory and the cache monitor can still be
    imported, ``ui.py`` still has the helpers of the old terminal output, and ayder still asks for
    a tokenizer."""
    look = subprocess.run(
        [sys.executable, "-c", LOOK, *RETIRED], capture_output=True, text=True, check=True
    )
    found = json.loads(look.stdout.splitlines()[-1])
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    found["tokenizers"] = [need for need in project["dependencies"] if "tiktoken" in need]
    assert found == {"missing": RETIRED, "helpers": ["describe_tool_action"], "tokenizers": []}

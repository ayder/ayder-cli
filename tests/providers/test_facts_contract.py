"""The facts contract and the defaults a driver without facts gets (Context 1, step 1).

``ayder_cli/context/facts.py`` is the one module the drivers and the later manager share, so it
imports nothing but the standard library. A driver written before it, including a registered class
that does not inherit from ``AIProvider``, keeps working: it reports unknown limits, and its
requests are counted by a default serializer.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ayder_cli.providers import base
from ayder_cli.providers.base import AIProvider, NormalizedStreamChunk
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.conversations import history
from tests.loops.turn_fakes import make_loop, run_turn

SRC = Path(base.__file__).resolve().parents[1]

# "ğ" and "🙂" are one character each here and six and twelve when JSON escapes them to ASCII.
HISTORY = [
    {"role": "system", "content": "Yardımcı ol 🙂"},
    {"role": "user", "content": "dağ", "reasoning_content": "düşünce"},
]
TOOLS = [
    {"type": "function", "function": {"name": "oku", "description": "dosyayı oku"}},
    {"type": "function", "function": {"name": "yaz"}},
]


def _length(part) -> int:
    return len(json.dumps(part, ensure_ascii=False, separators=(",", ":")))


class RegisteredProvider:
    """A registered driver that does not inherit from AIProvider and knows only the old methods."""

    def __init__(self, config, interaction_sink=None):
        self.config = config

    async def list_models(self):
        return ["m"]

    async def chat(self, messages, model, tools=None, options=None, verbose=False):
        return NormalizedStreamChunk("hello", "", [], None, {"total_tokens": 7})

    async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        yield NormalizedStreamChunk("hello", "", [], None, {"total_tokens": 7})


class SubclassProvider(AIProvider):
    """A driver that implements only today's two abstract methods."""

    async def chat(self, messages, model, tools=None, options=None, verbose=False):
        return NormalizedStreamChunk(content="hello")

    async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        yield NormalizedStreamChunk(content="hello")


def _imported_roots(path: Path) -> set[str]:
    """The top-level package of every import in ``path``, nested and conditional ones included.

    A relative import counts as ``ayder_cli``: that is the package it stays inside.
    """
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add("ayder_cli" if node.level else (node.module or "").split(".")[0])
    return roots


_PRINT_CONTRACT = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("facts", sys.argv[1])
facts = importlib.util.module_from_spec(spec)
sys.modules["facts"] = facts
spec.loader.exec_module(facts)
source = {"window": "a field"}
limits = facts.Limits(8192, None, None, source)
source["window"] = "changed later"
print(json.dumps(dict(limits.source)))
"""


def test_contract_is_stdlib_only():
    """New interface: the contract imports the standard library only, and loads without ayder."""
    facts = SRC / "context" / "facts.py"
    assert facts.is_file(), "ayder_cli/context/facts.py is not there"

    for module in (facts, facts.with_name("__init__.py")):
        assert _imported_roots(module) <= set(sys.stdlib_module_names)

    # -I ignores the environment and the working directory, -S leaves site-packages out.
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _PRINT_CONTRACT, str(facts)],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"window": "a field"}  # not what its maker did to it later


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(RegisteredProvider(None), id="registered-class"),
        pytest.param(SubclassProvider(None), id="subclass"),
        # A mock answers any attribute; what it invents is not a driver's method.
        pytest.param(MagicMock(), id="loose-mock"),
    ],
)
def test_optional_facts_defaults(provider):
    """New interface: a driver without facts reports unknown limits and a plain JSON count."""
    assert importlib.util.find_spec("ayder_cli.context") is not None, "no facts contract"
    from ayder_cli.context.facts import Limits
    from ayder_cli.providers.base import provider_limits, provider_request_chars

    messages, tools = copy.deepcopy(HISTORY), copy.deepcopy(TOOLS)

    with_tools = provider_request_chars(provider, "m", messages, tools, {"max_context_tokens": 4096})
    without = provider_request_chars(provider, "m", messages)

    assert without == sum(_length(m) for m in HISTORY)
    assert with_tools == without + sum(_length(t) for t in TOOLS)
    assert (messages, tools) == (HISTORY, TOOLS)
    assert asyncio.run(provider_limits(provider, "m")) == Limits(None, None, None, {})


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
@pytest.mark.parametrize("said", [12.5, -1, "long", True, None, 0, 7])
def test_only_a_length_counts(said, wrapped):
    """Baseline regression (R10): a driver's own count that is no whole number of at least 0 gives
    way to the plain JSON count. Preservation: ``0`` and ``7``, which are lengths."""
    driver = RegisteredProvider(None)
    driver.request_chars = lambda *args: said
    provider = RetryingProvider(driver, RetryConfig()) if wrapped else driver
    plain = sum(_length(part) for part in (*HISTORY, *TOOLS))
    counted = base.provider_request_chars(provider, "m", HISTORY, TOOLS)
    assert (type(counted), counted) == (int, said if said in (0, 7) else plain)


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
def test_old_chunk_constructor_and_registered_turn(wrapped):
    """Preservation: a registered driver that fills the old five fields completes a turn, and
    its old mapping is what the loop counts."""
    orchestrator = ProviderOrchestrator()
    orchestrator.register("legacy", f"{__name__}.RegisteredProvider")
    provider = orchestrator.create(SimpleNamespace(driver="legacy"))
    assert not isinstance(provider, AIProvider)
    if wrapped:
        provider = RetryingProvider(provider, RetryConfig())

    loop = make_loop(provider)
    run_turn(loop)

    assert loop.outcome.status == "completed"
    assert history(loop)[-1] == {"role": "assistant", "content": "hello"}
    assert [args for _, args in loop.cb.of("on_token_usage")] == [(7,)]

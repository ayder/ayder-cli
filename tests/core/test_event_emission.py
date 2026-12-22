"""Structured events must come out of the real call sites, not a stub.

Every test here drives a production method and then reads what landed in
trace.jsonl. None of them calls ``emit_event`` directly: an emitter that was
never wired into ``ChatLoop``/``AgentRegistry`` must make
these fail.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ayder_cli.core.config import Config
from tests.agents.test_catalog import agent_files
from loguru import logger

from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.runner import AgentRunOutcome
from ayder_cli.logging_config import LoggingSettings, setup_logging
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig

from tests.conversations import conversation

# The correlation envelope every event carries (C11 + R-3). `run_id` is NOT in
# it: parent-loop events must omit the key entirely rather than serialise None.
ENVELOPE = {"channel", "evt", "schema_version", "session_id"}

ITERATION_FIELDS = {"n", "model", "content_len", "reasoning_len",
                    "tool_calls", "hist_tokens", "ms"}
TOOL_CALL_FIELDS = {"name", "args_len", "ms", "ok", "err_type"}
AGENT_RUN_FIELDS = {"agent", "run_id", "status", "secs"}

SESSION = "feedfacecafe"


# --- harness ---------------------------------------------------------------


class _Chunk:
    """Minimal stream chunk that ChatLoop understands."""

    def __init__(self, content="", reasoning="", tool_calls=None, usage=None):
        self.content = content
        self.reasoning = reasoning
        self.tool_calls = tool_calls or []
        self.usage = usage


class _ToolCallChunk:
    """Shape expected by the ChatLoop inner loop (matches providers.base)."""

    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.name = name
        self.arguments = arguments
        self._stream_index = 0


class _Callbacks:
    """Cancels the turn from the start, or once the model has thought."""

    def __init__(self, cancelled=False, cancel_at_stop=False):
        self._cancelled = cancelled
        self._cancel_at_stop = cancel_at_stop

    def on_thinking_start(self): pass
    def on_thinking_stop(self): self._cancelled |= self._cancel_at_stop
    def on_assistant_content(self, text): pass
    def on_thinking_content(self, text): pass
    def on_token_usage(self, total_tokens): pass
    def on_tool_start(self, call_id, name, arguments): pass
    def on_tool_complete(self, call_id, result): pass
    def on_tools_cleanup(self): pass
    def on_system_message(self, text): pass

    async def request_confirmation(self, name, arguments):
        approval = MagicMock()
        approval.action = "approve"
        return approval

    def is_cancelled(self):
        return self._cancelled


def _setup(tmp_path: Path) -> None:
    setup_logging(LoggingSettings(
        level="NONE", trace_enabled=True,
        file_path=str(tmp_path / "a.log"),
        error_path=str(tmp_path / "e.log"),
        trace_path=str(tmp_path / "t.jsonl"),
    ))


def _events(tmp_path: Path, evt: str) -> list[dict]:
    logger.complete()
    p = tmp_path / "t.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        if not line.strip():
            continue
        extra = json.loads(line)["record"]["extra"]
        if extra.get("evt") == evt:
            out.append(extra)
    return out


def _text_only_provider():
    class _P:
        async def stream_with_tools(self, messages, model, tools, options, verbose):
            yield _Chunk(content="Done.",
                         usage={"total_tokens": 20, "prompt_tokens": 15,
                                "completion_tokens": 5})
    return _P()


def _tool_then_text_provider(tool_name, arguments='{}'):
    class _P:
        def __init__(self):
            self._turn = 0

        async def stream_with_tools(self, messages, model, tools, options, verbose):
            if self._turn == 0:
                self._turn += 1
                yield _Chunk(tool_calls=[_ToolCallChunk("call_1", tool_name, arguments)],
                             usage={"total_tokens": 10})
            else:
                yield _Chunk(content="Done.", usage={"total_tokens": 20})
    return _P()


def _loop(provider, tool_name="search_codebase", fake_result="ok", run_id=None,
          **cancel):
    registry = MagicMock()
    registry.get_schemas.return_value = [
        {"type": "function", "function": {"name": tool_name, "parameters": {}}}
    ]
    registry.execute.return_value = fake_result
    return ChatLoop(
        llm=provider, registry=registry, conversation=conversation([{"role": "system", "content": "t"}]),
        config=ChatLoopConfig(permissions={"r", "w", "x"}, session_id=SESSION,
                              run_id=run_id),
        callbacks=_Callbacks(**cancel),
    )


# --- iteration -------------------------------------------------------------


@pytest.mark.anyio
async def test_text_only_turn_emits_one_iteration_event(tmp_path):
    _setup(tmp_path)
    await _loop(_text_only_provider()).run()

    events = _events(tmp_path, "iteration")
    assert len(events) == 1
    e = events[0]
    assert set(e) == ENVELOPE | ITERATION_FIELDS, "no field outside the frozen set"
    assert e["session_id"] == SESSION
    assert e["channel"] == "llm"
    assert e["n"] == 1
    assert e["tool_calls"] == 0
    assert e["content_len"] == len("Done.")
    assert e["reasoning_len"] == 0
    assert e["hist_tokens"] == 20
    assert isinstance(e["ms"], int)


@pytest.mark.anyio
async def test_parent_loop_iteration_omits_run_id_entirely(tmp_path):
    """A parent CLI/TUI loop has no run; the key must be absent, not None."""
    _setup(tmp_path)
    await _loop(_text_only_provider()).run()

    events = _events(tmp_path, "iteration")
    assert events
    assert all("run_id" not in e for e in events)


@pytest.mark.anyio
async def test_pre_request_cancellation_emits_no_iteration_event(tmp_path):
    """No request was sent, so there is no iteration to describe."""
    _setup(tmp_path)
    await _loop(_text_only_provider(), cancelled=True).run()

    assert _events(tmp_path, "iteration") == []


@pytest.mark.anyio
async def test_mid_stream_cancellation_still_emits_an_iteration_event(tmp_path):
    """The `finally:` must cover the early returns that happen after the request."""
    _setup(tmp_path)
    await _loop(_tool_then_text_provider("search_codebase"), cancel_at_stop=True).run()

    events = _events(tmp_path, "iteration")
    assert len(events) == 1, "a turn cancelled after the request is still an iteration"
    assert set(events[0]) == ENVELOPE | ITERATION_FIELDS


# --- tool_call -------------------------------------------------------------


@pytest.mark.anyio
async def test_auto_approved_tool_emits_a_tool_call_event(tmp_path):
    """The `_exec_tool_async` path: exec_result is unwrapped to a dict there,
    so the event has to be emitted before the unwrap."""
    _setup(tmp_path)
    await _loop(_tool_then_text_provider("search_codebase", '{"pattern": "x"}'),
                fake_result="hits").run()

    tools = _events(tmp_path, "tool_call")
    assert len(tools) == 1
    e = tools[0]
    assert set(e) == ENVELOPE | TOOL_CALL_FIELDS, "no field outside the frozen set"
    assert e["channel"] == "tool"
    assert e["name"] == "search_codebase"
    assert e["session_id"] == SESSION
    assert e["ok"] is True
    assert e["err_type"] is None
    assert e["args_len"] == len(str({"pattern": "x"}))
    assert isinstance(e["ms"], int)

    iters = _events(tmp_path, "iteration")
    assert len(iters) == 2
    assert any(i["tool_calls"] == 1 for i in iters)


@pytest.mark.anyio
async def test_needs_confirmation_tool_emits_a_tool_call_event(tmp_path):
    """The second execution path: an approved confirmation calls the policy
    directly, so it needs its own emission — one helper, two call sites."""
    _setup(tmp_path)
    # `fetch_web` requires the "http" permission, which {r,w,x} does not grant,
    # so ExecutionPolicy routes it to the confirmation branch.
    await _loop(_tool_then_text_provider("fetch_web",
                                         '{"url": "https://example.com"}'),
                tool_name="fetch_web", fake_result="page").run()

    tools = _events(tmp_path, "tool_call")
    assert len(tools) == 1, "the needs-confirmation branch must emit too"
    e = tools[0]
    assert set(e) == ENVELOPE | TOOL_CALL_FIELDS
    assert e["name"] == "fetch_web"
    assert e["ok"] is True
    assert e["err_type"] is None


@pytest.mark.anyio
async def test_rejected_tool_records_ok_false_and_a_real_err_type(tmp_path):
    """`ok` must be read from ExecutionResult, not from the unwrapped dict.

    `read_file` with a non-string `file_path` clears the loop's own
    required-argument screen (the value is present and not blank) and is then
    refused by ValidationAuthority inside `execute_with_registry` — the case
    `ok`/`err_type` genuinely cover.
    """
    _setup(tmp_path)
    await _loop(_tool_then_text_provider("read_file", '{"file_path": 123}'),
                tool_name="read_file").run()

    events = _events(tmp_path, "tool_call")
    assert len(events) == 1
    assert events[0]["ok"] is False
    assert events[0]["err_type"] == "ValidationError"


# --- agent-shaped correlation ---------------------------------------------


@pytest.mark.anyio
async def test_agent_loop_events_carry_the_inherited_run_id(tmp_path):
    """An agent's loop shares the parent session id and adds its own run id."""
    _setup(tmp_path)
    await _loop(_tool_then_text_provider("search_codebase", '{"pattern": "x"}'),
                run_id=7).run()

    iters = _events(tmp_path, "iteration")
    tools = _events(tmp_path, "tool_call")
    assert iters and tools
    for e in iters:
        assert set(e) == ENVELOPE | ITERATION_FIELDS | {"run_id"}
        assert e["session_id"] == SESSION
        assert e["run_id"] == 7
    for e in tools:
        assert set(e) == ENVELOPE | TOOL_CALL_FIELDS | {"run_id"}
        assert e["run_id"] == 7


# --- agent_run -------------------------------------------------------------


@pytest.mark.anyio
async def test_completed_agent_run_emits_agent_run_with_the_parent_session_id(tmp_path):
    """The event must exist AND carry the id of the session that spawned it."""
    _setup(tmp_path)
    files = agent_files(tmp_path, coder="x")
    registry = AgentRegistry(
        catalog=files,
        parent_config=Config(),
        project_ctx=files.ctx,
        process_manager=MagicMock(),
        permissions={"r"},
        agent_timeout=5,
        session_id=SESSION,
    )
    registry.set_loop(asyncio.get_running_loop())
    with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
        MockRunner.return_value.agent_name = "coder"
        MockRunner.return_value.run = AsyncMock(
            return_value=AgentRunOutcome("done", "ok", None, None)
        )
        run_id = registry.create_run("coder", "write the tests")
        await registry._runs[run_id].done_event.wait()

    assert registry._runs[run_id].status == "done", "must reach a terminal status"

    events = _events(tmp_path, "agent_run")
    assert len(events) == 1
    e = events[0]
    assert set(e) == ENVELOPE | AGENT_RUN_FIELDS, "no field outside the frozen set"
    assert e["channel"] == "agent"
    assert e["session_id"] == SESSION, \
        "an agent's events must tie back to the turn that spawned them"
    assert e["agent"] == "coder"
    assert e["run_id"] == run_id
    assert e["status"] == "done"
    assert isinstance(e["secs"], int)

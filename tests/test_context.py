"""Unit tests for the unified context tool."""

import asyncio
import json
import threading
from unittest.mock import MagicMock

import pytest

from ayder_cli.context.facts import Limits, Stop, Usage
from ayder_cli.core.config import Config, ContextManagerConfigSection
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.default_context_manager import DefaultContextManager
from ayder_cli.core.ollama_context_manager import OllamaContextManager
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.providers.facts_session import FactsSession
from ayder_cli.tools.builtins.context import context
from ayder_cli.tools.registry import create_default_registry
from tests.loops.turn_fakes import ScriptedProvider, chunk, delta, make_loop
from tests.providers.test_facts_session import HeldDriver, _served


@pytest.fixture
def project_ctx(tmp_path):
    return ProjectContext(tmp_path)


def test_dispatcher_rejects_unknown_action(project_ctx):
    result = context(project_ctx=project_ctx, action="nope")
    assert isinstance(result, ToolError)
    assert "unknown action" in str(result).lower()


def test_dispatcher_requires_action(project_ctx):
    result = context(project_ctx=project_ctx, action="")
    assert isinstance(result, ToolError)
    assert result.category == "validation"


def test_save_creates_file_in_context_dir(project_ctx):
    result = context(
        project_ctx=project_ctx,
        action="save",
        name="session",
        content="hello",
    )

    assert isinstance(result, ToolSuccess)
    target = project_ctx.root / ".ayder" / "context" / "session.json"
    assert target.exists()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["content"] == "hello"
    assert saved["name"] == "session"
    assert "saved_at" in saved


def test_save_versions_existing_on_default_overwrite(project_ctx):
    context(project_ctx=project_ctx, action="save", name="s", content="v1")
    context(project_ctx=project_ctx, action="save", name="s", content="v2")

    ctx_dir = project_ctx.root / ".ayder" / "context"
    assert json.loads((ctx_dir / "s.json").read_text(encoding="utf-8"))[
        "content"
    ] == "v2"

    versioned = [
        path for path in ctx_dir.iterdir() if path.name.startswith("s.") and path.name != "s.json"
    ]
    assert len(versioned) == 1
    assert json.loads(versioned[0].read_text(encoding="utf-8"))["content"] == "v1"


def test_save_with_overwrite_true_skips_versioning(project_ctx):
    context(project_ctx=project_ctx, action="save", name="s", content="v1")
    context(
        project_ctx=project_ctx,
        action="save",
        name="s",
        content="v2",
        overwrite=True,
    )

    ctx_dir = project_ctx.root / ".ayder" / "context"
    assert json.loads((ctx_dir / "s.json").read_text(encoding="utf-8"))[
        "content"
    ] == "v2"
    assert [path for path in ctx_dir.iterdir() if path.name != "s.json"] == []


def test_save_missing_name_returns_validation_error(project_ctx):
    result = context(project_ctx=project_ctx, action="save", content="x")
    assert isinstance(result, ToolError)
    assert result.category == "validation"


def test_save_missing_content_returns_validation_error(project_ctx):
    result = context(project_ctx=project_ctx, action="save", name="s")
    assert isinstance(result, ToolError)
    assert result.category == "validation"


@pytest.mark.parametrize(
    "bad_name",
    ["..", "../escape", "a/b", "a\\b", ".hidden", "name with spaces", ""],
)
def test_save_rejects_unsafe_slot_names(project_ctx, bad_name):
    result = context(
        project_ctx=project_ctx,
        action="save",
        name=bad_name,
        content="x",
    )
    assert isinstance(result, ToolError)
    assert result.category == "validation"


def test_save_versioning_handles_rapid_repeat_saves(project_ctx):
    context(project_ctx=project_ctx, action="save", name="s", content="v1")
    context(project_ctx=project_ctx, action="save", name="s", content="v2")
    context(project_ctx=project_ctx, action="save", name="s", content="v3")

    ctx_dir = project_ctx.root / ".ayder" / "context"
    versioned = sorted(path.name for path in ctx_dir.iterdir() if path.name != "s.json")
    assert len(versioned) == 2


def test_load_returns_content_string(project_ctx):
    context(project_ctx=project_ctx, action="save", name="s", content="payload")
    result = context(project_ctx=project_ctx, action="load", name="s")
    assert isinstance(result, ToolSuccess)
    assert str(result) == "payload"


def test_load_missing_name_returns_validation_error(project_ctx):
    result = context(project_ctx=project_ctx, action="load")
    assert isinstance(result, ToolError)
    assert result.category == "validation"


def test_load_rejects_unsafe_slot_names(project_ctx):
    result = context(project_ctx=project_ctx, action="load", name="../escape")
    assert isinstance(result, ToolError)
    assert result.category == "validation"


def test_load_missing_slot_lists_available_in_error(project_ctx):
    context(project_ctx=project_ctx, action="save", name="alpha", content="a")
    context(project_ctx=project_ctx, action="save", name="beta", content="b")

    result = context(project_ctx=project_ctx, action="load", name="gamma")

    assert isinstance(result, ToolError)
    message = str(result)
    assert "gamma" in message
    assert "alpha" in message
    assert "beta" in message


def test_load_missing_slot_no_contexts_error(project_ctx):
    result = context(project_ctx=project_ctx, action="load", name="any")
    assert isinstance(result, ToolError)
    assert "no saved contexts" in str(result).lower()


def test_list_empty_returns_empty_array(project_ctx):
    result = context(project_ctx=project_ctx, action="list")
    assert isinstance(result, ToolSuccess)
    assert json.loads(str(result)) == []


def test_list_returns_current_slots_with_metadata(project_ctx):
    context(project_ctx=project_ctx, action="save", name="alpha", content="a")
    context(project_ctx=project_ctx, action="save", name="beta", content="bb")

    result = context(project_ctx=project_ctx, action="list")
    entries = json.loads(str(result))

    assert sorted(entry["name"] for entry in entries) == ["alpha", "beta"]
    for entry in entries:
        assert "saved_at" in entry
        assert isinstance(entry["size_bytes"], int)


def test_list_excludes_versioned_files(project_ctx):
    context(project_ctx=project_ctx, action="save", name="s", content="v1")
    context(project_ctx=project_ctx, action="save", name="s", content="v2")

    result = context(project_ctx=project_ctx, action="list")
    entries = json.loads(str(result))

    assert len(entries) == 1
    assert entries[0]["name"] == "s"


def test_list_includes_current_slots_with_dots_in_name(project_ctx):
    context(project_ctx=project_ctx, action="save", name="project.v1", content="v1")

    result = context(project_ctx=project_ctx, action="list")
    entries = json.loads(str(result))

    assert [entry["name"] for entry in entries] == ["project.v1"]


def test_list_surfaces_unreadable_slots(project_ctx, loguru_caplog):
    """Corrupt JSON files in .ayder/context/ are surfaced in `list` with an
    `unreadable: True` flag rather than silently dropped."""
    context(project_ctx=project_ctx, action="save", name="good", content="payload")

    ctx_dir = project_ctx.root / ".ayder" / "context"
    # The decoder echoes the offending source text into its own message, so
    # the file body is a real sentinel for the log record.
    (ctx_dir / "broken.json").write_text(
        "{ this is not valid json SLOTCANARY-hunter2", encoding="utf-8"
    )

    result = context(project_ctx=project_ctx, action="list")
    entries = json.loads(str(result))

    by_name = {e["name"]: e for e in entries}
    assert "good" in by_name
    assert "unreadable" not in by_name["good"]
    assert "broken" in by_name
    assert by_name["broken"].get("unreadable") is True

    hits = [r for r in loguru_caplog.records
            if r["message"].startswith("Unreadable context slot at")]
    assert hits, "unreadable-slot record never emitted"
    assert hits[0]["level"].name == "WARNING"
    # The path stays (which file failed is the diagnostic); the decoder's text,
    # which quotes the slot body, does not.
    assert "broken.json" in hits[0]["message"]
    assert hits[0]["message"].endswith("JSONDecodeError")
    assert "SLOTCANARY-hunter2" not in loguru_caplog.text
    assert "hunter2" not in loguru_caplog.text


def test_recovery_snapshot_save_error_logs_metadata_only(project_ctx, loguru_caplog):
    """A failed recovery snapshot logs the error CATEGORY and SIZE only.

    ``ToolError`` is a ``str`` subclass whose body is arbitrary prose built
    from the failure — it can quote paths and message bodies — so the record
    must never interpolate the value itself.
    """
    from unittest.mock import patch

    from ayder_cli.tools.builtins.context import snapshot_conversation_for_clear

    failure = ToolError(
        "could not write snapshot: SNAPSHOTCANARY-hunter2", category="filesystem"
    )
    app = MagicMock()
    app.messages = [{"role": "user", "content": "hello"}]

    with patch("ayder_cli.tools.builtins.context._save", return_value=failure):
        assert snapshot_conversation_for_clear(project_ctx, app) is None

    hits = [r for r in loguru_caplog.records
            if r["message"].startswith("Recovery snapshot save returned error:")]
    assert hits, "recovery-snapshot record never emitted"
    assert hits[0]["level"].name == "WARNING"
    assert hits[0]["message"] == (
        "Recovery snapshot save returned error: "
        f"category=filesystem chars={len(failure)}"
    )
    assert "SNAPSHOTCANARY-hunter2" not in loguru_caplog.text
    assert "hunter2" not in loguru_caplog.text


def test_stats_returns_token_and_cache_fields(project_ctx):
    from ayder_cli.core.context_manager import ContextStats

    fake_mgr = MagicMock()
    fake_mgr.get_stats.return_value = ContextStats(
        total_tokens=1000,
        available_tokens=9000,
        utilization_percent=10.0,
        message_count=5,
        compaction_count=0,
        messages_compacted=0,
    )
    fake_mgr._cache_monitor.last_status = MagicMock(state="hot", hit_ratio=0.87)

    result = context(project_ctx=project_ctx, action="stats", context_manager=fake_mgr)
    payload = json.loads(str(result))

    assert payload["total_tokens"] == 1000
    assert payload["available_tokens"] == 9000
    assert payload["cache_state"] == "hot"
    assert payload["cache_hit_ratio"] == 0.87
    assert payload["saved_contexts_count"] == 0


def test_stats_cache_na_when_monitor_absent(project_ctx):
    from ayder_cli.core.context_manager import ContextStats

    fake_mgr = MagicMock(spec=["get_stats"])
    fake_mgr.get_stats.return_value = ContextStats(
        total_tokens=100,
        available_tokens=900,
        utilization_percent=10.0,
        message_count=1,
        compaction_count=0,
        messages_compacted=0,
    )

    result = context(project_ctx=project_ctx, action="stats", context_manager=fake_mgr)
    payload = json.loads(str(result))

    assert payload["cache_state"] == "n/a"
    assert payload["cache_hit_ratio"] is None


def test_stats_counts_saved_contexts(project_ctx):
    from ayder_cli.core.context_manager import ContextStats

    context(project_ctx=project_ctx, action="save", name="a", content="x")
    context(project_ctx=project_ctx, action="save", name="b", content="y")
    fake_mgr = MagicMock(spec=["get_stats"])
    fake_mgr.get_stats.return_value = ContextStats()

    result = context(project_ctx=project_ctx, action="stats", context_manager=fake_mgr)
    payload = json.loads(str(result))

    assert payload["saved_contexts_count"] == 2


def test_stats_no_context_manager_returns_error(project_ctx):
    result = context(project_ctx=project_ctx, action="stats")
    assert isinstance(result, ToolError)
    assert "context_manager" in str(result).lower()


MANAGERS = {
    "default": lambda: DefaultContextManager(
        ContextManagerConfigSection(max_context_tokens=2000), model="m"
    ),
    "ollama": lambda: OllamaContextManager(provisional_context_length=2000, model="m"),
}
both_managers = pytest.mark.parametrize("manager", list(MANAGERS))


def _legacy(manager, saved: int) -> dict:
    """The nine figures the statistics had before the facts, read from their sources."""
    stats = manager.get_stats()
    monitor = getattr(manager, "_cache_monitor", None)
    status = monitor.last_status if monitor is not None else None
    return {
        "total_tokens": stats.total_tokens,
        "available_tokens": stats.available_tokens,
        "utilization_percent": stats.utilization_percent,
        "message_count": stats.message_count,
        "compaction_count": stats.compaction_count,
        "messages_compacted": stats.messages_compacted,
        "cache_state": status.state if status else "n/a",
        "cache_hit_ratio": status.hit_ratio if status else None,
        "saved_contexts_count": saved,
    }


def _figures(prompt=None, cached=None, completion=None, reasoning=None, stop=None) -> dict:
    return {"prompt_tokens": prompt, "cached_tokens": cached, "completion_tokens": completion,
            "reasoning_tokens": reasoning, "stop": stop}


class ServedModel(ScriptedProvider):
    async def limits(self, model):
        return Limits(32768, None, 4096, {"window": "context_window", "max_output": "max_output_tokens"})


@pytest.mark.asyncio
@both_managers
async def test_stats_reads_one_reply_and_limits(project_ctx, manager):
    """Baseline regression: the statistics know neither the last reply nor the served limits.

    In a real turn the model asks for them after each of three replies: with figures, with zeros
    and with none. The older mapping, which the manager reads, has other figures on purpose."""
    budget = MANAGERS[manager]()
    registry = create_default_registry(project_ctx, context_manager=budget)
    context(project_ctx=project_ctx, action="save", name="kept", content="x")

    def asks(facts):
        reply = chunk(usage={"prompt_tokens": 500, "completion_tokens": 7, "total_tokens": 507},
                      calls=[delta("c1", "context", '{"action": "stats"}')])
        reply.facts = facts
        return [reply]

    provider = ServedModel(
        asks(Usage(14975, 120, 30, 9000, Stop.TOOL_CALLS)),
        asks(Usage(0, 0, 0, 0, Stop.OUTPUT_CAP)),
        asks(None),
        [chunk("done")],
    )
    loop = make_loop(provider, registry=registry, context=budget, model="m")
    async with loop.session_facts(Config(driver="openai", model="m")):
        await loop.facts.wait(loop.facts.snapshot.epoch)
        await loop.run()
        now = json.loads(str(registry.execute("context", {"action": "stats"})))

    # The third identical call in a row has the loop's note after its result.
    answers = [json.JSONDecoder().raw_decode(m["content"])[0]
               for m in loop.messages if m["role"] == "tool"]
    assert [answer.get("last_reply") for answer in answers] == [
        _figures(14975, 9000, 120, 30, "tool_calls"), _figures(0, 0, 0, 0, "output_cap"), _figures(),
    ]
    assert [answer["limits"] for answer in answers] == [{
        "window": 32768, "max_input": None, "max_output": 4096,
        "source": {"window": "context_window", "max_output": "max_output_tokens"},
    }] * 3
    assert {key: now[key] for key in _legacy(budget, 1)} == _legacy(budget, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change, window", [("switch", 8192), ("answer", None)])
async def test_stats_thread_sees_coherent_snapshot(project_ctx, change, window):
    """Baseline regression: no facts at all. The worker thread has read them when the model is
    switched, or when its lookup answers: the statistics are of one moment, the one they read."""
    driver = HeldDriver(stubborn=False)
    session = FactsSession(driver, "m")
    session.start()
    lookup = await driver.entered.get()
    if change == "switch":
        await lookup.release(_served(8192))
        await session.wait(1)
    session.record_reply(1, Usage(900, 20, None, 300, Stop.END))
    running, read, go_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()

    def reader():
        snapshot = session.snapshot
        running.call_soon_threadsafe(read.set)
        go_on.wait()
        return snapshot

    registry = create_default_registry(project_ctx, context_manager=MANAGERS["default"]())
    registry.read_facts = reader
    stats = asyncio.create_task(asyncio.to_thread(registry.execute, "context", {"action": "stats"}))
    reading = asyncio.create_task(read.wait())
    await asyncio.wait({stats, reading}, return_when=asyncio.FIRST_COMPLETED)
    if change == "switch":
        session.switch(driver, "n")
    else:
        await lookup.release(_served(8192))
        await session.wait(1)
    go_on.set()
    payload = json.loads(str(await stats))
    reading.cancel()
    await session.aclose()

    assert payload.get("last_reply") == _figures(900, 300, 20, None, "end")
    assert payload["limits"]["window"] == window


def test_a_model_cannot_supply_the_facts(project_ctx):
    """New interface. The reader is the harness's: the model's value for it is never used, and the
    hint about valid arguments does not name it."""
    registry = create_default_registry(project_ctx, context_manager=MANAGERS["default"]())

    answer = registry.execute("context", {"action": "stats", "read_facts": "mine"})
    assert isinstance(answer, ToolSuccess), answer
    assert json.loads(answer)["last_reply"] is None
    refused = registry.execute("context", {"action": "stats", "verbose": True})
    assert refused.category == "validation" and "read_facts" not in refused


@both_managers
def test_legacy_stats_values_survive(project_ctx, manager):
    """Preservation: the nine figures of 2.6.0, after timings and a history over the budget."""
    budget = MANAGERS[manager]()
    history = [{"role": "system", "content": "s"}]
    for turn in range(30):
        history += [{"role": "user", "content": f"q{turn} " + "word " * 60},
                    {"role": "assistant", "content": f"a{turn} " + "word " * 60}]
    for prompt, nanoseconds in ((1900, 19_000_000), (900, 90_000)):
        budget.prepare_messages(history)
        budget.update_from_response({"prompt_tokens": prompt, "completion_tokens": 5,
                                     "prompt_eval_ns": nanoseconds, "eval_ns": 1})
        history = [*history, {"role": "user", "content": "more"}]
    context(project_ctx=project_ctx, action="save", name="one", content="x")
    context(project_ctx=project_ctx, action="save", name="two", content="x")

    payload = json.loads(str(context(project_ctx=project_ctx, action="stats", context_manager=budget)))

    expected = _legacy(budget, 2)
    assert {key: payload[key] for key in expected} == expected
    seen = (payload["available_tokens"], payload["messages_compacted"], payload["cache_state"])
    assert seen == ((0, 0, "n/a") if manager == "default" else (1100, 30, "hot"))


def test_clear_creates_auto_compact_slot(project_ctx):
    fake_app = MagicMock(_agent_registry=None)
    fake_app._pending_compact = None
    fake_app.messages = [{"role": "user", "content": "x"}]

    result = context(
        project_ctx=project_ctx,
        action="clear",
        content="summary text",
        app=fake_app,
    )

    assert isinstance(result, ToolSuccess)
    slots = list((project_ctx.root / ".ayder" / "context").glob("auto-compact-*.json"))
    assert len(slots) == 1
    payload = json.loads(slots[0].read_text(encoding="utf-8"))
    assert payload["content"] == "summary text"


def test_clear_sets_pending_compact_on_app(project_ctx):
    fake_app = MagicMock(_agent_registry=None)
    fake_app._pending_compact = None
    fake_app.messages = [{"role": "user", "content": "x"}] * 5

    result = context(
        project_ctx=project_ctx,
        action="clear",
        content="summary",
        keep_last_n=2,
        app=fake_app,
    )

    assert isinstance(result, ToolSuccess)
    assert fake_app._pending_compact["keep_last_n"] == 2
    assert fake_app._pending_compact["summary_content"] == "summary"
    assert fake_app._pending_compact["summary_name"].startswith("auto-compact-")


def test_clear_uses_explicit_name_when_provided(project_ctx):
    fake_app = MagicMock(_agent_registry=None, _pending_compact=None, messages=[])

    context(
        project_ctx=project_ctx,
        action="clear",
        name="my-checkpoint",
        content="summary",
        app=fake_app,
    )

    assert (project_ctx.root / ".ayder" / "context" / "my-checkpoint.json").exists()


def test_clear_requires_content(project_ctx):
    fake_app = MagicMock()
    fake_app._pending_compact = None

    result = context(project_ctx=project_ctx, action="clear", app=fake_app)

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    # No side effects: pending_compact stays unset, no slot was written.
    assert fake_app._pending_compact is None
    ctx_dir = project_ctx.root / ".ayder" / "context"
    assert not ctx_dir.exists() or not any(ctx_dir.iterdir())


def test_clear_requires_app(project_ctx):
    result = context(project_ctx=project_ctx, action="clear", content="summary")
    assert isinstance(result, ToolError)
    assert "tui session" in str(result).lower() or "app" in str(result).lower()
    # No side effects: no slot file was written even though content was supplied.
    ctx_dir = project_ctx.root / ".ayder" / "context"
    assert not ctx_dir.exists() or not any(ctx_dir.iterdir())


def test_clear_writes_recovery_snapshot_with_live_messages(project_ctx):
    """`context(action='clear')` must auto-save the conversation to
    `latest-context-before-clear` BEFORE the deferred wipe so recovery is
    possible without relying on the summary content alone."""
    fake_app = MagicMock(_agent_registry=None)
    fake_app._pending_compact = None
    fake_app.messages = [
        {"role": "system", "content": "You are Claude"},
        {"role": "user", "content": "do the smoke test"},
        {"role": "assistant", "content": "ok starting"},
    ]

    result = context(
        project_ctx=project_ctx,
        action="clear",
        content="LLM-supplied summary",
        app=fake_app,
    )
    assert isinstance(result, ToolSuccess)
    payload = json.loads(str(result))
    assert payload["recovery_slot"] == "latest-context-before-clear"

    recovery_path = project_ctx.root / ".ayder" / "context" / "latest-context-before-clear.json"
    assert recovery_path.exists()
    saved = json.loads(recovery_path.read_text())["content"]
    snapshot = json.loads(saved)
    assert snapshot["message_count"] == 3
    roles = [m["role"] for m in snapshot["messages"]]
    assert roles == ["system", "user", "assistant"]
    assert "do the smoke test" in snapshot["messages"][1]["content"]


def test_clear_recovery_snapshot_overwrites_previous(project_ctx):
    """A second clear must overwrite the recovery slot, not version it."""
    fake_app = MagicMock(_agent_registry=None)
    fake_app._pending_compact = None
    fake_app.messages = [{"role": "user", "content": "first"}]

    context(project_ctx=project_ctx, action="clear", content="s1", app=fake_app)

    fake_app.messages = [{"role": "user", "content": "second"}]
    context(project_ctx=project_ctx, action="clear", content="s2", app=fake_app)

    ctx_dir = project_ctx.root / ".ayder" / "context"
    # Exactly ONE recovery file — no versioned predecessor for the recovery slot.
    matches = list(ctx_dir.glob("latest-context-before-clear*"))
    assert len(matches) == 1
    snapshot = json.loads(json.loads(matches[0].read_text())["content"])
    assert snapshot["messages"][-1]["content"] == "second"


def test_clear_returns_projected_counts(project_ctx):
    fake_app = MagicMock(_agent_registry=None)
    fake_app._pending_compact = None
    fake_app.messages = [{"role": "user", "content": "x"}] * 10

    result = context(
        project_ctx=project_ctx,
        action="clear",
        content="summary",
        keep_last_n=3,
        app=fake_app,
    )
    payload = json.loads(str(result))

    assert payload["messages_before"] == 10
    assert payload["kept_last_n"] == 3
    assert payload["saved_as"].startswith("auto-compact-")


def test_context_tool_is_registered():
    from ayder_cli.tools.definition import TOOL_DEFINITIONS

    names = [tool_def.name for tool_def in TOOL_DEFINITIONS]
    assert "context" in names
    assert "save_memory" not in names
    assert "load_memory" not in names
    assert "save_context_memory" not in names
    assert "load_context_memory" not in names


def test_context_tool_schema_has_all_actions():
    from ayder_cli.tools.definition import TOOL_DEFINITIONS

    tool_def = next(tool_def for tool_def in TOOL_DEFINITIONS if tool_def.name == "context")
    action_schema = tool_def.parameters["properties"]["action"]
    assert set(action_schema["enum"]) == {"save", "load", "list", "stats", "clear"}
    assert tool_def.parameters["required"] == ["action"]


def test_context_tool_executes_via_registry(tmp_path):
    from ayder_cli.tools.registry import create_default_registry

    project_ctx = ProjectContext(tmp_path)
    registry = create_default_registry(project_ctx)

    result = registry.execute(
        "context",
        {"action": "save", "name": "test", "content": "hello"},
    )

    assert isinstance(result, ToolSuccess)
    assert (tmp_path / ".ayder" / "context" / "test.json").exists()

"""Unit tests for the unified context tool."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager

import pytest

from ayder_cli.context.budget import Budget
from ayder_cli.context.facts import UNKNOWN_LIMITS, Limits, Stop, Usage
from ayder_cli.core.config import Config
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import SuppliedSummary, ToolError, ToolSuccess
from ayder_cli.tools.builtins.context import (
    RECOVERY_SLOT_NAME,
    context,
    snapshot_conversation_for_clear,
)
from ayder_cli.tools.registry import create_default_registry
from tests.conversations import conversation, history
from tests.loops.turn_fakes import LimitedProvider, ScriptedProvider, chunk, delta, make_loop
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

    failure = ToolError(
        "could not write snapshot: SNAPSHOTCANARY-hunter2", category="filesystem"
    )
    messages = [{"role": "user", "content": "hello"}]

    with patch("ayder_cli.tools.builtins.context._save", return_value=failure):
        assert snapshot_conversation_for_clear(project_ctx, messages) is None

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


def test_stats_returns_message_count_without_a_model_reply(project_ctx):
    owner = conversation([{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])

    result = context(
        project_ctx=project_ctx, action="stats",
        read_facts=lambda: Budget(owner, len).reading(None, UNKNOWN_LIMITS),
    )

    assert json.loads(str(result)) == {
        "message_count": 1, "saved_contexts_count": 0, "last_reply": None,
        "limits": {"window": None, "max_input": None, "max_output": None, "source": {}},
        "reply_room": {"tokens": None, "source": None}, "compactions": 0, "last_summary": None,
    }


def test_stats_counts_saved_contexts(project_ctx):
    context(project_ctx=project_ctx, action="save", name="a", content="x")
    context(project_ctx=project_ctx, action="save", name="b", content="y")

    result = context(project_ctx=project_ctx, action="stats")
    payload = json.loads(str(result))

    assert payload["saved_contexts_count"] == 2


def _figures(prompt=None, cached=None, completion=None, reasoning=None, stop=None) -> dict:
    return {"prompt_tokens": prompt, "cached_tokens": cached, "completion_tokens": completion,
            "reasoning_tokens": reasoning, "stop": stop}


class ServedModel(ScriptedProvider):
    async def limits(self, model):
        return Limits(32768, None, 4096, {"window": "context_window", "max_output": "max_output_tokens"})


@pytest.mark.asyncio
async def test_stats_reads_one_reply_and_limits(project_ctx):
    """Baseline regression: the statistics know neither the last reply nor the served limits.

    In a real turn the model asks for them after each of three replies: with figures, with zeros
    and with none. The older mapping has other figures on purpose."""
    registry = create_default_registry(project_ctx)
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
    loop = make_loop(provider, registry=registry, model="m")
    async with loop.session_facts(Config(driver="openai", model="m")):
        await loop.facts.wait(loop.facts.snapshot.epoch)
        await loop.run()
        now = json.loads(str(registry.execute("context", {"action": "stats"})))

    # The third identical call in a row has the loop's note after its result.
    answers = [json.JSONDecoder().raw_decode(m["content"])[0]
               for m in history(loop) if m["role"] == "tool"]
    assert [answer.get("last_reply") for answer in answers] == [
        _figures(14975, 9000, 120, 30, "tool_calls"), _figures(0, 0, 0, 0, "output_cap"), _figures(),
    ]
    assert [answer["limits"] for answer in answers] == [{
        "window": 32768, "max_input": None, "max_output": 4096,
        "source": {"window": "context_window", "max_output": "max_output_tokens"},
    }] * 3
    # The request and each reply with the result of its call.
    assert [answer["message_count"] for answer in answers] == [2, 4, 6]
    assert (now["message_count"], now["saved_contexts_count"]) == (8, 1)


@asynccontextmanager
async def _held_stats(registry):
    """Statistics in a worker thread, which has read the facts and goes on after the block."""
    running, read, go_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
    facts = registry.read_facts

    def reader():
        now = facts()
        running.call_soon_threadsafe(read.set)
        go_on.wait()
        return now

    registry.read_facts = reader
    stats = asyncio.create_task(asyncio.to_thread(registry.execute, "context", {"action": "stats"}))
    reading = asyncio.create_task(read.wait())
    try:
        await asyncio.wait({stats, reading}, return_when=asyncio.FIRST_COMPLETED)
        yield stats
    finally:
        registry.read_facts = facts
        go_on.set()
        reading.cancel()


@pytest.mark.asyncio
async def test_stats_snapshot_during_replacement(project_ctx):
    """Baseline regression: the statistics have the reply of one moment and the messages of a later
    one. The worker has read when the conversation is compacted and answered anew."""
    registry = create_default_registry(project_ctx)
    provider = LimitedProvider(
        [chunk("Sorted. " + "s" * 400)], [chunk("Done.")],
        limits=Limits(32768, None, None, {"window": "model list"}),
    )
    loop = make_loop(provider, registry=registry, model="m")
    async with loop.session_facts(Config(driver="openai", model="m")):
        await loop.facts.wait(loop.facts.snapshot.epoch)
        await loop.run()
        async with _held_stats(registry) as held:
            await loop.context.compact()
            loop.conversation.ask("And now?")
            await loop.run()
        then = json.loads(str(await held))
        now = json.loads(str(registry.execute("context", {"action": "stats"})))

    first, summary, second = provider.sizes
    assert (then["message_count"], then["last_reply"]["prompt_tokens"]) == (2, first)
    assert (now["message_count"], now["last_reply"]["prompt_tokens"]) == (4, second)
    assert [(stats["compactions"], stats["last_summary"]) for stats in (then, now)] == [
        (0, None), (1, {"prompt_tokens": summary, "cached_tokens": None}),
    ]
    for stats in (then, now):
        assert stats["limits"]["window"] == 32768
        assert stats["reply_room"] == {
            "tokens": provider.REPLY, "source": "longest reply since the last compaction"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change, window", [("switch", 8192), ("answer", None)])
async def test_stats_thread_sees_coherent_snapshot(project_ctx, change, window):
    """Baseline regression: no facts at all. The worker thread has read them when the model is
    switched, or when its lookup answers: the statistics are of one moment, the one they read."""
    driver, registry = HeldDriver(stubborn=False), create_default_registry(project_ctx)
    loop = make_loop(driver, registry=registry, model="m")
    session, profile = loop.facts, Config(driver="openai", model="m")
    loop.start_facts(profile)
    lookup, epoch = await driver.entered.get(), session.snapshot.epoch
    if change == "switch":
        await lookup.release(_served(8192))
        await session.wait(epoch)
    session.record_reply(epoch, Usage(900, 20, None, 300, Stop.END))
    async with _held_stats(registry) as stats:
        if change == "switch":
            loop.switch_facts(profile)
        else:
            await lookup.release(_served(8192))
            await session.wait(epoch)
    payload = json.loads(str(await stats))
    await session.aclose()

    assert payload.get("last_reply") == _figures(900, 300, 20, None, "end")
    assert payload["limits"]["window"] == window


def test_a_model_cannot_supply_the_facts(project_ctx):
    """New interface. The reader is the harness's: the model's value for it is never used, and the
    hint about valid arguments does not name it."""
    registry = create_default_registry(project_ctx)

    for reader in ("read_facts", "read_conversation"):
        answer = registry.execute("context", {"action": "stats", reader: "mine"})
        assert isinstance(answer, ToolSuccess), answer
        assert (json.loads(answer)["last_reply"], json.loads(answer)["message_count"]) == (None, 0)
    refused = registry.execute("context", {"action": "stats", "verbose": True})
    assert refused.category == "validation"
    assert "read_facts" not in refused and "read_conversation" not in refused


def _clear(project_ctx, *messages, **arguments):
    """The tool's answer while a conversation of these messages runs."""
    owner = conversation(list(messages))
    return context(
        project_ctx=project_ctx, action="clear", read_conversation=lambda: owner.snapshot, **arguments
    )


ASKED = {"role": "user", "content": "x"}


def test_clear_creates_auto_compact_slot(project_ctx):
    result = _clear(project_ctx, ASKED, content="summary text")

    assert isinstance(result, ToolSuccess)
    slots = list((project_ctx.root / ".ayder" / "context").glob("auto-compact-*.json"))
    assert len(slots) == 1
    payload = json.loads(slots[0].read_text(encoding="utf-8"))
    assert payload["content"] == "summary text"


def test_clear_hands_in_the_summary(project_ctx):
    """New interface: what the loop folds with once the batch has every result."""
    result = _clear(project_ctx, *[ASKED] * 5, content="summary", keep_last_n=2)

    assert isinstance(result, SuppliedSummary)
    assert (result.summary, result.keep) == ("summary", 2)
    payload = json.loads(str(result))
    assert (payload["messages_before"], payload["kept_last_n"]) == (5, 2)
    assert payload["saved_as"].startswith("auto-compact-")
    assert payload["recovery_slot"] == RECOVERY_SLOT_NAME


def test_clear_uses_explicit_name_when_provided(project_ctx):
    _clear(project_ctx, name="my-checkpoint", content="summary")

    assert (project_ctx.root / ".ayder" / "context" / "my-checkpoint.json").exists()


def _no_slot_is_written(project_ctx) -> bool:
    folder = project_ctx.root / ".ayder" / "context"
    return not folder.exists() or not any(folder.iterdir())


def test_clear_requires_content(project_ctx):
    result = _clear(project_ctx, ASKED)

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert _no_slot_is_written(project_ctx)


def test_clear_requires_a_running_conversation(project_ctx):
    result = context(project_ctx=project_ctx, action="clear", content="summary")

    assert isinstance(result, ToolError)
    assert "requires a running conversation" in result
    assert _no_slot_is_written(project_ctx)


def _recovered(project_ctx) -> dict:
    # Exactly one recovery file: a later clear leaves no versioned predecessor.
    [path] = (project_ctx.root / ".ayder" / "context").glob(f"{RECOVERY_SLOT_NAME}*")
    return json.loads(json.loads(path.read_text())["content"])


def test_recovery_snapshot_has_the_live_messages(project_ctx):
    """Before a clear the conversation is saved to `latest-context-before-clear`, so recovery does
    not rely on the summary alone."""
    messages = [
        {"role": "system", "content": "You are Claude"},
        {"role": "user", "content": "do the smoke test"},
        {"role": "assistant", "content": "ok starting"},
    ]

    assert snapshot_conversation_for_clear(project_ctx, messages) == RECOVERY_SLOT_NAME

    snapshot = _recovered(project_ctx)
    assert snapshot["message_count"] == 3
    assert snapshot["messages"] == messages


def test_recovery_snapshot_overwrites_the_previous(project_ctx):
    for content in ("first", "second"):
        snapshot_conversation_for_clear(project_ctx, [{"role": "user", "content": content}])

    assert _recovered(project_ctx)["messages"][-1]["content"] == "second"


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

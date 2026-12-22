"""/compact, and a summary the model hands in, in the app (Context 2, step 11, A2, A9, A20, A21, A41).

Every message stays in the conversation: a fold changes what the model is sent. It is a piece of
work in the queue like a turn, so it can be cancelled, and what was queued behind it runs.

Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import json

import pytest

from ayder_cli.prompts import AGENT_RESULTS_UNREAD
from ayder_cli.tools.builtins.context import RECOVERY_SLOT_NAME
from ayder_cli.tui.widgets import ChatView
from tests.agents.test_integration import calls, role
from tests.conversations import history
from tests.loops.turn_fakes import ScriptedProvider, Stall, chunk
from tests.tui.pilot_wait import until
from tests.tui.test_agent_contexts import dispatch, entered, project
from tests.tui.test_agent_visibility import wait_for_child
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit

FIRST = "The first question, " + "with all that belongs to it, " * 5 + "is this?"
SUPPLIED = ("context", {"action": "clear", "content": "THE SUMMARY", "name": "memo"})


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def _lines(app) -> str:
    return "\n".join(str(item["content"]) for item in app.query_one(ChatView).messages)


@pytest.mark.asyncio
async def test_idle_summary_then_prompt(tmp_path, monkeypatch):
    """Baseline regression: /compact replaces the history with a prompt about it, and the summary
    goes through a file."""
    held = Stall()
    main = ScriptedProvider(
        [chunk("The first answer.")], [held, chunk("THE SUMMARY")], [chunk("The second answer.")]
    )
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("unused")]), main)
    async with app.run_test() as pilot:
        await _command(app, pilot, "/compact")
        assert main.calls == 0
        nothing = _lines(app)
        await _submit(app, pilot, FIRST)
        view = history(app)

        app._handle_command("/compact")
        await entered(held)
        await _type_ahead(app, pilot, "The second question?")
        asked = main.requests[1]
        assert (asked[:-1], asked[-1]["role"]) == (view, "user")
        assert history(app) == view
        assert main.schemas[1] == main.schemas[0]
        held.release.set()
        await _settle(app, pilot)

        assert "nothing to compact" in nothing
        system, folded, prompt = main.requests[2]
        assert (system, prompt) == (view[0], {"role": "user", "content": "The second question?"})
        assert "THE SUMMARY" in folded["content"] and FIRST not in folded["content"]
        assert history(app)[: len(view)] == view
        assert "— → — tokens" in _lines(app)
        assert not (env.work / ".ayder/current_memory.md").exists()
        assert main.calls == 3


async def _type(app, pilot, text: str) -> None:
    app.query_one("#chat-input").text = text
    app.query_one("#chat-input").focus()
    await pilot.press("enter")


async def _type_ahead(app, pilot, text: str) -> None:
    """Submit a prompt while something else is running."""
    waiting = app._requests.qsize()
    await _type(app, pilot, text)
    await until(pilot, lambda: app._requests.qsize() > waiting)


@pytest.mark.asyncio
async def test_manual_cancel_keeps_consumer(tmp_path, monkeypatch):
    """Baseline regression: the history is gone while the summary is written."""
    held = Stall()
    main = ScriptedProvider([chunk("The first answer.")], [held], [chunk("The second answer.")])
    _, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("unused")]), main)
    async with app.run_test() as pilot:
        await _submit(app, pilot, FIRST)
        view = history(app)
        app._handle_command("/compact")
        await entered(held)
        assert history(app) == view
        assert (main.requests[1][:-1], len(main.requests[1])) == (view, len(view) + 1)

        await _type_ahead(app, pilot, "The second question?")
        await pilot.press("ctrl+c")
        await _settle(app, pilot)

        prompt = {"role": "user", "content": "The second question?"}
        assert main.requests[2:] == [[*view, prompt]]
        assert "interrupted" in _lines(app) and "The second answer." in _lines(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [False, True], ids=["asked-for", "supplied"])
async def test_busy_agent_delivers_after_fold(tmp_path, monkeypatch, supplied):
    """Baseline regression: neither runs while an agent works. Its result comes after the fold,
    and the model is told of it."""
    held = Stall()
    child = ScriptedProvider([held, chunk("the finding")])
    script = [[calls(SUPPLIED)], [chunk("Folded.")]] if supplied else [[chunk("THE SUMMARY")]]
    main = ScriptedProvider([chunk("Noted.")], *script, [chunk("Collecting.")])
    env, app = project(tmp_path, monkeypatch, child, main)
    role(env.work / ".ayder/agents")
    agents = app._agent_registry
    async with app.run_test() as pilot:
        await _submit(app, pilot, FIRST)
        await dispatch(app)
        await entered(held)
        generation = agents.current_generation
        try:
            if supplied:
                await _submit(app, pilot, "Fold it.")
            else:
                await _command(app, pilot, "/compact")
            assert agents.snapshot()[0]["status"] == "working"
            assert "Context compacted" in _lines(app)
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 1)

        assert agents.current_generation == generation
        assert agents.read_result(1)["result"] == "the finding"
        told = main.requests[-1]
        assert "THE SUMMARY" in told[1]["content"]
        assert told[-1] == {"role": "user", "content": AGENT_RESULTS_UNREAD.format(n=1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["settled", "folder-moved", "cancelled"])
async def test_supplied_clear_in_app(tmp_path, monkeypatch, ending):
    """Baseline regression: the history is rewritten, and a summary whose turn was cancelled
    replaces it in the next one. The confirmation of its sibling holds the batch open here: the
    folder of the slots may lead elsewhere by the time the batch ends."""
    main = ScriptedProvider(
        [chunk("The first answer.")],
        [calls(SUPPLIED, ("bash", {"command": "echo done"}))],
        [chunk("The second answer.")],
        [chunk("The third answer.")],
    )
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("unused")]), main)
    contexts, outside = env.work / ".ayder/context", tmp_path / "outside"
    outside.mkdir()
    async with app.run_test() as pilot:
        await _submit(app, pilot, FIRST)
        await _type_and_wait_for_dialog(app, pilot, "The second question?")
        assert (contexts / "memo.json").is_file()
        if ending == "folder-moved":
            contexts.rename(tmp_path / "earlier")
            contexts.symlink_to(outside)
        if ending == "cancelled":
            app.action_cancel()
        else:
            await pilot.press("y")
        await _settle(app, pilot)
        raw = history(app)
        await _submit(app, pilot, "The third question?")

        assert [m["content"] for m in raw if m["role"] == "user"] == [
            FIRST, "The second question?",
        ]
        [batch] = [m for m in raw if m.get("tool_calls")]
        results = [m["tool_call_id"] for m in raw if m["role"] == "tool"]
        assert results == [call["id"] for call in batch["tool_calls"]]
        assert history(app)[: len(raw)] == raw
        after = main.requests[-1]
        if ending == "cancelled":
            assert after[: len(raw)] == raw and after[-1]["content"] == "The third question?"
            assert "Context compacted" not in _lines(app)
        else:
            assert "THE SUMMARY" in after[1]["content"]
            assert [m["role"] for m in after] == ["system", "user", "assistant", "user"]
        assert list(outside.iterdir()) == []
        slot = contexts / f"{RECOVERY_SLOT_NAME}.json"
        assert slot.is_file() == (ending == "settled")
        if ending == "settled":
            assert FIRST in json.loads(slot.read_text())["content"]


async def _type_and_wait_for_dialog(app, pilot, text: str) -> None:
    await _type(app, pilot, text)
    await until(pilot, lambda: len(app.screen_stack) > 1)

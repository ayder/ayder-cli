"""/context replaces the four context commands (2.5.13 command-output plan, step 2).

`/context stats | list | save <name> | load <name>`; `/context` alone is
stats. `/save-context`, `/load-context`, `/list-contexts` and
`/context-stats` are removed (user, 2026-12-05): typing one names its
`/context` form and runs nothing.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider and
the real ``context`` tool over the temporary project's slots.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.commands import COMMAND_MAP
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core"]))
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([chunk(content="hello back")])
    saved = app.registry.execute(
        "context", {"action": "save", "name": "handoff", "content": "Where we left off."}
    )
    assert not getattr(saved, "is_error", False), saved
    return app


async def _type(app, pilot, text: str) -> list[str]:
    """Type ``text`` and Enter; the painted chat rows after it."""
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = text
    await pilot.press("enter")
    for _ in range(200):
        await pilot.pause()
        if not app.is_turn_running and app._requests.empty():
            break
    for _ in range(5):
        await pilot.pause()
    rows = [strip.text.strip() for strip in app.screen._compositor.render_strips()]
    start = max(i for i, row in enumerate(rows) if row == f"> {text}") + 1
    end = next(i for i in range(start, len(rows)) if rows[i].startswith("━"))
    return [row for row in rows[start:end] if row]


@pytest.mark.anyio
async def test_context_list_shows_the_saved_slots(app):
    """Baseline regression: /context was an unknown command."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, "/context list"))
    assert "Unknown command" not in text
    assert "handoff" in text


@pytest.mark.anyio
async def test_context_load_puts_the_slot_into_the_conversation(app):
    """Baseline regression: /context load <name> did nothing but an error."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, "/context load handoff"))
    assert "Loaded context from slot 'handoff'." in text
    assert any("Where we left off." in str(m.get("content", "")) for m in app.messages)


@pytest.mark.anyio
async def test_context_save_starts_the_summary_turn(app):
    """Baseline regression: /context save <name> did nothing but an error."""
    async with app.run_test(size=(120, 50)) as pilot:
        await _type(app, pilot, "hello")
        text = "\n".join(await _type(app, pilot, "/context save notes"))
    assert "Saving context to slot 'notes'..." in text
    assert any("Summarize the following conversation" in str(m.get("content", ""))
               for m in app.messages)


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["/context", "/context stats"])
async def test_context_alone_or_stats_shows_the_stats(app, command):
    """Baseline regression: /context was an unknown command."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, command))
    assert "Unknown command" not in text
    assert "Saved contexts" in text or "saved_contexts_count" in text


@pytest.mark.anyio
async def test_an_unknown_context_word_answers_the_usage(app):
    """New interface: a word /context does not know shows its usage."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, "/context frob"))
    assert "Usage: /context [stats | list | save <name> | load <name>]" in text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old, new",
    [
        ("/list-contexts", "/context list"),
        ("/context-stats", "/context stats"),
        ("/save-context x", "/context save <name>"),
        ("/load-context handoff", "/context load <name>"),
    ],
)
async def test_a_removed_command_names_its_context_form(app, old, new):
    """Baseline regression: the four commands are removed (user, 2026-12-05)."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, old))
    assert f"Unknown command: {old.split()[0]}. Use {new}." in text
    assert not any("Where we left off." in str(m.get("content", "")) for m in app.messages)


def test_help_lists_context_and_not_the_removed_commands():
    """Baseline regression: /help listed the four commands."""
    removed = {"/save-context", "/load-context", "/list-contexts", "/context-stats"}
    assert "/context" in COMMAND_MAP
    assert not removed & set(COMMAND_MAP)

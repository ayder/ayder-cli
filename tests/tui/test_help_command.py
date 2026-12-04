"""/help lists the slash commands (2.5.13 plan, step 1).

It listed the commands and then the keyboard shortcuts: about 50 rows, so in
a terminal under about 60 rows the chat, pinned to the end, showed only the
shortcuts. The reply is Markdown, so a placeholder such as ``<name>`` was read
as HTML and vanished, and half the descriptions were developer docstrings.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider;
the rows checked are the painted screen, so a lost placeholder fails.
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
    app.chat_loop.llm = ScriptedProvider([chunk(content="unused")])
    return app


async def _help_rows(app, pilot) -> list[str]:
    """Type /help; the painted rows of the reply it posts."""
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = "/help"
    await pilot.press("enter")
    for _ in range(10):
        await pilot.pause()
    rows = [strip.text.strip() for strip in app.screen._compositor.render_strips()]
    start = rows.index("> /help") + 1
    end = next(i for i in range(start, len(rows)) if rows[i].startswith("━"))
    return [row for row in rows[start:end] if row]


@pytest.mark.anyio
async def test_help_shows_placeholders_as_typed(app):
    """Baseline regression: `<name>` was read as HTML and dropped."""
    async with app.run_test(size=(120, 80)) as pilot:
        text = "\n".join(await _help_rows(app, pilot))
    for usage in ("/context [stats | list | save <name> | load <name>]",
                  "/skill <name> [request]", "/rename <name>"):
        assert usage in text


@pytest.mark.anyio
async def test_help_lists_every_command_and_no_shortcuts(app):
    """Baseline regression: the shortcut list (Ctrl+H's job) filled the view."""
    async with app.run_test(size=(120, 80)) as pilot:
        rows = await _help_rows(app, pilot)
    text = "\n".join(rows)
    commands = {row.split()[1] for row in rows if row.startswith("• /")}
    for shortcut in ("Ctrl+Q", "Ctrl+O", "Ctrl+T", "Ctrl+L"):
        assert shortcut not in text
    assert commands == set(COMMAND_MAP) - {"/quota"}  # the test profile is not evren
    assert "Ctrl+H" in text


@pytest.mark.anyio
async def test_help_descriptions_are_not_docstrings(app):
    """Baseline regression: "Handle /model command." and the like."""
    async with app.run_test(size=(120, 80)) as pilot:
        rows = await _help_rows(app, pilot)
    entries = [row for row in rows if row.startswith("• /")]
    assert entries
    assert not [row for row in entries if "— Handle " in row]


def test_every_command_has_help_text():
    """New interface: a command added without help text fails here."""
    from ayder_cli.tui.commands import COMMAND_HELP

    assert set(COMMAND_HELP) == set(COMMAND_MAP)


@pytest.mark.anyio
async def test_a_one_shot_reply_keeps_every_block_when_markdown_mounts_late(
    app, monkeypatch
):
    """Baseline regression: in a real terminal the reply's first draw ran
    before Textual's own Markdown mount handler, whose ``update("")`` then
    cleared it; the redraw parsed from a stale line and kept only the last
    paragraph ("Keyboard shortcuts: Ctrl+H."). Fake of Textual: its mount
    handler is delayed, the order a real terminal produced."""
    import asyncio

    from textual.widgets import Markdown

    original = Markdown._on_mount

    async def late_mount(self, event):
        await asyncio.sleep(0.05)
        await original(self, event)

    monkeypatch.setattr(Markdown, "_on_mount", late_mount)
    async with app.run_test(size=(120, 80)) as pilot:
        rows = await _help_rows_settled(app, pilot)
    assert "Slash commands:" in rows
    assert [row for row in rows if row.startswith("• /")]
    assert "Keyboard shortcuts: Ctrl+H." in rows


async def _help_rows_settled(app, pilot) -> list[str]:
    """As _help_rows, waiting out the delayed mount."""
    import asyncio

    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = "/help"
    await pilot.press("enter")
    for _ in range(5):
        await asyncio.sleep(0.05)
        await pilot.pause()
    rows = [strip.text.strip() for strip in app.screen._compositor.render_strips()]
    start = rows.index("> /help") + 1
    end = next(i for i in range(start, len(rows)) if rows[i].startswith("━"))
    return [row for row in rows[start:end] if row]

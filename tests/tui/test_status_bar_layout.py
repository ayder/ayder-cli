"""A shorter status bar (2.5.13 status-bar plan, step 1).

``<cwd> | <model> <effort> | <permissions> | ctx: … | <session name><badges>  Ctrl+H Help``
(user, 2026-12-05). The old bar (``model:``, ``effort:``, ``mode:``, ``files: 0``,
``skill:``) was cut after ``ctx: — | f`` at 80 columns before any turn.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider;
the row checked is the painted status bar.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tools import plugin_status
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(model="qwen4-max", tool_tags=["core"]))

    def make(**kwargs) -> AyderApp:
        app = AyderApp(model="qwen4-max", provider="test", **kwargs)
        app.chat_loop.llm = ScriptedProvider([chunk(content="unused")])
        return app

    return make


def _status_row(app) -> str:
    rows = [strip.text for strip in app.screen._compositor.render_strips()]
    return next(row for row in reversed(rows) if "ctx:" in row).rstrip()


async def _type(app, pilot, text: str) -> None:
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = text
    await pilot.press("enter")
    for _ in range(100):
        await pilot.pause()
        if not app.is_turn_running and app._requests.empty():
            break
    for _ in range(3):
        await pilot.pause()


@pytest.mark.anyio
async def test_the_bar_fits_80_columns_before_a_turn(make_app):
    """Baseline regression: cut after `ctx: — | f` at 80 columns."""
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        row = _status_row(app)
    assert f"w | qwen4-max default | r | ctx: — | {app.session_name()}" in row
    assert row.endswith("Ctrl+H Help")
    for gone in ("model:", "effort:", "mode:", "files:"):
        assert gone not in row


@pytest.mark.anyio
async def test_effort_follows_the_model_and_permissions_read_rwxhttp(make_app):
    """Baseline regression: `effort: high` and `mode: httprwx`."""
    app = make_app(permissions={"r", "w", "x", "http"})
    async with app.run_test(size=(120, 24)) as pilot:
        await _type(app, pilot, "/effort high")
        row = _status_row(app)
    assert "| qwen4-max high | rwxhttp | ctx:" in row


@pytest.mark.anyio
async def test_rename_shows_the_new_session_name(make_app):
    """New interface: the bar shows the /rename name."""
    app = make_app()
    async with app.run_test(size=(120, 24)) as pilot:
        await _type(app, pilot, "/rename alice")
        row = _status_row(app)
    assert "| ctx: — | alice" in row


@pytest.mark.anyio
async def test_a_plugin_badge_still_shows_and_no_skill_label(make_app, tmp_path, monkeypatch):
    """Preservation: badges follow the session name. Baseline regression: an
    active skill added `| skill: <name>`."""
    skill_dir = tmp_path / "w" / ".ayder" / "skills" / "alpha"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: alpha\ndescription: a\n---\nDo a.\n")
    monkeypatch.setattr(plugin_status, "_status", {"mcp": ("MCP: news", "green")})
    app = make_app()
    async with app.run_test(size=(120, 24)) as pilot:
        await _type(app, pilot, "/skill alpha")
        row = _status_row(app)
    assert f"| {app.session_name()} | MCP: news" in row
    assert "skill" not in row and "alpha" not in row


@pytest.mark.anyio
async def test_a_session_name_shows_as_typed(make_app):
    """Baseline regression (review 2, n1): `fix[auth]` showed as `fix`."""
    app = make_app()
    async with app.run_test(size=(120, 24)) as pilot:
        await _type(app, pilot, "/rename fix[auth]")
        row = _status_row(app)
    assert "| fix[auth]" in row

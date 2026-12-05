"""A full and a minimal status bar; the session name on the separator
(2.5.13 status-bar plan, step 3).

The bar shows its full version when that fits its width whole, else a minimal
one: the last folder only, effort only when not `default`, no hint, the MCP
badge as a count. The session name is the input separator's right-aligned
title. Review 2 (m1): at 80 columns in a real project the bar was cut.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider;
the rows checked are painted.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tools import plugin_status
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import StatusBar, _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    work = tmp_path / "ayder-cli"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(plugin_status, "_status", {})

    def make(model: str = "qwen4-max", **kwargs) -> AyderApp:
        monkeypatch.setattr(app_module, "load_config_for_provider",
                            lambda provider: Config(model=model, tool_tags=["core"]))
        app = AyderApp(model=model, provider="test",
                       permissions={"r", "w", "x", "http"}, **kwargs)
        app.chat_loop.llm = ScriptedProvider([chunk(content="unused")])
        return app

    return make


def _rows(app) -> list[str]:
    return [strip.text.rstrip() for strip in app.screen._compositor.render_strips()]


def _status_row(app) -> str:
    return next(row for row in reversed(_rows(app)) if "ctx:" in row)


def _separator(app) -> str:
    return next(row for row in reversed(_rows(app)) if row.startswith("━"))


async def _settle(pilot) -> None:
    for _ in range(5):
        await pilot.pause()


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
    await _settle(pilot)


def _after_a_turn(app) -> None:
    app.query_one("#status-bar", StatusBar).update_context_usage(599, 262144)


def _mcp(monkeypatch, *servers: str) -> None:
    monkeypatch.setattr(plugin_status, "_status", {"core": ("MCP: " + ", ".join(servers), "green")})


@pytest.mark.anyio
async def test_at_80_columns_the_minimal_bar_shows_whole(make_app, monkeypatch):
    """Baseline regression (review 2, m1): the bar was cut at 80 columns."""
    _mcp(monkeypatch, "news-digest")
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        _after_a_turn(app)
        await _settle(pilot)
        row = _status_row(app)
    assert row.strip() == "…/ayder-cli | qwen4-max | rwxhttp | ctx: 599/262K (0%) | MCP: (1)"


@pytest.mark.anyio
async def test_at_80_columns_the_full_bar_shows_when_it_fits(make_app):
    """Preservation: with the name on the separator, the full bar fits 80."""
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        _after_a_turn(app)
        await _settle(pilot)
        row = _status_row(app)
    assert "| qwen4-max default | rwxhttp | ctx: 599/262K (0%)" in row
    assert row.endswith("Ctrl+H Help")


@pytest.mark.anyio
async def test_a_wide_bar_is_the_full_one(make_app):
    """Preservation: effort `default` and the hint where they fit."""
    app = make_app()
    async with app.run_test(size=(140, 24)) as pilot:
        _after_a_turn(app)
        await _settle(pilot)
        row = _status_row(app)
    assert "ayder-cli | qwen4-max default | rwxhttp | ctx: 599/262K (0%)" in row
    assert not row.lstrip().startswith("…/ayder-cli |")
    assert row.endswith("Ctrl+H Help")


@pytest.mark.anyio
async def test_resizing_switches_the_version(make_app, monkeypatch):
    """New interface: the bar follows its width both ways."""
    _mcp(monkeypatch, "news-digest")
    app = make_app()
    async with app.run_test(size=(140, 24)) as pilot:
        _after_a_turn(app)
        await _settle(pilot)
        await pilot.resize_terminal(80, 24)
        await _settle(pilot)
        narrow = _status_row(app)
        await pilot.resize_terminal(140, 24)
        await _settle(pilot)
        wide = _status_row(app)
    assert "Ctrl+H Help" not in narrow and "qwen4-max |" in narrow and "MCP: (1)" in narrow
    assert wide.endswith("Ctrl+H Help") and "qwen4-max default" in wide and "MCP: news-digest" in wide


@pytest.mark.anyio
async def test_a_long_model_and_mcp_at_124_columns_are_minimal(make_app, monkeypatch):
    """New interface: the MCP badge becomes a count; nothing is cut."""
    _mcp(monkeypatch, "news-digest", "weather", "github-issues")
    app = make_app(model="claude-opus-5-5-20261101")
    async with app.run_test(size=(124, 24)) as pilot:
        app.query_one("#status-bar", StatusBar).refresh_plugin_badges()
        _after_a_turn(app)
        await _settle(pilot)
        row = _status_row(app)
    assert row.strip() == (
        "…/ayder-cli | claude-opus-5-5-20261101 | rwxhttp | ctx: 599/262K (0%) | MCP: (3)"
    )


@pytest.mark.anyio
async def test_the_session_name_is_on_the_separator(make_app):
    """New interface: right-aligned in the input separator, as typed."""
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert _separator(app).endswith(f" {app.session_name()} ━")
        assert app.session_name() not in _status_row(app)
        await _type(app, pilot, "/rename fix[auth]")
        assert _separator(app).endswith(" fix[auth] ━")


@pytest.mark.anyio
async def test_effort_shows_in_both_versions(make_app, monkeypatch):
    """Preservation: a set effort follows the model."""
    _mcp(monkeypatch, "news-digest")
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _type(app, pilot, "/effort high")
        narrow = _status_row(app)
        await pilot.resize_terminal(140, 24)
        await _settle(pilot)
        wide = _status_row(app)
    assert "| qwen4-max high |" in narrow and "| qwen4-max high |" in wide

"""The TUI shows available plugin updates after it mounts (spec Part 2).

Layer: tui, the real AyderApp under ``run_test()``; the check reads fixture
plugins whose sources are local folders, so nothing reaches the network.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tools import plugin_manager, plugin_updates
from ayder_cli.tools.plugin_updates import PluginUpdate
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import ChatView, _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.tools.plugin_fixtures import record_install, write_plugin

NOTICE = "Plugin updates available: "


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    plugins = tmp_path / "global"
    plugins.mkdir()
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", plugins)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core", "metadata"]))

    def make(latest: str | None = None) -> AyderApp:
        if latest is not None:
            source = write_plugin(tmp_path / "src", "demo", tags=("demo",), version=latest)
            record_install(plugins, "demo", version="1.0.0", source=str(source))
        app = AyderApp(model="test", provider="test")
        app.chat_loop.llm = ScriptedProvider([chunk(content="ok")])
        return app

    return make


def _notices(app) -> list[str]:
    chat = app.query_one("#chat-view", ChatView)
    return [m["content"] for m in chat.messages if str(m["content"]).startswith(NOTICE)]


async def _until(pilot, condition) -> None:
    for _ in range(200):
        if condition():
            return
        await pilot.pause(0.01)


@pytest.mark.anyio
async def test_a_newer_plugin_is_announced_after_mount(make_app):
    app = make_app(latest="1.1.0")

    async with app.run_test() as pilot:
        await _until(pilot, lambda: _notices(app))
        notices = _notices(app)

    assert notices == [
        "Plugin updates available: demo 1.0.0 → 1.1.0. "
        "Run `ayder plugin update demo` (or `ayder plugin update` for all)."
    ]


@pytest.mark.anyio
async def test_startup_does_not_wait_for_the_check(make_app, monkeypatch):
    release = threading.Event()

    def slow_check(project_path, now, fetch=None):
        release.wait(5)
        return [PluginUpdate("demo", "1.0.0", "1.1.0", "global")]

    monkeypatch.setattr(plugin_updates, "check_plugin_updates", slow_check)
    app = make_app()

    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.focused, _SubmitTextArea)
        assert _notices(app) == []
        release.set()
        await _until(pilot, lambda: _notices(app))
        notices = _notices(app)

    assert len(notices) == 1


@pytest.mark.anyio
async def test_nothing_is_shown_without_updates(make_app):
    app = make_app(latest="1.0.0")

    async with app.run_test() as pilot:
        for _ in range(20):
            await pilot.pause(0.01)
        assert _notices(app) == []


def test_a_one_shot_run_does_not_check():
    from tests.test_cli_exit_codes import _exit_code
    from tests.loops.test_chat_loop_guards import _Provider

    with patch.object(plugin_updates, "check_plugin_updates") as check:
        _exit_code(_Provider({"content": "done"}))

    check.assert_not_called()

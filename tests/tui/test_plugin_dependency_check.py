"""Startup warns when a loaded plugin's declared dependencies are missing (tier 2, item 4).

install-plugin puts a plugin's [dependencies] into ayder's environment, but
the uv tool receipt doesn't record them, so a reinstall of ayder drops them.
A plugin that imports its dependency lazily still loads, and its tools fail
only when called. At TUI startup ayder now checks each loaded plugin's
declared dependencies and shows one message naming what is missing, with the
fixes. Nothing is installed.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider
and the plugin update check stubbed, so the test stays offline. The
internal-contract tests call the check directly.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import ChatView
from tests.loops.turn_fakes import ScriptedProvider

ABSENT = "ayder-test-absent-dist"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def shown(monkeypatch):
    """The chat's system messages, recorded as they are added."""
    messages: list[str] = []
    original = ChatView.add_system_message

    def record(self, text, *args, **kwargs):
        messages.append(str(text))
        return original(self, text, *args, **kwargs)

    monkeypatch.setattr(ChatView, "add_system_message", record)
    return messages


def _app(monkeypatch, tmp_path) -> AyderApp:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core", "lazy"]))

    async def no_update_check(self):
        return None

    monkeypatch.setattr(AyderApp, "_announce_plugin_updates", no_update_check)
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([])
    return app


async def _wait_for(pilot, predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await pilot.pause(0.01)


@pytest.mark.anyio
async def test_a_missing_dependency_is_named_at_startup(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={ABSENT: ">=1"}))
    app = _app(monkeypatch, tmp_path)

    async with app.run_test() as pilot:
        await _wait_for(pilot, lambda: any(ABSENT in m for m in shown))

    matches = [m for m in shown if ABSENT in m]
    assert len(matches) == 1, shown
    message = matches[0]
    assert "- lazy: ayder-test-absent-dist>=1 (not installed)" in message
    assert "ayder install-plugin" in message and "--with" in message


@pytest.mark.anyio
async def test_satisfied_dependencies_show_nothing(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={"pytest": ">=1"}))
    app = _app(monkeypatch, tmp_path)

    async with app.run_test() as pilot:
        for _ in range(20):
            await pilot.pause(0.01)

    assert not [m for m in shown if "Plugin dependencies" in m]


def test_an_installed_version_outside_the_range_is_reported(install_global_plugins):
    """Internal contract."""
    from importlib.metadata import version

    from ayder_cli.tools.plugin_manager import missing_dependencies

    plugins = install_global_plugins(
        dict(name="old", dependencies={"pytest": "<1", "pluggy": ">=0"})
    )
    problems = missing_dependencies(plugins)
    assert [(p.plugin, p.requirement, p.found) for p in problems] == [
        ("old", "pytest<1", f"installed {version('pytest')}")
    ]


def test_an_unreadable_requirement_is_reported_not_raised(install_global_plugins):
    """Internal contract."""
    from ayder_cli.tools.plugin_manager import missing_dependencies

    plugins = install_global_plugins(dict(name="odd", dependencies={"pytest": "not a spec"}))
    problems = missing_dependencies(plugins)
    assert [(p.plugin, p.found) for p in problems] == [("odd", "unreadable requirement")]

"""Startup warns when a loaded plugin's declared dependencies are missing (tier 2, item 4).

`ayder plugin install` puts a plugin's [dependencies] into ayder's environment, but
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

import shlex

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import ChatView
from tests.loops.turn_fakes import ScriptedProvider
from tests.tools.plugin_fixtures import record_install, write_plugin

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
    assert "`ayder plugin install <source> --force`" in message
    assert '--with "ayder-test-absent-dist>=1"' in message


async def _startup_message(monkeypatch, tmp_path, shown) -> str:
    """The one dependency message a real AyderApp shows at startup."""
    app = _app(monkeypatch, tmp_path)
    async with app.run_test() as pilot:
        await _wait_for(pilot, lambda: any(ABSENT in m for m in shown))
    matches = [m for m in shown if ABSENT in m]
    assert len(matches) == 1, shown
    return matches[0]


GITHUB_SOURCE = "https://github.com/ayder/ayder-plugins/tree/lazy-v1.0.0/lazy"


@pytest.mark.anyio
async def test_a_global_plugin_fix_names_its_recorded_source(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    """Baseline regression: the fix line said `<source>` although plugins.json
    records where the plugin came from."""
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={ABSENT: ">=1"}))
    record_install(tmp_path / "global-plugins", "lazy", version="1.0.0",
                   source=GITHUB_SOURCE, source_type="github")

    message = await _startup_message(monkeypatch, tmp_path, shown)

    assert f"`ayder plugin install {GITHUB_SOURCE} --force`" in message
    assert '--with "ayder-test-absent-dist>=1"' in message
    assert "<source>" not in message


@pytest.mark.anyio
async def test_a_project_plugin_fix_names_its_source_project_and_folder(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    """Baseline regression: a project plugin got the global placeholder command.
    Its fix reinstalls with --project, from the project folder, and quotes a
    local source with a space in it."""
    install_global_plugins()  # no global plugins: the real ~/.ayder is not read
    project_plugins = tmp_path / ".ayder" / "plugins"
    write_plugin(project_plugins, "plocal", tags=("lazy",), dependencies={ABSENT: ">=1"})
    source = tmp_path / "my plugins" / "plocal"
    record_install(project_plugins, "plocal", version="1.0.0", source=str(source))

    message = await _startup_message(monkeypatch, tmp_path, shown)

    assert "- plocal: ayder-test-absent-dist>=1 (not installed)" in message
    assert f"`ayder plugin install {shlex.quote(str(source))} --force --project`" in message
    assert f"run in {shlex.quote(str(tmp_path))}" in message
    assert '--with "ayder-test-absent-dist>=1"' in message


@pytest.mark.anyio
async def test_each_plugin_gets_its_own_fix_line(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    """Baseline regression: two plugins shared one placeholder fix line."""
    install_global_plugins(
        dict(name="lazy", tags=("lazy",), dependencies={ABSENT: ">=1"}),
        dict(name="lazy-two", tags=("lazy",), dependencies={f"{ABSENT}-two": ">=2"}),
    )
    record_install(tmp_path / "global-plugins", "lazy", version="1.0.0",
                   source=GITHUB_SOURCE, source_type="github")
    record_install(tmp_path / "global-plugins", "lazy-two", version="1.0.0",
                   source="/src/lazy-two")

    message = await _startup_message(monkeypatch, tmp_path, shown)

    lines = message.splitlines()
    fixes = [line for line in lines if line.startswith("Fix")]
    assert len(fixes) == 2, message
    assert f"`ayder plugin install {GITHUB_SOURCE} --force`" in fixes[0]
    assert '--with "ayder-test-absent-dist>=1"' in fixes[0]
    assert "`ayder plugin install /src/lazy-two --force`" in fixes[1]
    assert '--with "ayder-test-absent-dist-two>=2"' in fixes[1]


@pytest.mark.anyio
async def test_an_unreadable_record_gives_the_placeholder(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    """Preservation: a corrupt plugins.json gives the placeholder command, and
    the message still shows."""
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={ABSENT: ">=1"}))
    (tmp_path / "global-plugins" / "plugins.json").write_text("{not json", encoding="utf-8")

    message = await _startup_message(monkeypatch, tmp_path, shown)

    assert "<source> --force`" in message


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


@pytest.mark.anyio
async def test_an_unreadable_requirement_keeps_the_placeholder(
    install_global_plugins, monkeypatch, tmp_path, shown
):
    """Baseline regression (review n4): a requirement that doesn't parse was
    printed as a `--with` uv would reject; it keeps the placeholder."""
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={ABSENT: "not a spec"}))

    message = await _startup_message(monkeypatch, tmp_path, shown)

    assert "- lazy: ayder-test-absent-distnot a spec (unreadable requirement)" in message
    assert '--with "<requirement>"' in message, message
    assert '--with "ayder-test-absent-distnot a spec"' not in message

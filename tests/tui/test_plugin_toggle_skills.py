"""/plugin rebuilds and re-freezes the prompt and unloads disabled plugins' skills.

GitHub #20 (U6, U9, P2, P3). Layer: tui, the real AyderApp under ``run_test()``
with a scripted provider; no turn reaches a real endpoint.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from ayder_cli.core.config import Config
from ayder_cli.core.ollama_context_manager import OllamaContextManager
from ayder_cli.core.skills import UNLOADED_MARKER, active_skills
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk

DEMO = dict(name="demo", tags=("demo",), skills=("demo-skill",))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(install_global_plugins, monkeypatch, tmp_path):
    install_global_plugins(DEMO)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core", "metadata"]))
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([chunk(content="ok")])
    return app


async def _settle(app, pilot) -> None:
    for _ in range(300):
        await pilot.pause()
        if not app.is_turn_running and app._requests.empty():
            break
    await pilot.pause()


async def _command(app, pilot, text: str) -> None:
    app._handle_command(text)
    await _settle(app, pilot)


async def _submit(app, pilot, text: str) -> None:
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = text
    await pilot.press("enter")
    await _settle(app, pilot)


def _catalog(app) -> str:
    content = app.messages[0]["content"]
    return content.split("### Skills\n", 1)[1] if "### Skills\n" in content else ""


@pytest.mark.anyio
async def test_plugin_toggle_rebuilds_the_catalog(app):
    async with app.run_test() as pilot:
        assert "plugin:demo-skill" in _catalog(app)

        await _command(app, pilot, "/plugin demo")
        assert "plugin:demo-skill" not in _catalog(app)

        await _command(app, pilot, "/plugin demo")
        assert "plugin:demo-skill" in _catalog(app)


@pytest.mark.anyio
async def test_the_ollama_manager_sends_the_rebuilt_prompt(app):
    manager = OllamaContextManager(model="")
    app.context_manager = manager
    app.chat_loop.context_manager = manager

    async with app.run_test() as pilot:
        await _submit(app, pilot, "first")
        await _command(app, pilot, "/plugin demo")
        await _submit(app, pilot, "second")

    first, second = app.chat_loop.llm.requests
    assert "plugin:demo-skill" in first[0]["content"]
    assert "plugin:demo-skill" not in second[0]["content"]


@pytest.mark.anyio
async def test_disabling_a_plugin_unloads_its_active_skill(app):
    async with app.run_test() as pilot:
        await _command(app, pilot, "/skill plugin:demo-skill")
        assert [load.name for load in active_skills(app.messages)] == ["plugin:demo-skill"]

        await _command(app, pilot, "/plugin demo")

        assert app.messages[-1]["role"] == "user"
        assert app.messages[-1]["content"].startswith(f"{UNLOADED_MARKER}plugin:demo-skill\n")
        assert active_skills(app.messages) == []


ALL_BUILTINS = {"core", "metadata", "agents", "background", "env", "http"}


@pytest.mark.anyio
@pytest.mark.parametrize("base", [ALL_BUILTINS - {"metadata"}, {"core"}, None])
async def test_picker_preserves_builtin_tags(app, base):
    async with app.run_test() as pilot:
        cfg = app.chat_loop.config
        cfg.tool_tags = None if base is None else frozenset(base | {"demo"})
        await _command(app, pilot, "/plugin")
        assert app.screen.items == [("demo", "demo")]
        assert app.screen.selected == {"demo"}
        await pilot.press("space", "enter")
        await _settle(app, pilot)
        assert cfg.tool_tags == (base or ALL_BUILTINS)
        if base is None:
            cfg.tool_tags = None
            await _command(app, pilot, "/plugin demo")
            assert cfg.tool_tags == ALL_BUILTINS
            names = {s["function"]["name"] for s in app.registry.get_schemas(cfg.tool_tags)}
            assert {"bash", "fetch_web", "background_process", "manage_environment_vars"} <= names


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["agents", "background", "http", "env"])
async def test_builtin_is_not_a_plugin(app, name):
    from ayder_cli.tui.widgets import ChatView

    async with app.run_test() as pilot:
        before = app.chat_loop.config.tool_tags
        with patch.object(app.query_one(ChatView), "add_system_message") as message:
            await _command(app, pilot, f"/plugin {name}")
            assert "not a plugin" in str(message.call_args)
        assert app.chat_loop.config.tool_tags == before

"""/clear is a slash command again (tier 2, item 2d).

do_clear served Ctrl+L, but `/clear` was missing from COMMAND_MAP, so typing
it answered "Unknown command".

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider;
no turn reaches a real endpoint.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import ChatView, _SubmitTextArea
from tests.conversations import history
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
    return app


async def _settle(app, pilot) -> None:
    for _ in range(300):
        await pilot.pause()
        if not app.is_turn_running and app._requests.empty():
            break
    await pilot.pause()


@pytest.mark.anyio
async def test_typing_clear_clears_the_conversation(app):
    async with app.run_test() as pilot:
        box = app.query_one("#chat-input", _SubmitTextArea)
        box.focus()
        await pilot.pause()
        box.text = "hello"
        await pilot.press("enter")
        await _settle(app, pilot)
        assert any(m.get("role") == "assistant" for m in history(app))

        messages = []
        monkey_add = app.query_one("#chat-view", ChatView).add_system_message

        def record(text, *a, **kw):
            messages.append(text)
            return monkey_add(text, *a, **kw)

        app.query_one("#chat-view", ChatView).add_system_message = record
        app._handle_command("/clear")
        await _settle(app, pilot)

    assert [m.get("role") for m in history(app)] == ["system"]
    assert not [t for t in messages if "Unknown command" in t]


@pytest.mark.anyio
async def test_help_lists_clear(app):
    async with app.run_test() as pilot:
        shown = []
        chat_view = app.query_one("#chat-view", ChatView)
        original = chat_view.add_command_output

        def record(text, *a, **kw):
            shown.append(text)
            return original(text, *a, **kw)

        chat_view.add_command_output = record
        app._handle_command("/help")
        await pilot.pause()

    assert any("- `/clear` — " in text for text in shown)

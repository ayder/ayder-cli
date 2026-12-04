"""Slash-command output is its own Markdown item (2.5.13 command-output plan, step 1).

`ChatView.add_command_output` draws a command's output as Markdown, like a
reply, but no reply merges into it and it merges into none: /quota's answer
arrives late and may follow a reply that is still streaming.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import AssistantReply, ChatView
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


async def _settle(pilot) -> None:
    for _ in range(10):
        await pilot.pause()


@pytest.mark.anyio
async def test_command_output_after_a_streaming_reply_is_its_own_item(app):
    """New interface: output arriving while a reply streams does not join it."""
    async with app.run_test(size=(100, 40)) as pilot:
        chat = app.query_one("#chat-view", ChatView)
        chat.add_assistant_message("The reply so far")
        chat.add_command_output("**evren quota**\n\n- Concurrent requests: 4 of 8")
        await _settle(pilot)
        replies = list(chat.query(AssistantReply))
        assert [r.source for r in replies] == [
            "The reply so far",
            "**evren quota**\n\n- Concurrent requests: 4 of 8",
        ]


@pytest.mark.anyio
async def test_a_reply_chunk_after_command_output_starts_its_own_item(app):
    """New interface: the next reply chunk does not continue the output."""
    async with app.run_test(size=(100, 40)) as pilot:
        chat = app.query_one("#chat-view", ChatView)
        chat.add_command_output("**Agents**\n\n- `coder` — idle")
        chat.add_assistant_message("Next reply")
        await _settle(pilot)
        replies = list(chat.query(AssistantReply))
        assert [r.source for r in replies] == ["**Agents**\n\n- `coder` — idle", "Next reply"]

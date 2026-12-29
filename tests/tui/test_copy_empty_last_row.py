"""Ctrl+C copies a selection that touches the empty last row of a text.

A text that ends with a line break is shown with an empty row below it. Textual 8.2.8 does not
count that row when it copies (Textualize/textual#6708): a selection that starts there ended the
app with an IndexError, and one that ends there lost most of the line above.

Kind: baseline regression. Layer: tui, with mouse and keys. Environment: local-faked.
"""

from types import SimpleNamespace

import pytest

from ayder_cli.core.config import Config
from ayder_cli.themes import get_theme
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.screens import (
    AgentListScreen,
    CLIConfirmScreen,
    CLIMultiSelectScreen,
    CLIPermissionScreen,
    CLISelectScreen,
)
from ayder_cli.tui.theme_manager import ThemeManager
from ayder_cli.tui.widgets import ChatView
from tests.loops.turn_fakes import ScriptedProvider

DIFF = "--- a.py\n+++ b.py\n@@ -1 +1 @@\n-old\n+new"
AGENTS = SimpleNamespace(list_payload=lambda: {"agents": [{"name": "reviewer", "status": "idle"}]})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core"]))
    ThemeManager.reset_instance()
    ThemeManager(config=Config.model_validate({"ui": {"theme": "ayder-dark"}}))
    monkeypatch.setattr(AyderApp, "CSS", get_theme("ayder-dark").css)
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([])
    yield app
    ThemeManager.reset_instance()


def _message(add: str):
    def show(app):
        getattr(app.query_one(ChatView), add)("first\nsecond\n")
        return ".message"
    return show


def _result(fill, selector: str):
    """The box of a tool or an agent, expanded to its whole result."""
    def show(app):
        chat = app.query_one(ChatView)
        fill(chat)
        chat.toggle_tools_expanded()
        return selector
    return show


def _tool_result(chat) -> None:
    chat.tool_started("1", "bash", {"command": "echo hello"})
    chat.tool_completed("1", "hello\n\n")


def _dialog(make, selector: str):
    def show(app):
        app.push_screen(make())
        return selector
    return show


TEXTS = [
    pytest.param(_message("add_user_message"), "second", id="prompt"),
    pytest.param(_message("add_system_message"), "second", id="system-message"),
    pytest.param(_result(_tool_result, "ToolBox"), "hello", id="tool-result"),
    pytest.param(_result(lambda chat: chat.agent_completed(1, "reviewer", "done\n\n", "completed"),
                         "AgentBox"), "done", id="agent-result"),
    pytest.param(_dialog(lambda: CLIConfirmScreen("file_editor", "Edit", DIFF), "#diff-content"),
                 "+new", id="diff"),
    pytest.param(_dialog(lambda: CLIConfirmScreen("bash", "Run"), "#option-list"),
                 "Provide custom instructions", id="confirm-options"),
    pytest.param(_dialog(lambda: CLIPermissionScreen({"r"}), "#perm-list"),
                 "Auto-approve web tools (fetch_web)", id="permissions"),
    pytest.param(_dialog(lambda: CLISelectScreen("Pick", [("a", "one"), ("b", "two")], "a"),
                         "#select-list"), "two", id="select"),
    pytest.param(_dialog(lambda: CLIMultiSelectScreen("Pick", [("a", "one"), ("b", "two")]),
                         "#select-list"), "[ ] two", id="multi-select"),
    pytest.param(_dialog(lambda: AgentListScreen(AGENTS), "#agent-list"), "reviewer", id="agents"),
]
BANNER = pytest.param(lambda app: ".banner-content", "", id="banner")


async def _shown(app, pilot, show):
    selector = show(app)
    await pilot.pause()
    await pilot.pause()
    return app.screen.query(selector).last()


async def _copied(app, pilot, start, end) -> str:
    """What Ctrl+C copies after a drag from ``start`` to ``end``, each a widget and a place in its
    text, which a border and a padding may surround."""
    (first, at), (last, to) = [
        (widget, widget.content_region.offset - widget.region.offset + place)
        for widget, place in (start, end)
    ]
    app.copy_to_clipboard("before")
    await pilot.mouse_down(first, offset=at)
    await pilot.hover(last, offset=to)
    await pilot.mouse_up(last, offset=to)
    await pilot.pause()
    assert app.screen.selections, "the drag selected nothing"
    await pilot.press("ctrl+c")
    await pilot.pause()
    return app.clipboard


@pytest.mark.anyio
@pytest.mark.parametrize("show, last_line", [BANNER, *TEXTS])
async def test_the_empty_last_row_alone(app, show, last_line):
    async with app.run_test(size=(100, 60)) as pilot:
        text = await _shown(app, pilot, show)
        below = text.content_size.height - 1
        assert await _copied(app, pilot, (text, (0, below)), (text, (3, below))) == ""


@pytest.mark.anyio
@pytest.mark.parametrize("show, last_line", TEXTS)
async def test_the_last_line_with_the_empty_row(app, show, last_line):
    async with app.run_test(size=(100, 60)) as pilot:
        text = await _shown(app, pilot, show)
        below = text.content_size.height - 1
        copied = await _copied(app, pilot, (text, (0, below - 1)), (text, (1, below)))
        assert last_line in copied and "\n" not in copied, copied


@pytest.mark.anyio
async def test_from_below_the_banner_into_the_chat(app):
    """The selection of the crash report: it starts on the banner's empty row and goes on."""
    async with app.run_test(size=(100, 60)) as pilot:
        message = await _shown(app, pilot, _message("add_user_message"))
        banner = app.screen.query_one(".banner-content")
        start = (banner, (0, banner.content_size.height - 1))
        assert (await _copied(app, pilot, start, (message, (6, 1)))).strip() == "> first\nsecond"

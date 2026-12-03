"""Every key answers a confirmation dialog, and only once (2.5.11 spec S6).

The instruction input is hidden by the theme CSS (``display: none``) until the user picks
"Instruct". Textual's auto-focus does not skip a widget hidden that way, so in a dialog without a
diff pane the hidden input held focus from the start, and so it did again once another screen
above the dialog closed. Every printable key (``y``, ``n``, ``q``, ``j``, ``k``) was typed into it.
While hidden, the input now cannot take focus.

Two answer keys queued together (a paste, a double tap while the app is busy) reached the handler
before the dialog was popped, and the second dismiss raised ScreenStackError. The dialog now
answers once.

Kind: baseline regression unless a docstring says preservation. Environment: local (no network).
Layer: tui, under ``App.run_test()`` with the real ``CLIConfirmScreen``, each theme's CSS and real
keypresses. Every assertion is made after the UI queue has drained.
"""

from __future__ import annotations

import pytest
from textual import events
from textual.app import App, ComposeResult
from textual.screen import Screen
from textual.widgets import Input, Static

from ayder_cli.themes.ayder import AYDER_CSS
from ayder_cli.themes.claude import CLAUDE_CSS
from ayder_cli.tui.screens import CLIConfirmScreen, ConfirmResult

DIFF = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b"
UNSET = object()
OVERLAY = "<overlay>"  # a step that opens another screen above the dialog and closes it


class _Overlay(Screen):
    def compose(self) -> ComposeResult:
        yield Static("overlay")


def _host(css: str) -> App:
    class Host(App):
        CSS = css

    return Host()


async def _press(css: str, diff: str | None, keys: list[str]):
    """Open a dialog, press ``keys`` and return (result, initially focused id)."""
    app = _host(css)
    result: list = [UNSET]
    async with app.run_test() as pilot:
        app.push_screen(
            CLIConfirmScreen("bash", "ls", diff_content=diff),
            lambda r: result.__setitem__(0, r),
        )
        await pilot.pause()
        focused = app.focused.id if app.focused is not None else None
        for key in keys:
            if key == OVERLAY:
                await app.push_screen(_Overlay())
                await pilot.pause()
                app.pop_screen()
            else:
                await pilot.press(key)
            await pilot.pause()
    return result[0], focused


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio

THEMES = pytest.mark.parametrize("css", [AYDER_CSS, CLAUDE_CSS], ids=["ayder", "claude"])
DIFFS = pytest.mark.parametrize("diff", [None, DIFF], ids=["no-diff", "diff"])
INSTRUCT = ["down", "down", "enter"]
APPROVE, DENY = ConfirmResult("approve"), ConfirmResult("deny")


@THEMES
@pytest.mark.parametrize(
    "keys, expected",
    [
        (["y"], APPROVE),
        (["n"], None),
        (["q"], None),
        (["j", "enter"], DENY),
        (["down", "k", "enter"], APPROVE),
    ],
    ids=["y", "n", "q", "j-enter", "k-enter"],
)
async def test_keys_answer_a_dialog_without_a_diff_pane(css, keys, expected):
    result, _ = await _press(css, None, keys)
    assert result == expected


@THEMES
@pytest.mark.parametrize(
    "keys", [[OVERLAY, "y"], [*INSTRUCT, "escape", OVERLAY, "y"]], ids=["at-open", "after-esc"]
)
async def test_y_approves_after_another_screen_closes_above_the_dialog(css, keys):
    result, _ = await _press(css, None, keys)
    assert result == APPROVE


@THEMES
async def test_y_approves_in_a_diff_dialog_after_another_screen_closes(css):
    """Preservation: the diff pane takes focus back."""
    result, _ = await _press(css, DIFF, [*INSTRUCT, "escape", OVERLAY, "y"])
    assert result == APPROVE


@THEMES
@DIFFS
async def test_two_answer_keys_queued_together_answer_once(css, diff):
    app = _host(css)
    answers: list = []
    async with app.run_test() as pilot:
        app.push_screen(CLIConfirmScreen("bash", "ls", diff_content=diff), answers.append)
        await pilot.pause()
        app.post_message(events.Key("y", "y"))
        app.post_message(events.Key("y", "y"))
        await pilot.pause()
    assert answers == [APPROVE]


@THEMES
@DIFFS
async def test_y_approves_after_leaving_the_instruction_input(css, diff):
    """Preservation: Textual moves focus off the input when the dialog hides it."""
    result, _ = await _press(css, diff, [*INSTRUCT, "escape", "y"])
    assert result == APPROVE


@THEMES
@DIFFS
async def test_y_approves_after_an_empty_instruction(css, diff):
    """Preservation: an empty submit hides the input and returns to the list."""
    result, _ = await _press(css, diff, [*INSTRUCT, "enter", "y"])
    assert result == APPROVE


@THEMES
async def test_typed_instructions_are_sent(css):
    """Preservation: "Instruct" still opens the input and sends what is typed."""
    result, _ = await _press(css, None, [*INSTRUCT, "h", "i", "enter"])
    assert result == ConfirmResult("instruct", instructions="hi")


@THEMES
async def test_instructions_can_be_typed_again_after_esc(css):
    """Preservation: the input is reachable again after it was hidden."""
    result, _ = await _press(css, None, [*INSTRUCT, "escape", *INSTRUCT, "o", "k", "enter"])
    assert result == ConfirmResult("instruct", instructions="ok")


@THEMES
@pytest.mark.parametrize("key, expected", [("y", APPROVE), ("n", None)])
async def test_a_diff_dialog_is_unchanged(css, key, expected):
    """Preservation: the diff pane has focus at open, and y and n answer."""
    result, focused = await _press(css, DIFF, [key])
    assert focused == "diff-scroll"
    assert result == expected


@THEMES
async def test_the_hidden_input_holds_no_text(css):
    """A key pressed before "Instruct" does not end up in the instruction input."""
    app = _host(css)
    async with app.run_test() as pilot:
        screen = CLIConfirmScreen("bash", "ls")
        app.push_screen(screen)
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        assert screen.query_one("#instruction-input", Input).value == ""

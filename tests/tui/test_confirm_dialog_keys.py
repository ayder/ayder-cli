"""Y and N work in every confirmation dialog (2.5.11 spec S6).

The instruction input is hidden by the theme CSS (``display: none``) until the user picks
"Instruct". Textual's auto-focus does not skip a widget hidden that way, so in a dialog without a
diff pane the hidden input held focus from the start: ``y`` and ``n`` were typed into it and the
dialog stayed open. Hiding the input again (Esc, or an empty submit) left it focused, so the same
happened in diff dialogs afterwards. While hidden, the input now cannot take focus.

Kind: baseline regression unless a docstring says preservation. Environment: local (no network).
Layer: tui, under ``App.run_test()`` with the real ``CLIConfirmScreen``, each theme's CSS and real
keypresses. Every assertion is made after the UI queue has drained.
"""

from __future__ import annotations

import pytest
from textual.app import App
from textual.widgets import Input

from ayder_cli.themes.ayder import AYDER_CSS
from ayder_cli.themes.claude import CLAUDE_CSS
from ayder_cli.tui.screens import CLIConfirmScreen, ConfirmResult

DIFF = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b"
UNSET = object()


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
            await pilot.press(key)
            await pilot.pause()
    return result[0], focused


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio

THEMES = pytest.mark.parametrize("css", [AYDER_CSS, CLAUDE_CSS], ids=["ayder", "claude"])
INSTRUCT = ["down", "down", "enter"]


@THEMES
async def test_y_approves_without_a_diff_pane(css):
    result, _ = await _press(css, None, ["y"])
    assert result == ConfirmResult("approve")


@THEMES
async def test_n_cancels_without_a_diff_pane(css):
    result, _ = await _press(css, None, ["n"])
    assert result is None


@THEMES
@pytest.mark.parametrize("diff", [None, DIFF], ids=["no-diff", "diff"])
async def test_y_approves_after_leaving_the_instruction_input(css, diff):
    result, _ = await _press(css, diff, [*INSTRUCT, "escape", "y"])
    assert result == ConfirmResult("approve")


@THEMES
@pytest.mark.parametrize("diff", [None, DIFF], ids=["no-diff", "diff"])
async def test_y_approves_after_an_empty_instruction(css, diff):
    result, _ = await _press(css, diff, [*INSTRUCT, "enter", "y"])
    assert result == ConfirmResult("approve")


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
@pytest.mark.parametrize("key, expected", [("y", ConfirmResult("approve")), ("n", None)])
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

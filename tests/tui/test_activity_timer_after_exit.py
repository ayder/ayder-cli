"""The activity animation does nothing once the app's widgets are gone (2.5.12 G1.2).

The 10 fps activity timer is an App-level interval. When the app is torn down without ``exit()``
(a headless run ending mid-turn), a tick can land after the screen's widgets were removed, and the
lookup of ``#activity-bar`` raised NoMatches. The tick now returns when the bar or the chat view
is not mounted. Calling it after ``run_test()`` has exited stands in for that late tick.

Kind: baseline regression unless a docstring says preservation. Environment: local (no network;
no turn is started, so no provider is called). Layer: tui, a real ``AyderApp`` under
``App.run_test()``.
"""

from __future__ import annotations

import pytest
from rich.spinner import Spinner
from textual.widgets import Static

from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.screens import CLIHelpScreen
from ayder_cli.tui.widgets import ActivityBar


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio


async def test_an_activity_tick_after_exit_does_nothing():
    app = AyderApp(model="test")
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
    app._animate_activity()


async def test_an_activity_tick_under_a_modal_screen_still_animates():
    """Preservation: the tick reaches the default screen's bar while a modal is on top."""
    app = AyderApp(model="test")
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        bar = app.query_one("#activity-bar", ActivityBar)
        bar.set_thinking(True)
        text = bar.query_one("#activity-text", Static)
        await app.push_screen(CLIHelpScreen())
        await pilot.pause()
        text.update("")
        app._animate_activity()
        spinner = text.content
        assert isinstance(spinner, Spinner) and "Thinking..." in str(spinner.text)
        bar.set_thinking(False)

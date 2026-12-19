"""Every modal screen in screens.py answers once (2.5.12 G1.1).

Two answer keys queued together (a paste, a double tap while the app is busy) reach a screen's
``on_key`` before the screen is popped. The second dismiss of the same screen raised
ScreenStackError, which ends ayder. 2.5.11 fixed the confirmation dialog; the permission, select,
multi-select and agent-list screens now answer once in the same way.

Kind: baseline regression unless a docstring says preservation. Environment: local (no network).
Layer: tui, under ``App.run_test()`` with the ayder theme, the real screens and real key events;
the agent list reads a fake registry through its ``list_payload()`` interface. Every assertion is
made after the UI queue has drained.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

import pytest
from textual import events
from textual.app import App
from textual.screen import ModalScreen

from ayder_cli.providers.evren import EvrenTerms
from ayder_cli.themes.ayder import AYDER_CSS
from ayder_cli.tui.screens import (
    AgentListScreen,
    CLIHelpScreen,
    CLIMultiSelectScreen,
    CLIPermissionScreen,
    CLISelectScreen,
    EvrenTermsScreen,
    TaskEditScreen,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio


class _Registry:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def list_payload(self) -> dict:
        return {"agents": self._rows}


class _Host(App):
    CSS = AYDER_CSS


ITEMS = [("a", "A"), ("b", "B")]
ONE_AGENT = [{"name": "scout", "status": "idle"}]
TERMS = EvrenTerms(
    **{f.name: ("1" if f.name == "version" else "terms") for f in dataclasses.fields(EvrenTerms)}
)


async def _answers(make: Callable[[], ModalScreen], keys: tuple[str, ...]) -> list:
    """Open the screen made by ``make``, post ``keys`` together and return every answer given."""
    app = _Host()
    answers: list = []
    async with app.run_test(size=(120, 40)) as pilot:
        app.push_screen(make(), answers.append)
        await pilot.pause()
        for key in keys:
            app.post_message(events.Key(key, key if len(key) == 1 else None))
        await pilot.pause()
    return answers


CASES = [
    pytest.param(lambda: CLIPermissionScreen({"r"}), "escape", {"r"}, id="permissions-esc"),
    pytest.param(lambda: CLIPermissionScreen({"r"}), "q", {"r"}, id="permissions-q"),
    pytest.param(lambda: CLISelectScreen("Model", ITEMS), "enter", "a", id="select-enter"),
    pytest.param(lambda: CLISelectScreen("Model", ITEMS), "escape", None, id="select-esc"),
    pytest.param(lambda: CLISelectScreen("Model", []), "enter", None, id="select-empty-enter"),
    pytest.param(
        lambda: CLIMultiSelectScreen("Tools", ITEMS, selected={"b"}), "enter", {"b"},
        id="multiselect-enter",
    ),
    pytest.param(lambda: CLIMultiSelectScreen("Tools", ITEMS), "escape", None, id="multiselect-esc"),
    pytest.param(lambda: AgentListScreen(_Registry(ONE_AGENT)), "enter", "scout", id="agents-enter"),
    pytest.param(lambda: AgentListScreen(_Registry(ONE_AGENT)), "escape", None, id="agents-esc"),
    pytest.param(lambda: AgentListScreen(_Registry([])), "enter", None, id="agents-empty-enter"),
]


@pytest.mark.parametrize("make, key, answer", CASES)
async def test_two_answer_keys_queued_together_answer_once(make, key, answer):
    assert await _answers(make, (key, key)) == [answer]


async def test_the_first_of_two_different_answer_keys_wins():
    assert await _answers(lambda: CLISelectScreen("Model", ITEMS), ("enter", "escape")) == ["a"]


@pytest.mark.parametrize("make, key, answer", CASES)
async def test_one_answer_key_gives_the_same_answer(make, key, answer):
    """Preservation: a single key answers as it always has."""
    assert await _answers(make, (key,)) == [answer]


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: TaskEditScreen("Task", "text"), id="task-edit"),
        pytest.param(CLIHelpScreen, id="help"),
        pytest.param(lambda: EvrenTermsScreen(TERMS), id="evren-terms"),
    ],
)
async def test_screens_answering_through_bindings_still_answer_once(make):
    """Preservation: these screens already answered once; they are not changed."""
    assert len(await _answers(make, ("escape", "escape"))) == 1

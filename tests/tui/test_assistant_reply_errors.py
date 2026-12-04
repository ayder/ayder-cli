"""A failed reply draw is logged once and the app goes on (2.5.12 G1.3).

``AssistantReply`` draws a streamed reply in a Textual worker. The worker ran with Textual's
default ``exit_on_error=True``, so any exception from Textual's Markdown while a reply streamed
ended the whole app. The worker now runs with ``exit_on_error=False``; the reply logs the first
failure to ayder's log (one record per reply, whatever the number of failing chunks).

Kind: baseline regression. Environment: local (no network). Layer: tui, a real
``AssistantReply`` in a host app under ``App.run_test()`` with the ayder theme. The failure is a
fake of Textual's ``Widget.mount_all``, installed on the reply class after mount so it hits the
awaited part of ``Markdown.append``, where a real draw failure happens. A loguru sink stands in
for ``errors.log``.
"""

from __future__ import annotations

import pytest
from loguru import logger as loguru_logger
from textual.app import App, ComposeResult

from ayder_cli.themes.ayder import AYDER_CSS
from ayder_cli.tui.widgets import AssistantReply


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio

MESSAGE = "Assistant reply could not be drawn"


class _Host(App):
    CSS = AYDER_CSS

    def compose(self) -> ComposeResult:
        yield AssistantReply("", id="reply")


@pytest.fixture
def errors():
    """ERROR records written while the test runs (the errors.log floor)."""
    records: list = []
    sink = loguru_logger.add(lambda m: records.append(m.record), level="ERROR", catch=False)
    yield records
    loguru_logger.remove(sink)


def _failing(monkeypatch, name: str, times: int | None) -> None:
    """Make Textual's ``name`` raise on its first ``times`` calls (every call when None)."""
    real = getattr(AssistantReply, name)
    calls = {"n": 0}

    def fake(self, *args, **kwargs):
        calls["n"] += 1
        if times is None or calls["n"] <= times:
            raise RuntimeError("boom")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AssistantReply, name, fake)


async def _settle(app: App, pilot) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_a_failed_draw_is_logged_and_the_app_goes_on(monkeypatch, errors):
    app = _Host()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        reply = app.query_one("#reply", AssistantReply)
        _failing(monkeypatch, "mount_all", times=1)
        reply.set_text("alpha\n\nbeta\n\n")
        await _settle(app, pilot)
        assert app.is_running and not app._exit
    assert [r["message"] for r in errors] == [MESSAGE]
    assert isinstance(errors[0]["exception"].value, RuntimeError)


async def test_a_draw_that_keeps_failing_is_logged_once(monkeypatch, errors):
    app = _Host()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        reply = app.query_one("#reply", AssistantReply)
        _failing(monkeypatch, "mount_all", times=None)
        text = ""
        for word in ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]:
            text += f"{word}\n\n"
            reply.set_text(text)
            await _settle(app, pilot)
        assert app.is_running and not app._exit
    assert [r["message"] for r in errors] == [MESSAGE]


# -- the next chunk redraws what a failed draw lost (G1.3, D3) ---------------------------------
#
# A real draw failure happens inside the awaited part of ``Markdown.append``, after the widget's
# source already holds the new text. The next drain then saw nothing left to draw, and the block
# being drawn when it failed ("alpha") was never shown. The reply now rebuilds after a failed draw.

CHUNKS = ["alpha\n\nbeta\n\n", "alpha\n\nbeta\n\ngamma\n\ndelta"]
BLOCKS = ["alpha", "beta", "gamma", "delta"]


def _painted(app: App, widget) -> list[str]:
    """The non-blank text painted in ``widget``'s rows (all of it must be on screen)."""
    assert app.screen.region.contains_region(widget.region), "reply is not all on screen"
    strips = app.screen._compositor.render_strips()
    rows = ["".join(s.text for s in strips[y]).strip() for y in range(widget.region.y, widget.region.bottom)]
    return [row for row in rows if row]


async def _stream(app: App, pilot, reply: AssistantReply) -> None:
    for chunk in CHUNKS:
        reply.set_text(chunk)
        await _settle(app, pilot)


@pytest.mark.parametrize("name", ["mount_all", "_parse_markdown"])
async def test_the_next_chunk_redraws_what_a_failed_draw_lost(monkeypatch, errors, name):
    app = _Host()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        reply = app.query_one("#reply", AssistantReply)
        _failing(monkeypatch, name, times=1)
        await _stream(app, pilot, reply)
        assert _painted(app, reply) == BLOCKS


async def test_a_reply_that_never_fails_draws_the_same_blocks():
    """Preservation: normal streaming is unchanged."""
    app = _Host()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        reply = app.query_one("#reply", AssistantReply)
        await _stream(app, pilot, reply)
        assert _painted(app, reply) == BLOCKS

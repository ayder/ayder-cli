"""The app looks its model up while it is mounted, and leaves nothing behind (Context 1, step 12).

The real ``AyderApp`` runs over a real temporary profile. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ayder_cli.context.facts import UNKNOWN_LIMITS
from ayder_cli.core import config as config_module
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.providers.facts_suite import HeldBody
from tests.providers.ollama_http import OllamaServer, event, ndjson, stream
from tests.providers.test_facts_session import HeldDriver, _served

_PROFILE = """config_version = "2.0"
[app]
provider = "local"
[llm.local]
driver = "ollama"
model = "m"
base_url = "http://ollama.test"
chat_protocol = "ollama"
max_concurrent_requests = 1
"""


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(_PROFILE)


async def _until(pilot, condition) -> None:
    for _ in range(300):
        if condition():
            return
        await pilot.pause()


async def _type(pilot, text: str) -> None:
    box = pilot.app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    box.text = text
    await pilot.press("enter")


@pytest.mark.asyncio
async def test_unmount_retires_lookup(monkeypatch):
    """Baseline regression: mounting the app looks nothing up. The lookup here ignores its
    cancellation, as a plugin's may; the app has closed only once it is over, and what it answers
    then belongs to no session, neither the closed one nor the next in the same process."""
    drivers = [HeldDriver(), HeldDriver()]
    unused = iter(drivers)
    monkeypatch.setattr(provider_orchestrator, "create", lambda config: next(unused))
    mounted, leave = asyncio.Event(), asyncio.Event()
    first = AyderApp()

    async def visit() -> None:
        async with first.run_test() as pilot:
            await pilot.pause()
            mounted.set()
            await leave.wait()

    visiting = asyncio.create_task(visit())
    await mounted.wait()
    leave.set()
    if drivers[0].calls == 0:
        await visiting
    assert drivers[0].calls == 1, "the mounted app looked nothing up"

    lookup = drivers[0].entered.get_nowait()
    told = asyncio.create_task(lookup.cancelled.wait())
    await asyncio.wait({visiting, told}, return_when=asyncio.FIRST_COMPLETED)
    closed_before_it_ended = visiting.done()
    await lookup.release(_served(8192))
    told.cancel()
    await visiting

    assert (lookup.cancellations > 0, closed_before_it_ended) == (True, False)
    closed = first.chat_loop.facts.snapshot
    assert (closed.limits, closed.pending) == (UNKNOWN_LIMITS, False)

    second = AyderApp()
    async with second.run_test() as pilot:
        await pilot.pause()
        await drivers[1].entered.get_nowait().release(_served(4096))
        await _until(pilot, lambda: not second.chat_loop.facts.snapshot.pending)
        assert second.chat_loop.facts.snapshot.limits == _served(4096)
    assert first.chat_loop.facts.snapshot is closed
    assert [driver.calls for driver in drivers] == [1, 1]


@pytest.mark.asyncio
async def test_ctrl_c_closes_ollama_response(monkeypatch):
    """Preservation: Ctrl+C while the server is silent ends the response and frees the profile's
    only slot, so the turn waiting behind it runs."""
    body = HeldBody(ndjson(event("half a reply")), ndjson(event(done=True)))
    server = OllamaServer(
        httpx.Response(200, stream=body),
        stream(event("the next reply"), event(done=True, done_reason="stop")),
        ps={"models": []},
    ).patch(monkeypatch)
    app = AyderApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        await _type(pilot, "first")
        await _until(pilot, body.entered.is_set)
        assert (body.entered.is_set(), body.closed) == (True, False)
        await _type(pilot, "second")

        await pilot.press("ctrl+c")
        await _until(pilot, lambda: len(server.chats) == 2 and not app.is_turn_running)

        assert body.closed
        assert [chat["messages"][-1]["content"] for chat in server.chats] == ["first", "second"]
        assert app.messages[-1]["content"] == "the next reply"

"""A running loop knows its model's limits and what its last reply reported (Context 1, step 12).

An Ollama server loads the model for the first request, often with a smaller window than the model's
maximum. So the first answer, a reply or a refusal for length, is followed by one more lookup, made
once the request has given its slot back. Nothing else causes one.

Environment: local-faked (the real SDK clients over a mock transport). Layer: unit.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import httpx2
import pytest

from ayder_cli.cli_runner import _run_loop
from ayder_cli.context.facts import Stop, Usage
from ayder_cli.core.config import Config
from ayder_cli.loops.chat_loop import ChatLoop
from ayder_cli.providers.base import rendered_chars
from ayder_cli.providers.request_slots import RequestSlots
from tests.cli_harness import session_factory
from tests.conversations import history
from tests.loops.turn_fakes import (
    RecordingCallbacks,
    RecordingRegistry,
    ScriptedProvider,
    chunk,
    delta,
    make_loop,
)
from tests.providers.facts_suite import ChatServer, HeldBody, make_provider, wrap
from tests.providers.llm_http_fakes import OPENAI_SSE, patch_openai, stream_ok
from tests.providers.ollama_http import OllamaServer, call, event, ndjson, refused
from tests.test_cli_exit_codes import _runtime

TOO_LONG = "the prompt is longer than the context length currently available to the model"
NUMBERED = "request (8215 tokens) exceeds the available context size (4096 tokens), try increasing it"
TEXT = event("done", done=True, done_reason="stop")
TOOL = event(calls=[call("read_file", {"file_path": "a.py"})], done=True, done_reason="stop")


class OneSlot(RequestSlots):
    """The profile's only request slot, and a note each time it is taken and given back."""

    def __init__(self, trace: list[str]) -> None:
        super().__init__(1)
        self._trace = trace

    @asynccontextmanager
    async def hold(self, limit_from=None):
        try:
            async with super().hold(limit_from):
                self._trace.append("slot")
                yield
        finally:
            self._trace.append("free")


class Body(httpx.AsyncByteStream):
    """A streamed reply that notes when it is closed. A ``parked`` one stops after its text."""

    def __init__(
        self, trace: list[str], opening: str, last: dict, parked: asyncio.Event | None
    ) -> None:
        self._trace, self._opening, self._last, self._parked = trace, opening, last, parked

    async def __aiter__(self):
        yield ndjson(event(self._opening))
        if self._parked is not None:
            self._parked.set()
            await asyncio.Event().wait()
        yield ndjson(self._last)

    async def aclose(self) -> None:
        self._trace.append("closed")


class LoadingServer:
    """An Ollama server that loads the model, with a window of 4096, for its first request. Its
    trace has the lookups, the slot and the end of each streamed reply, in order."""

    def __init__(self, monkeypatch, *script, protocol: str = "ollama", **wrapper) -> None:
        self.trace: list[str] = []
        self.opening = "well, "  # of every reply
        self.parked = asyncio.Event()  # a reply stopped after its text
        self.asked = asyncio.Event()  # the first lookup has arrived
        self.first_lookup, self.refresh = asyncio.Event(), asyncio.Event()  # may be answered
        self.first_lookup.set()
        self.refresh.set()
        self._run: asyncio.Task | None = None  # the task that sends the requests
        self.server = OllamaServer(*map(self._reply, script), ps=self._running).patch(monkeypatch)
        self.provider = wrap(
            make_provider("ollama", chat_protocol=protocol), slots=OneSlot(self.trace), **wrapper
        )

    def _reply(self, item):
        async def reply(_) -> httpx.Response:
            self._run = asyncio.current_task()
            await self.asked.wait()  # it started first, so over a network it arrives first
            if isinstance(item, httpx.Response):
                return item
            last, parked = (TEXT, self.parked) if item == "parked" else (item, None)
            return httpx.Response(200, stream=Body(self.trace, self.opening, last, parked))

        return reply

    async def _running(self, _) -> httpx.Response:
        self.trace.append("lookup")
        self.asked.set()
        try:
            await (self.first_lookup if self.trace.count("lookup") == 1 else self.refresh).wait()
        except asyncio.CancelledError:
            self.trace.append("ended late" if self._run is None or self._run.done() else "ended")
            raise
        loaded = {"name": "m:latest", "model": "m:latest", "context_length": 4096}
        return httpx.Response(200, json={"models": [loaded] if self.server.chats else []})


def test_first_ollama_request_refreshes_after_release(monkeypatch, tmp_path):
    """Baseline regression, a whole one-shot run: nothing is looked up. The profile is called
    ``local``; its driver is what makes it an Ollama server."""
    monkeypatch.chdir(tmp_path)
    ollama = LoadingServer(monkeypatch, TOOL, TEXT)
    runtime = _runtime(ollama.provider)
    runtime.config.provider, runtime.config.driver = "local", "ollama"

    with patch("ayder_cli.cli_runner.create_runtime", side_effect=session_factory(runtime)):
        assert _run_loop("hello", permissions={"r"}) == 0

    trace = ollama.trace
    assert trace.count("lookup") == 2, trace
    after_first = trace[trace.index("closed"):]
    assert after_first[:2] == ["closed", "free"] and after_first.count("lookup") == 1


@pytest.mark.parametrize(
    "answer, code, ending",
    [
        pytest.param(TEXT, 0, ["closed", "free"], id="reply"),
        pytest.param(refused(400, NUMBERED), 1, ["free"], id="refused-with-figures"),
        pytest.param(refused(400, TOO_LONG), 1, ["free"], id="refused-without"),
    ],
)
def test_the_only_answer_of_a_run_asks_again(monkeypatch, tmp_path, answer, code, ending):
    """Baseline regression: a run that ends with its first answer ends the second lookup before it
    has reached the driver. The server never answers it here: the run asks and does not wait."""
    monkeypatch.chdir(tmp_path)
    ollama = LoadingServer(monkeypatch, answer)
    ollama.refresh.clear()
    runtime = _runtime(ollama.provider)
    runtime.config.provider, runtime.config.driver = "local", "ollama"

    with patch("ayder_cli.cli_runner.create_runtime", side_effect=session_factory(runtime)):
        assert _run_loop("hello", permissions={"r"}) == code

    assert ollama.trace == ["slot", "lookup", *ending, "lookup", "ended"]


def _assert_a_loop_has_facts():
    assert hasattr(ChatLoop, "start_facts"), "a loop knows nothing of its model"


async def _turn(loop, server: LoadingServer | None = None, *, cancel: bool = False) -> None:
    """One turn, cancelled where its reply is parked, and the lookup it caused, if any."""
    task = asyncio.create_task(loop.run())
    if cancel:
        await server.parked.wait()
        task.cancel()
    await asyncio.wait({task})
    await loop.facts.wait(loop.facts.snapshot.epoch)


ANSWER = "slot closed free"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script, enabled, turns",
    [
        pytest.param([TEXT], True, [f"{ANSWER} lookup", ANSWER], id="reply"),
        pytest.param([refused(400, TOO_LONG), TEXT], True, ["slot free lookup", ANSWER],
                     id="refused-for-length"),
        pytest.param(["parked", TEXT], True, [ANSWER, f"{ANSWER} lookup", ANSWER], id="cancelled"),
        pytest.param([refused(500, "boom"), TEXT], False,
                     ["slot free", f"{ANSWER} lookup", ANSWER], id="failed"),
        pytest.param([refused(500, "boom"), TEXT], True,
                     [f"slot free {ANSWER} lookup", ANSWER], id="retried"),
    ],
)
async def test_only_the_first_answer_asks_again(monkeypatch, script, enabled, turns):
    """New interface. Every turn of one session, and what each made the server see."""
    _assert_a_loop_has_facts()
    ollama = LoadingServer(monkeypatch, *script, enabled=enabled)
    loop = make_loop(ollama.provider, model="m")
    loop.start_facts(Config(provider="local", driver="ollama", model="m"))
    await loop.facts.wait(loop.facts.snapshot.epoch)
    assert loop.facts.snapshot.limits.window == 32768

    seen = []
    for number in range(len(turns)):
        start = len(ollama.trace)
        await _turn(loop, ollama, cancel=script[0] == "parked" and number == 0)
        seen.append(" ".join(ollama.trace[start:]))

    assert seen == turns
    assert loop.facts.snapshot.limits.window == 4096
    await loop.facts.aclose()


@pytest.mark.asyncio
async def test_an_early_answer_replaces_an_open_lookup(monkeypatch):
    """New interface. The first lookup is still open when the reply is complete: the second one's
    figure stands, also after the first is let go."""
    _assert_a_loop_has_facts()
    ollama = LoadingServer(monkeypatch, TEXT)
    ollama.first_lookup.clear()
    loop = make_loop(ollama.provider, model="m")
    loop.start_facts(Config(provider="local", driver="ollama", model="m"))

    await _turn(loop)
    ollama.first_lookup.set()
    await _turn(loop)

    assert ollama.trace.count("lookup") == 2
    assert loop.facts.snapshot.limits.window == 4096
    await loop.facts.aclose()


@pytest.mark.asyncio
async def test_a_profile_named_ollama_is_not_one(monkeypatch):
    """New interface. An OpenAI server's figure does not change with the first request."""
    _assert_a_loop_has_facts()
    listing = httpx2.Response(200, json={"object": "list", "data": [
        {"id": "m", "object": "model", "created": 0, "owned_by": "x", "context_window": 8192}]})
    server = ChatServer(httpx2, lambda body: stream_ok("openai"), listing=listing)
    patch_openai(monkeypatch, server)
    loop = make_loop(wrap(make_provider("openai")), model="m")
    loop.start_facts(Config(provider="ollama", driver="openai", model="m"))

    for _ in range(2):
        await _turn(loop)

    assert (len(server.chats), len(server.lookups)) == (2, 1)
    assert loop.facts.snapshot.limits.window == 8192
    await loop.facts.aclose()


@pytest.mark.asyncio
async def test_reply_before_tool_and_fresh_each_iteration():
    """New interface. The callback and the tool of a reply read that reply's own facts, and the next
    reply starts from nothing, here one of a plugin whose chunks are older than the facts."""
    _assert_a_loop_has_facts()
    reported = Usage(900, 20, 5, 300, Stop.TOOL_CALLS, 1234)
    nothing = Usage(None, None, None, None, None)
    usage = {"prompt_tokens": 900, "completion_tokens": 20, "total_tokens": 920}
    asks = chunk(usage=usage, calls=[delta("c1", "read_file", '{"file_path": "a.py"}')])
    asks.facts = reported
    cut = chunk("half")
    cut.facts = Usage(1, 1, 1, 1, None)
    provider = ScriptedProvider(
        [asks],
        [SimpleNamespace(content="done", reasoning="", tool_calls=[], usage=None)],
        [cut, RuntimeError("cut off")],
    )
    seen: list = []

    def note(reader: str) -> None:
        snapshot = loop.facts.snapshot
        seen.append((reader, snapshot.reply, snapshot.reply_revision))

    class Registry(RecordingRegistry):
        def execute(self, name, arguments):
            note("tool")
            return super().execute(name, arguments)

    loop = make_loop(
        provider, registry=Registry(),
        callbacks=RecordingCallbacks(raises={"on_token_usage": lambda total: note("callback")}),
    )
    await loop.run()

    assert seen == [("callback", reported, 1), ("tool", reported, 1), ("callback", nothing, 2)]
    assert loop.total_tokens == 920
    counted = loop.conversation.snapshot.measured
    assert (counted.prompt_tokens, counted.request_chars) == (900, 1234)
    # A reply that breaks off is no reply.
    await loop.run()
    assert loop.outcome.status == "failed"
    assert (loop.facts.snapshot.reply, loop.facts.snapshot.reply_revision) == (nothing, 2)


@pytest.mark.asyncio
async def test_a_reply_is_known_to_its_first_callback():
    """Baseline regression: the callback that closes a reply's reasoning still reads the reply
    before, and one that fails there leaves that one on record."""
    asks = chunk(calls=[delta("c1", "read_file", '{"file_path": "a.py"}')])
    asks.facts = Usage(100, 5, None, None, None)
    answer = [chunk("done"), chunk(reasoning="and one more thought")]
    answer[-1].facts = Usage(300, 9, None, None, None)
    seen = []

    def stop() -> None:
        reply = loop.facts.snapshot.reply
        seen.append((history(loop)[-1]["role"], reply and reply.prompt_tokens))
        if history(loop)[-1].get("content") == "done":
            raise RuntimeError("no screen")

    provider = ScriptedProvider([asks], answer)
    loop = make_loop(provider, callbacks=RecordingCallbacks(raises={"on_thinking_stop": stop}))
    await loop.run()

    assert (loop.outcome.status, loop.outcome.stage) == ("failed", "ui")
    assert seen[-1] == ("assistant", 300)
    assert loop.facts.snapshot.reply.prompt_tokens == 300
    # This driver says nothing of the length of its request: the loop measured it as it was sent.
    measured = loop.conversation.snapshot.measured
    assert (measured.prompt_tokens, measured.request_chars) == (
        300, rendered_chars(provider.requests[1], provider.schemas[1])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["openai", "deepseek"])
@pytest.mark.parametrize("prepare", [lambda inner: inner, wrap], ids=["bare", "wrapped"])
async def test_leaving_a_reply_closes_its_response(monkeypatch, driver, prepare):
    """Baseline regression: a turn that ends in the middle of a reply leaves the response open until
    the garbage collector finds it. The server here never ends the reply."""
    body = HeldBody(OPENAI_SSE.partition("data: [DONE]")[0].encode(), b"")
    reply = httpx2.Response(200, stream=body, headers={"content-type": "text/event-stream"})
    patch_openai(monkeypatch, ChatServer(httpx2, reply))
    provider = prepare(make_provider(driver))
    loop = make_loop(
        provider, callbacks=RecordingCallbacks(raises={"on_assistant_content": RuntimeError("no screen")})
    )
    await loop.run()

    assert (loop.outcome.stage, body.closed) == ("ui", True)

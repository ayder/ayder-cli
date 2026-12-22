"""One summary, asked of the model in use (Context 2, step 10, A9, A13, A14, A32, R4, R5).

The engine in ``ayder_cli/context`` only knows that a summary can be asked for. These tests run the
bridge that asks, over the drivers' real clients where the wire matters. The commit before this
step has no such bridge, and every test fails there for it.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
from math import ceil, floor
from types import ModuleType

import ollama
import pytest
from loguru import logger

from ayder_cli.context.conversation import Conversation
from ayder_cli.context.facts import Limits, Usage
from ayder_cli.providers.base import NormalizedStreamChunk, rendered_chars
from ayder_cli.providers.facts_session import FactsSession
from tests.context.kit import answered, ask
from tests.loops.test_facts_lifecycle import LoadingServer
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.providers.facts_suite import MODEL, TOOLS
from tests.providers.ollama_http import call, event

MARKUP = "<function=read_file><parameter=file_path>a.py</parameter></function>"
OPTIONS = {"max_context_tokens": 8192, "stop_sequences": ["END"]}


def _bridge() -> ModuleType:
    name = "ayder_cli.application.context_runtime"
    assert importlib.util.find_spec(name), "nothing asks the model in use for a summary"
    return importlib.import_module(name)


def _talk(turns: int = 1) -> Conversation:
    conversation = Conversation("Be brief.", ("p", MODEL))
    for _ in range(turns):
        ask(conversation, "What does a.py do? " + "x" * 400)
        answered(conversation, "It prints a letter. " + "y" * 400)
    return conversation


def _runtime(provider, conversation: Conversation, *, driver: str | None = None, **more):
    """The bridge over ``provider``; what the user is told is kept in ``.told``."""
    bridge = _bridge()
    target = bridge.Target(provider, MODEL, TOOLS, OPTIONS)
    facts, told = FactsSession(provider, MODEL, driver=driver), []
    runtime = bridge.ContextRuntime(conversation, facts, lambda: target, tell=told.append, **more)
    runtime.told = told
    facts.start()
    return runtime


@pytest.fixture
def events():
    """The fields of every compaction event that reaches a sink."""
    seen: list[dict] = []
    known = {"channel", "schema_version", "evt"}
    sink = logger.add(
        lambda message: seen.append(
            {k: v for k, v in message.record["extra"].items() if k not in known}
        ),
        level="TRACE", filter=lambda record: record["extra"].get("evt") == "context_compaction",
    )
    yield seen
    logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protocol, text, called, visible",
    [
        pytest.param("ollama", "", True, None, id="native-calls-alone"),
        pytest.param("ollama", "It prints ğ.", True, "It prints ğ.", id="native-text-and-calls"),
        pytest.param("xml", MARKUP, False, None, id="markup-alone"),
        pytest.param(
            "xml", f"<think>a plan</think>It prints ğ.\n{MARKUP}", False, "It prints ğ.",
            id="text-and-markup",
        ),
    ],
)
async def test_summary_filters_markup_and_preserves_wire(
    monkeypatch, events, protocol, text, called, visible
):
    """New interface. The summary is what a user would see of the reply. Its request is the next
    ordinary one and one more message, and its answer has the server's window looked up again, once
    the slot is free."""
    calls = [call("read_file", {"file_path": "a.py"})] if called else None
    counted = {"prompt_eval_count": 300, "eval_count": 5}
    last = event(text, calls=calls or (), done=True, done_reason="stop", **counted)
    server = LoadingServer(monkeypatch, last, protocol=protocol, attempts=1)
    server.opening = ""
    conversation = _talk()
    runtime = _runtime(server.provider, conversation, driver="ollama", session_id="s", run_id=7)
    before = conversation.snapshot

    await runtime.compact()

    assert server.trace[:5] == ["slot", "lookup", "closed", "free", "lookup"], server.trace
    assert conversation.snapshot.served.loaded == 4096
    async for _ in runtime.target().stream(before.view()):
        pass
    summary, ordinary = server.server.chats
    asked = summary["messages"].pop()
    assert asked["role"] == "user" and "summary" in asked["content"]
    assert summary == ordinary
    assert summary["options"] == {"num_ctx": 8192, "stop": ["END"]}

    now, status = conversation.snapshot, "done" if visible else "failed"
    assert (now.checkpoint and now.checkpoint.summary) == visible
    assert (len(now), now.follows(before)) == (2, True)  # neither the reply nor a result is in it
    [told], [noted] = runtime.told, events
    # The server counted 300 tokens for the summary's request.
    size, left = (round(runtime.budget.size(s.view())) for s in (before, now))
    assert left < size < 300 if visible else left == size < 300
    assert told == (
        f"Context compacted: ~{size} → ~{left} tokens." if visible
        else "The context was not compacted. The model wrote no summary."
    )
    assert noted == {
        "before": size, "after": left, "covered": 2 if visible else 0, "status": status, "session_id": "s", "run_id": 7,
    }
    await runtime.facts.aclose()


@pytest.mark.asyncio
async def test_summary_without_figures(events):
    """New interface. A plugin's older driver counts nothing and renders nothing for the engine."""
    provider = ScriptedProvider([chunk("It prints "), chunk("ğ.")])
    conversation = _talk()
    runtime = _runtime(provider, conversation, session_id="s")

    await runtime.compact()
    await runtime.compact()

    assert conversation.snapshot.checkpoint.summary == "It prints ğ."
    assert conversation.snapshot.measured is None
    assert (provider.calls, provider.schemas) == (1, [TOOLS])
    assert runtime.told == ["Context compacted: — → — tokens.", "There is nothing to compact."]
    assert [(e["before"], e["after"], e["status"], "run_id" in e) for e in events] == [
        (None, None, "done", False), (None, None, "nothing", False),
    ]
    await runtime.facts.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True], ids=["provider-error", "cancelled"])
async def test_summary_aborts_on_provider_failure(monkeypatch, events, cancelled):
    """New interface. Half a summary is none: the failure or the cancellation goes to whoever asked,
    the stream is closed and its slot free."""
    server = LoadingServer(
        monkeypatch, "parked" if cancelled else {"error": "out of memory"}, enabled=False
    )
    conversation = _talk()
    before = conversation.snapshot
    runtime = _runtime(server.provider, conversation, driver="ollama", session_id="s")

    task = asyncio.create_task(runtime.compact())
    if cancelled:
        await server.parked.wait()
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ollama.ResponseError):
        await task

    assert server.trace == ["slot", "lookup", "closed", "free"]
    assert (conversation.snapshot, len(server.server.chats)) == (before, 1)
    assert runtime.told == ["The compaction was interrupted."]
    assert [e["status"] for e in events] == ["interrupted"]
    await runtime.facts.aclose()


class Anonymous:
    """A driver of its own kind: it renders ``scale`` characters for each one, and answers its one
    lookup when it is told to."""

    def __init__(self, scale: int) -> None:
        self.scale, self.window = scale, 0
        self.answer = asyncio.Event()
        self.requests: list[list[dict]] = []

    def request_chars(self, model, messages, tools=None, options=None) -> int:
        return self.scale * rendered_chars(messages, tools)

    async def limits(self, model) -> Limits:
        await self.answer.wait()
        return Limits(self.window, None, None, {"window": "its own"})

    async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        self.requests.append(messages)
        yield NormalizedStreamChunk(content="It prints ğ.")


@pytest.mark.asyncio
async def test_two_anonymous_drivers():
    """New interface. The same conversation goes to two drivers. What becomes of it follows from
    each one's figures, once they are there, and from nothing else about the driver."""
    small, large = Anonymous(1), Anonymous(3)
    runtimes = [_runtime(driver, _talk(turns=4)) for driver in (small, large)]
    for runtime in runtimes:
        view = runtime.conversation.snapshot.view()
        counted = Usage(1000, 5, None, None, None, request_chars=runtime.target().chars(view))
        runtime.conversation.measure(counted, 0, runtime.conversation.revision)
        ask(runtime.conversation, "And b.py?")
    size, same = (r.budget.size(r.conversation.snapshot.view()) for r in runtimes)
    assert size == same
    small.window, large.window = floor(size) - 1, ceil(size) + 5  # the longest reply had 5 tokens

    large_view = runtimes[1].conversation.snapshot.view()
    small.answer.set()
    waiting = asyncio.create_task(runtimes[1].requests.prepare())
    verdict = await runtimes[0].requests.prepare()
    assert (verdict.next.value, verdict.reason) == ("send", "")
    assert (runtimes[1].facts.is_waiting(waiting), large.requests) == (True, [])
    large.answer.set()
    assert (await waiting).next.value == "send"

    assert [runtime.budget.window for runtime in runtimes] == [small.window, large.window]
    assert (len(small.requests) > 0, large.requests) == (True, [])
    # A piece of the same view: with the instruction, not all of it fits.
    assert small.requests[0][:-1] == large_view[: len(small.requests[0]) - 1]
    for runtime in runtimes:
        await runtime.facts.aclose()

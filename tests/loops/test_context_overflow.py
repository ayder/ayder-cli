"""A request the server refuses for its length ends the turn, once (Context 1, step 10, R4), unless
there is something to compact.

The user sees one line: the server's figures, or its message where it names none. A partial reply
that was shown is announced on that same line. The log has one fixed warning and nothing the server
wrote, because a refusal is an expected outcome. oMLX refuses for its memory, below the window that
its model list names: that is a refusal for length too.

Kind: baseline regression. Environment: local-faked (the real SDK clients over a mock transport).
Layer: unit.
"""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest

from ayder_cli.loops.chat_loop import TurnOutcome
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.conversations import history
from tests.loops.turn_fakes import TURN_TIMEOUT, make_loop
from tests.providers import ollama_http
from tests.providers.facts_suite import ChatServer, make_provider, wrap
from tests.providers.llm_http_fakes import (
    OMLX_EXCEEDED,
    OMLX_STOPPED_TEXT,
    RecordingSleep,
    Script,
    omlx_stream,
    patch_openai,
    status,
)
from tests.providers.ollama_http import OllamaServer

NOTICE = "The partial reply above was not saved."
CANARY = "sk-canary-0123456789"
PREFIX = "Error: the request is too long for the model: "
# What a server may add: line breaks and text that must not reach the log.
TAIL = f"\r\n  key {CANARY}\nsee the docs"
FLAT_TAIL = f" key {CANARY} see the docs"

COMBINED = "This model's maximum context length is 8192 tokens. However, you requested 9000 tokens"
NUMBERED = "request (8215 tokens) exceeds the available context size (4096 tokens), try increasing it"
UNNUMBERED = (
    "the prompt is longer than the context length currently available to the model; shorten the "
    "prompt, adjust the context length in settings, or use a model with a longer context length"
)


def _openai(monkeypatch, message: str, *, after_text: bool):
    error = {"message": message + TAIL, "code": "context_length_exceeded"}
    if after_text:
        head = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m"}
        call = {"index": 0, "id": "call_1", "type": "function",
                "function": {"name": "bash", "arguments": '{"command": "tou'}}
        events = [
            {**head, "choices": [{"index": 0, "delta": {"content": "yarım"}, "finish_reason": None}]},
            {**head, "choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}]},
            {"error": error},
        ]
        reply = httpx2.Response(
            200, headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(e)}\n\n" for e in events),
        )
    else:
        reply = status(400, {"error": error})
    script = Script([reply])
    patch_openai(monkeypatch, script)
    return make_provider("openai"), script


def _ollama(monkeypatch, message: str, *, after_text: bool):
    reply = ollama_http.refused(400, message + TAIL)
    if after_text:
        reply = ollama_http.stream(
            ollama_http.event("yarım"),
            ollama_http.event(calls=[ollama_http.call("bash", {"command": "touch x"})]),
            {"error": message + TAIL},
        )
    server = OllamaServer(reply).patch(monkeypatch)
    return make_provider("ollama", chat_protocol="ollama"), server


@pytest.mark.asyncio
@pytest.mark.parametrize("after_text", [False, True], ids=["before-text", "after-text"])
@pytest.mark.parametrize(
    "build, message, shown",
    [
        pytest.param(_openai, COMBINED, "the prompt and the requested reply come to 9000 tokens, "
                     "and the limit is 8192.", id="openai-combined"),
        pytest.param(_openai, "Too many\ntokens.", f"Too many tokens.{FLAT_TAIL}.",
                     id="openai-unnumbered"),
        pytest.param(_ollama, NUMBERED, "what every request carries, ~4,303 tokens, fills the "
                     "4,096-token context.", id="ollama-numbered"),
        pytest.param(_ollama, UNNUMBERED, f"{UNNUMBERED}{FLAT_TAIL}.", id="ollama-unnumbered"),
    ],
)
async def test_refusal_reported_once(
    monkeypatch, loguru_caplog, build, message, shown, after_text
):
    """Baseline regression: the refusal is an ordinary ``llm`` failure. It is logged as an error
    with a traceback, and its line breaks and the notice make it several lines."""
    provider, server = build(monkeypatch, message, after_text=after_text)
    loop = make_loop(wrap(provider))
    line = PREFIX + shown + (f" {NOTICE}" if after_text else "")

    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)

    assert loop.outcome == TurnOutcome("failed", "context_overflow", line, reported=True)
    assert loop.cb.system == [line]
    assert len(line.splitlines()) == 1

    problems = loguru_caplog.at_level("WARNING")
    assert (problems.messages, problems.channels) == (
        ["Chat turn refused: the request is too long for the model"], {"llm"}
    )
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []
    assert CANARY not in str([(r["message"], r["extra"]) for r in loguru_caplog.records])

    # Nothing of the reply is kept or run, and the item its call opened is closed once.
    assert [m["role"] for m in history(loop)] == ["system", "user"]
    assert loop.registry.calls == []
    assert [len(ends) for ends in loop.cb.completes_by_key().values()] == [1] * after_text
    sent = [r for r in server.requests if r.url.path.endswith(("/api/chat", "/chat/completions"))]
    assert len(sent) == 1


# ---- oMLX's memory guard -------------------------------------------------------------------------

SYSTEM = {"role": "system", "content": "sys"}
LONG = "alpha beta gamma delta " * 2250  # 9,000 words
EARLIER = [SYSTEM, {"role": "user", "content": LONG}, {"role": "assistant", "content": "ready"}]
PROMPT = {"role": "user", "content": f"{LONG}And now the second text."}
SUMMARY = "The user sent a long text of four Greek letters."


def _streamed(text: str, prompt_tokens: int) -> httpx2.Response:
    head = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m"}
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": 12,
             "total_tokens": prompt_tokens + 12}
    events = [
        {**head, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]},
        {**head, "choices": [], "usage": usage},
    ]
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"},
        text="".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n",
    )


async def _omlx_loop(monkeypatch, messages: list[dict], *replies: httpx2.Response):
    """A loop on an oMLX server whose model list names a window far above what its memory holds."""
    listing = httpx2.Response(200, json={"object": "list", "data": [
        {"id": "m", "object": "model", "created": 0, "owned_by": "omlx", "max_model_len": 262144}]})
    server = ChatServer(httpx2, *replies, listing=listing)
    patch_openai(monkeypatch, server)
    loop = make_loop(
        RetryingProvider(make_provider("openai"), RetryConfig(), sleep=RecordingSleep()),
        model="m", messages=messages,
    )
    loop.facts.start()
    await loop.facts.wait(loop.facts.snapshot.epoch)
    assert loop.facts.snapshot.limits.window == 262144
    return loop, server


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal, shown_as", [
    pytest.param(lambda: status(400, OMLX_EXCEEDED), None, id="refused"),
    pytest.param(omlx_stream, "on_thinking_content", id="stopped-while-thinking"),
    pytest.param(lambda: omlx_stream(field="content"), "on_assistant_content", id="stopped-in-reply"),
])
async def test_omlx_refusal_recovers(monkeypatch, refusal, shown_as):
    """Baseline regression: the memory guard's refusal is an ordinary error, so the turn fails
    after one request and the prompt stays in the way of the next."""
    loop, server = await _omlx_loop(
        monkeypatch, [*EARLIER, PROMPT], refusal(), _streamed(SUMMARY, 9400), _streamed("done", 9100)
    )

    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)

    assert loop.outcome == TurnOutcome("completed"), loop.cb.system
    refused, summary, again = (body["messages"] for body in server.chats)
    assert refused == [*EARLIER, PROMPT]
    assert summary[:3] == EARLIER and PROMPT not in summary
    system, covering, prompt = again
    assert (system, prompt) == (SYSTEM, PROMPT)
    assert SUMMARY in covering["content"] and LONG not in covering["content"]

    compacted, *rest = loop.cb.system
    assert compacted.startswith("Context compacted: ")
    assert rest == [NOTICE] * (shown_as == "on_assistant_content")
    stopped = [args for name, args in loop.cb.of("on_thinking_content", "on_assistant_content")
               if name == shown_as and args != ("done",)]
    assert stopped == [(text,) for text in OMLX_STOPPED_TEXT] * (shown_as is not None)
    assert loop.cb.of("on_assistant_content")[-1][1] == ("done",)

    # The stopped reply is neither kept nor sent, and the window in use is still the list's.
    assert [(m["role"], m["content"]) for m in history(loop)[3:]] == [
        ("user", PROMPT["content"]), ("assistant", "done")]
    assert OMLX_STOPPED_TEXT[1] not in json.dumps([summary, again])
    assert loop.context.reading().limits.window == 262144
    await loop.facts.aclose()


@pytest.mark.asyncio
async def test_omlx_refused_prompt_leaves_the_view(monkeypatch):
    """Baseline regression: with nothing to compact the turn fails as any error does, and the next
    request carries the refused prompt again."""
    loop, server = await _omlx_loop(
        monkeypatch, [SYSTEM, PROMPT], status(400, OMLX_EXCEEDED), _streamed("done", 20)
    )

    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)

    line = PREFIX + OMLX_EXCEEDED["error"]["message"]
    assert loop.outcome == TurnOutcome("failed", "context_overflow", line, reported=True)
    assert loop.cb.system == [line]
    assert len(server.chats) == 1

    loop.conversation.ask("A short question?")
    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)

    assert loop.outcome == TurnOutcome("completed")
    assert server.chats[1]["messages"] == [
        SYSTEM, {"role": "user", "content": "A short question?"}]
    assert len(server.chats) == 2
    await loop.facts.aclose()


@pytest.mark.asyncio
async def test_a_refused_summary_shows_no_room_for_it(monkeypatch):
    """Baseline regression: the server refuses the summary request too, and the line about the
    messages that a note replaces says that ~252,000 of 262,144 tokens were left for a summary."""
    loop, server = await _omlx_loop(
        monkeypatch, EARLIER[:2], _streamed("ready", 9400), status(400, OMLX_EXCEEDED),
        status(400, OMLX_EXCEEDED), _streamed("done", 20),
    )
    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)
    loop.conversation.ask(PROMPT["content"])
    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)

    assert loop.outcome.stage == "context_overflow"
    note = loop.conversation.snapshot.checkpoint.text
    for text in (loop.outcome.message, note):
        assert "ot summarized, for its length: " in text and "characters, ~9," in text
        assert "262,144" not in text and "left for a summary" not in text

    loop.conversation.ask("A short question?")
    await asyncio.wait_for(loop.run(), TURN_TIMEOUT)
    assert loop.outcome == TurnOutcome("completed")
    assert "ot summarized, for its length: " in json.dumps(server.chats[-1]["messages"])
    await loop.facts.aclose()

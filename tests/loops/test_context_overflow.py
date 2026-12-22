"""A request the server refuses for its length ends the turn, once (Context 1, step 10, R4).

The user sees one line: the server's figures, or its message where it names none. A partial reply
that was shown is announced on that same line. The log has one fixed warning and nothing the server
wrote, because a refusal is an expected outcome.

Kind: baseline regression. Environment: local-faked (the real SDK clients over a mock transport).
Layer: unit.
"""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest

from ayder_cli.loops.chat_loop import TurnOutcome
from tests.conversations import history
from tests.loops.turn_fakes import TURN_TIMEOUT, make_loop
from tests.providers import ollama_http
from tests.providers.facts_suite import make_provider, wrap
from tests.providers.llm_http_fakes import Script, patch_openai, status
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

"""The caps and stop sequences of a request, on each driver's wire (Context 2, step 8).

A call's options are the only place a driver reads them from. An option that is not there is not
sent, except Claude's reply cap: the API requires one, so the driver waits for the model's own
maximum, before the request takes a slot or starts a timer.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio

import pytest

from ayder_cli.providers.base import provider_request_chars
from tests.providers.facts_suite import (
    MESSAGES,
    MODEL,
    MODES,
    TOOLS,
    chars,
    collect,
    make_provider,
    wrap,
)
from tests.providers.llm_http_fakes import anthropic_model
from tests.providers.ollama_http import OllamaServer, event, stream
from tests.providers.test_claude_limits import HeldModels, RecordingSlots, _caps, _claude
from tests.providers.test_driver_facts import (
    GOOGLE_REPLIES,
    OPENAI_REPLIES,
    _google_reply,
    _google_server,
    _openai_reply,
    _openai_server,
)

both_modes = pytest.mark.parametrize("mode", MODES)
CAPPED = {"max_context_tokens": 8192, "max_output_tokens": 1024, "stop_sequences": ["END"]}


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("path", ["native", "xml", "fallback"])
async def test_ollama_profile_options(monkeypatch, path, mode):
    """Baseline regression: the server is told none of a profile's caps, and no stop sequence.
    What counts as the request's length is the same with them and without."""
    broken = stream({"error": "XML syntax error on line 1: unexpected EOF"})
    done = stream(event("ok", done=True, done_reason="stop"))

    async def sent(options: dict | None) -> list[dict]:
        server = OllamaServer(*([broken, done] if path == "fallback" else [done]))
        with pytest.MonkeyPatch.context() as patched:
            server.patch(patched)
            provider = make_provider(
                "ollama", base_url="http://ollama.test",
                chat_protocol="xml" if path == "xml" else "ollama",
            )
        predicted = provider_request_chars(provider, MODEL, MESSAGES, TOOLS, options)
        out = await collect(provider, mode, options=options)
        assert (out.text, out.error) == ("ok", None)
        assert predicted == chars(*server.chats[0]["messages"], *server.chats[0].get("tools", []))
        return [
            {key: body.get(key) for key in ("options", "truncate", "shift", "keep_alive")}
            for body in server.chats
        ]

    kept = {"truncate": False, "shift": False, "keep_alive": -1}
    attempts = 2 if path == "fallback" else 1
    assert {
        "all three": await sent(CAPPED),
        "context cap": await sent({"max_context_tokens": 8192}),
        "reply cap": await sent({"max_output_tokens": 1024}),
        "none": await sent({}),
        "no options": await sent(None),
        "the old name": await sent({"num_ctx": 65536}),
    } == {
        name: [{"options": options, **kept}] * attempts
        for name, options in {
            "all three": {"num_ctx": 8192, "num_predict": 1024, "stop": ["END"]},
            "context cap": {"num_ctx": 8192},
            "reply cap": {"num_predict": 1024},
            "none": None,
            "no options": None,
            "the old name": None,
        }.items()
    }


@pytest.mark.asyncio
@both_modes
async def test_profile_output_on_wire(monkeypatch, mode):
    """Baseline regression: Gemini sends the figure it was built with, in a stream alone, and not
    the request's. OpenAI and DeepSeek name the cap differently, and send none where none is set."""
    built_with = {"max_output_tokens": 77}

    async def openai(driver: str, options: dict) -> dict:
        with pytest.MonkeyPatch.context() as patched:
            server = _openai_server(patched, _openai_reply(OPENAI_REPLIES[0]))
            provider = make_provider(driver, **built_with)
        assert (await collect(provider, mode, options=options)).error is None
        [body] = server.chats
        return {key: body[key] for key in ("max_completion_tokens", "max_tokens") if key in body}

    async def google(options: dict) -> int | None:
        with pytest.MonkeyPatch.context() as patched:
            server = _google_server(patched, _google_reply(GOOGLE_REPLIES[2], mode))
            provider = make_provider("google", base_url=None, **built_with)
        assert (await collect(provider, mode, options=options)).error is None
        [body] = server.chats
        return body.get("generationConfig", {}).get("maxOutputTokens")

    cap = {"max_output_tokens": 1024}
    assert {
        "openai": [await openai("openai", options) for options in (cap, {})],
        "deepseek": [await openai("deepseek", options) for options in (cap, {})],
        "google": [await google(options) for options in (cap, {})],
    } == {
        "openai": [{"max_completion_tokens": 1024}, {}],
        "deepseek": [{"max_tokens": 1024}, {}],
        "google": [1024, None],
    }


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off", "nested"])
async def test_claude_uses_call_options(mode, wrapper):
    """Baseline regression: the request carries the cap the driver was built with, and not its own.
    With one of its own it needs no lookup."""
    server, provider = _claude(anthropic_model(max_tokens=64000), max_output_tokens=77)
    if wrapper == "nested":
        provider = wrap(provider)
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper != "retry-off")

    first = await collect(provider, mode, options={"max_output_tokens": 2048})
    lookups = len(server.lookups)
    second = await collect(provider, mode, options={})

    assert (first.error, second.error) == (None, None)
    assert (_caps(server), lookups, len(server.lookups)) == ([2048, 64000], 0, 1)


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("answer", ["maximum", "nothing"])
async def test_pending_claude_maximum(mode, answer):
    """Preservation: without a cap the request waits for the model's maximum and holds no slot
    meanwhile. It is sent with that maximum, or not at all when the server names none."""
    trace: list[str] = []
    models = HeldModels(
        anthropic_model(max_tokens=64000) if answer == "maximum" else anthropic_model(), trace
    )
    server, driver = _claude(models)
    slots = RecordingSlots(trace)
    request = asyncio.create_task(collect(wrap(driver, slots=slots), mode))
    await models.entered.wait()

    async with slots.hold():  # the only one: another request may have it now
        assert not server.chats
    models.release.set()
    out = await request

    if answer == "maximum":
        assert (out.text, _caps(server), trace) == ("ok", [64000], ["lookup", "slot", "slot"])
    else:
        assert "Set max_output_tokens" in str(out.error)
        assert (server.chats, trace) == ([], ["lookup", "slot"])
    assert slots.in_use == 0

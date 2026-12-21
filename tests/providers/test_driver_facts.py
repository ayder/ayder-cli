"""Every built-in driver reports the same facts about a request and a model (Context 1).

One suite for all drivers, and the blueprint for a new one: implement the interface, add its
replies here, pass. Each reply runs through the real SDK client over a scripted transport, streamed
and not, bare and inside the retry wrapper. No fixture here was recorded byte for byte: a note
names the server where the figures in it were measured.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx2
import openai
import pytest

from ayder_cli.context.facts import ContextOverflow, Limits, Stop, Usage
from ayder_cli.providers.base import provider_limits, provider_request_chars
from tests.providers.facts_suite import (
    MESSAGES,
    MODEL,
    MODES,
    TOOLS,
    ChatServer,
    HeldBody,
    Reply,
    chars,
    collect,
    make_provider,
    run_between,
    wrap,
)
from tests.providers.llm_http_fakes import patch_openai

CONSTRUCTED = "SDK-constructed"
READ = ("read_file", {"file_path": "a.py"})
LIST = ("file_explorer", {"path": "."})
UNKNOWN = Limits(None, None, None, {})

both_wrappings = pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
both_modes = pytest.mark.parametrize("mode", MODES)


async def check_reply(
    provider: Any, reply: Reply, mode: str, sent: Callable[[], list], parts: list,
) -> None:
    """Run ``reply`` and compare everything the driver made of it.

    ``parts`` are the request parts this driver must send, written out by the test. ``sent`` gives
    the parts that reached the server, one list per chat request.
    """
    preflight = provider_request_chars(provider, MODEL, MESSAGES, TOOLS)
    out = await collect(provider, mode)

    assert out.error is None
    assert (out.text, out.reasoning, out.calls) == (reply.text, reply.reasoning, list(reply.calls))
    assert len(set(out.ids)) == len(reply.calls) and all(out.ids)
    old = list(reply.old_stream) if mode == "stream" else [reply.old_chat] * bool(reply.old_chat)
    assert out.old == old
    assert sent() == [parts]
    assert out.facts == [replace(reply.usage, request_chars=chars(*parts))]
    assert preflight == chars(*parts)


async def check_refusal(
    provider: Any, mode: str, parts: list, *, message: str, window: int | None = None,
    request: int | None = None, prompt_only: bool = True, text: str = "",
) -> None:
    """Run one refused request and compare the exception it ends with."""
    out = await collect(provider, mode)

    assert out.text == text
    assert type(out.error) is ContextOverflow
    assert str(out.error) == message
    assert (out.error.window, out.error.request) == (window, request)
    assert out.error.request_is_prompt_only is prompt_only
    assert out.error.request_chars == chars(*parts)
    assert out.facts == []


# -- OpenAI and DeepSeek: chat completions over SSE ------------------------------------------------

openai_drivers = pytest.mark.parametrize("driver", ["openai", "deepseek"])


def _event(delta=None, finish=None, usage=None) -> dict:
    """One stream event; without a delta it is the choice-less trailer that carries the usage."""
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": choices, "usage": usage}


def _sse(*events: dict, done: bool = True) -> bytes:
    lines = [json.dumps(e, ensure_ascii=False) for e in events] + ["[DONE]"] * done
    return "".join(f"data: {line}\n\n" for line in lines).encode()


def _sse_response(body) -> httpx2.Response:
    kind = {"stream": body} if isinstance(body, HeldBody) else {"content": body}
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, **kind)


def _call(index, call_id=None, name=None, arguments="") -> dict:
    function = {"arguments": arguments} | ({"name": name} if name else {})
    call = {"index": index, "function": function}
    return call | ({"id": call_id, "type": "function"} if call_id else {})


def _whole(finish, usage, text=None, reasoning=None, calls=()) -> dict:
    message = {"role": "assistant", "content": text}
    if reasoning:
        message["reasoning_content"] = reasoning
    if calls:
        message["tool_calls"] = [
            {"id": f"call_{n}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}
            for n, (name, arguments) in enumerate(calls)
        ]
    return {"id": "c", "object": "chat.completion", "created": 0, "model": "m", "usage": usage,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}]}


def _tokens(prompt, completion, *, cached=None, reasoning=None, **more) -> dict:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion,
             "total_tokens": prompt + completion, **more}
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return usage


_OMLX = _tokens(29179, 1, cached=29175)
_DEEPSEEK = _tokens(2332, 9, cached=2176, prompt_cache_hit_tokens=2176,
                    prompt_cache_miss_tokens=156)
_PLAIN = _tokens(120, 8)
_ZERO = _tokens(120, 8, cached=0, reasoning=0)
_RUNNING = [_tokens(50, 4, cached=32, reasoning=3), _tokens(50, 9, cached=32, reasoning=7)]
_TWO_CALLS = (
    _event({"tool_calls": [_call(0, "call_0", "read_file", '{"file_path": ')]}),
    _event({"tool_calls": [_call(1, "call_1", "file_explorer", '{"path": ')]}),
    _event({"tool_calls": [_call(0, arguments='"a.py"}')]}),
    _event({"tool_calls": [_call(1, arguments='"."}')]}),
)

OPENAI_REPLIES = [
    Reply("stop-then-usage", f"{CONSTRUCTED}, figures measured on oMLX",
          Usage(29179, 1, None, 29175, Stop.END), text="ok",
          stream=[_event({"content": "ok"}, "stop"), _event(usage=_OMLX)],
          whole=_whole("stop", _OMLX, "ok"),
          old_stream=({"total_tokens": 29180},), old_chat={"total_tokens": 29180}),
    Reply("cached-count-sent-twice", f"{CONSTRUCTED}, figures measured on DeepSeek",
          Usage(2332, 9, None, 2176, Stop.END), text="tamam", reasoning="hmm",
          stream=[_event({"reasoning_content": "hmm"}), _event({"content": "tamam"}),
                  _event({"content": ""}, "stop", _DEEPSEEK)],
          whole=_whole("stop", _DEEPSEEK, "tamam", "hmm"),
          old_stream=({"total_tokens": 2341},), old_chat={"total_tokens": 2341}),
    Reply("no-details", CONSTRUCTED, Usage(120, 8, None, None, Stop.END), text="ok",
          stream=[_event({"content": "ok"}), _event({}, "stop"), _event(usage=_PLAIN)],
          whole=_whole("stop", _PLAIN, "ok"),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("reported-zero", CONSTRUCTED, Usage(120, 8, 0, 0, Stop.END), text="ok",
          stream=[_event({"content": "ok"}, "stop"), _event(usage=_ZERO)],
          whole=_whole("stop", _ZERO, "ok"),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("running-counts", CONSTRUCTED, Usage(50, 9, 7, 32, Stop.END), text="ok", reasoning="hm",
          stream=[_event({"reasoning_content": "hm"}, usage=_RUNNING[0]),
                  _event({"content": "ok"}, "stop", _RUNNING[1])],
          whole=_whole("stop", _RUNNING[1], "ok", "hm"),
          old_stream=({"total_tokens": 54}, {"total_tokens": 59}), old_chat={"total_tokens": 59}),
    Reply("no-usage", CONSTRUCTED, Usage(None, None, None, None, Stop.END), text="ok",
          stream=[_event({"content": "ok"}, "stop")], whole=_whole("stop", None, "ok")),
    Reply("unknown-stop", CONSTRUCTED, Usage(120, 8, None, None, Stop.OTHER), text="ok",
          stream=[_event({"content": "ok"}, "content_filter"), _event(usage=_PLAIN)],
          whole=_whole("content_filter", _PLAIN, "ok"),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("no-stop", CONSTRUCTED, Usage(120, 8, None, None, None), text="ok",
          stream=[_event({"content": "ok"}), _event(usage=_PLAIN)],
          whole=_whole(None, _PLAIN, "ok"),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("interleaved-calls", CONSTRUCTED, Usage(120, 8, None, None, Stop.TOOL_CALLS),
          calls=(READ, LIST),
          stream=[*_TWO_CALLS, _event({}, "tool_calls"), _event(usage=_PLAIN)],
          whole=_whole("tool_calls", _PLAIN, calls=(READ, LIST)),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("calls-that-end-with-stop", CONSTRUCTED, Usage(120, 8, None, None, Stop.TOOL_CALLS),
          calls=(READ, LIST),
          stream=[*_TWO_CALLS, _event({}, "stop"), _event(usage=_PLAIN)],
          whole=_whole("stop", _PLAIN, calls=(READ, LIST)),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("calls-cut-for-length", CONSTRUCTED, Usage(120, 8, None, None, Stop.LENGTH),
          calls=(READ, LIST),
          stream=[*_TWO_CALLS, _event({}, "length"), _event(usage=_PLAIN)],
          whole=_whole("length", _PLAIN, calls=(READ, LIST)),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
]


def _openai_server(monkeypatch, *replies, listing=None) -> ChatServer:
    server = ChatServer(httpx2, *replies, listing=listing)
    patch_openai(monkeypatch, server)
    return server


def _openai_reply(reply: Reply):
    """``reply`` in the form the request asked for."""
    return lambda body: (
        _sse_response(_sse(*reply.stream)) if body["stream"]
        else httpx2.Response(200, json=reply.whole)
    )


@pytest.mark.asyncio
@openai_drivers
@both_modes
@both_wrappings
@pytest.mark.parametrize("reply", OPENAI_REPLIES, ids=lambda r: r.id)
async def test_openai_and_deepseek_replies(monkeypatch, driver, mode, wrapped, reply):
    """Baseline regression: a reply carries the old total and nothing else about the request."""
    server = _openai_server(monkeypatch, _openai_reply(reply))
    provider = make_provider(driver)

    await check_reply(
        wrap(provider) if wrapped else provider, reply, mode,
        lambda: [[*body["messages"], *body["tools"]] for body in server.chats],
        [*MESSAGES, *TOOLS],
    )


@pytest.mark.asyncio
@openai_drivers
@both_wrappings
@pytest.mark.parametrize(
    "entry, expected",
    [
        pytest.param({"max_model_len": 1048576},
                     Limits(1048576, None, None, {"window": "max_model_len"}), id="omlx"),
        pytest.param({"context_window": 1048576, "max_output_tokens": 393216},
                     Limits(1048576, None, 393216, {"window": "context_window",
                                                    "max_output": "max_output_tokens"}),
                     id="deepseek"),
        pytest.param({"context_length": 1048576, "default_max_output_tokens": 65536},
                     Limits(1048576, None, None, {"window": "context_length"}), id="evren"),
        pytest.param({}, UNKNOWN, id="alibaba-de"),
        pytest.param({"context_length": 3, "context_window": 2, "max_model_len": 1},
                     Limits(1, None, None, {"window": "max_model_len"}), id="all-three"),
        pytest.param({"context_length": 3, "context_window": 2, "max_model_len": None},
                     Limits(2, None, None, {"window": "context_window"}), id="first-is-null"),
        pytest.param(None, UNKNOWN, id="not-listed"),
        pytest.param(401, UNKNOWN, id="http-401"),
        pytest.param(404, UNKNOWN, id="http-404"),
    ],
)
async def test_openai_and_deepseek_limits(monkeypatch, driver, wrapped, entry, expected):
    """Baseline regression: the limits in the server's model list go unread."""
    if isinstance(entry, int):
        listing = httpx2.Response(entry, json={"error": {"message": "no", "code": None}})
    else:
        other = {"id": "other", "object": "model", "max_model_len": 77, "max_output_tokens": 7}
        listed = [other] if entry is None else [other, {"id": "m", "object": "model", **entry}]
        listing = httpx2.Response(200, json={"object": "list", "data": listed})
    server = _openai_server(monkeypatch, _openai_reply(OPENAI_REPLIES[0]), listing=listing)
    provider = make_provider(driver)
    provider = wrap(provider) if wrapped else provider

    limits = await provider_limits(provider, "m")
    reply = await collect(provider, "stream")

    assert (reply.text, reply.error) == ("ok", None)
    assert limits == expected
    assert (server.lookups, len(server.chats)) == (["/v1/models"], 1)


_CODE = {"message": "Your input is too long.", "type": "invalid_request_error", "param": "messages",
         "code": "context_length_exceeded"}
_COMBINED = {"message": "This model's maximum context length is 8192 tokens. However, you requested "
                        "9000 tokens (8000 in the messages, 1000 in the completion).", "code": None}
_PROMPT = {"message": "This model's maximum context length is 8192 tokens. However, your messages "
                      "resulted in 9000 tokens.", "code": None}
_VLLM = {"message": "This model's maximum context length is 8192 tokens. However, your request has "
                    "9000 input tokens.", "code": 400, "type": "BadRequestError"}
_AVAILABLE = {"message": "request (8215 tokens) exceeds the available context size (4096 tokens), "
                         "try increasing it", "code": 400, "type": "exceed_context_size_error"}


def _refused(error: dict, *, status: int = 400) -> httpx2.Response:
    return httpx2.Response(status, json={"error": error})


def _refused_in_stream(error: dict, *before: dict) -> httpx2.Response:
    return _sse_response(_sse(*before, {"error": error}, done=False))


OPENAI_REFUSALS = [
    # id, modes, response, expected figures
    ("code-only", MODES, lambda: _refused(_CODE), _CODE, {}),
    ("prompt-and-reply", MODES, lambda: _refused(_COMBINED), _COMBINED,
     {"window": 8192, "request": 9000, "prompt_only": False}),
    ("prompt-alone", MODES, lambda: _refused(_PROMPT), _PROMPT, {"window": 8192, "request": 9000}),
    ("prompt-alone-vllm", MODES, lambda: _refused(_VLLM), _VLLM,
     {"window": 8192, "request": 9000}),
    ("available-size", MODES, lambda: _refused(_AVAILABLE), _AVAILABLE,
     {"window": 4096, "request": 8215}),
    ("stream-opened", ("stream",), lambda: _refused_in_stream(_CODE), _CODE, {}),
    ("after-text", ("stream",), lambda: _refused_in_stream(_CODE, _event({"content": "yarım"})),
     _CODE, {"text": "yarım"}),
]


@pytest.mark.asyncio
@openai_drivers
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off"])
@pytest.mark.parametrize(
    "mode, response, error, expected",
    [pytest.param(mode, *rest, id=f"{name}-{mode}")
     for name, modes, *rest in OPENAI_REFUSALS for mode in modes],
)
async def test_openai_and_deepseek_refusals(
    monkeypatch, loguru_caplog, driver, wrapper, mode, response, error, expected
):
    """Baseline regression: a refusal for length surfaces as the SDK's error, logged as a fault."""
    server = _openai_server(monkeypatch, lambda body: response())
    provider = make_provider(driver)
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper == "retry-on")

    await check_refusal(
        provider, mode, [*MESSAGES, *TOOLS], message=error["message"], **expected
    )
    assert len(server.chats) == 1
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []


@pytest.mark.asyncio
@openai_drivers
@both_modes
async def test_openai_invalid_schema_is_not_overflow(monkeypatch, loguru_caplog, driver, mode):
    """Preservation: another HTTP 400 stays the SDK's error and keeps its traceback in the log."""
    error = {"message": "Invalid schema for function 'read_file': maximum depth is 5.",
             "type": "invalid_request_error", "code": "invalid_function_parameters"}
    _openai_server(monkeypatch, _refused(error))

    out = await collect(make_provider(driver), mode)

    assert type(out.error) is openai.BadRequestError
    assert out.error.code == "invalid_function_parameters"
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == [
        "OpenAI chat failed" if mode == "chat" else "OpenAI streaming failed"
    ]


@pytest.mark.asyncio
@openai_drivers
async def test_interleaved_openai_and_deepseek_requests(monkeypatch, driver):
    """Baseline regression: no facts. Two requests on one driver must not mix theirs either:
    the second runs whole between the first one's stop and its usage."""
    held = HeldBody(
        _sse(*_TWO_CALLS, _event({}, "tool_calls"), done=False), _sse(_event(usage=_OMLX))
    )
    quick = _sse(_event({"content": "ok"}, "length"), _event(usage=_ZERO))
    server = _openai_server(
        monkeypatch,
        lambda body: _sse_response(held if body["messages"] == MESSAGES else quick),
    )
    provider = make_provider(driver)
    other = [{"role": "user", "content": "kısa"}]

    first, second = await run_between(
        collect(provider, "stream"), held, collect(provider, "stream", other, None)
    )

    assert (first.error, second.error) == (None, None)
    assert (first.calls, second.text) == ([READ, LIST], "ok")
    assert len(server.chats) == 2
    assert first.facts == [
        Usage(29179, 1, None, 29175, Stop.TOOL_CALLS, chars(*MESSAGES, *TOOLS))
    ]
    assert second.facts == [Usage(120, 8, 0, 0, Stop.LENGTH, chars(*other))]

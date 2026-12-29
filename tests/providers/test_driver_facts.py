"""Every built-in driver reports the same facts about a request and a model (Context 1).

One suite for all drivers, and the blueprint for a new one: implement the interface, add its
replies here, pass. Each reply runs through the real SDK client over a scripted transport, streamed
and not, bare and inside the retry wrapper. oMLX's memory errors are as recorded. No other fixture
here was recorded byte for byte: a note names the server where the figures in it were measured.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import openai
import pytest
import zhipuai
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from zhipuai.api_resource.chat.completions import Completions

from ayder_cli.context.facts import ContextOverflow, Limits, Stop, Usage
from ayder_cli.providers.base import (
    NormalizedStreamChunk,
    provider_limits,
    provider_request_chars,
)
from ayder_cli.providers.impl.ollama_drivers.generic_xml import GenericXMLDriver
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from tests.providers import ollama_http
from tests.providers.facts_suite import (
    MESSAGES,
    MODEL,
    MODES,
    TOOLS,
    ChatServer,
    HeldBody,
    HeldEntry,
    Reply,
    chars,
    collect,
    make_provider,
    run_between,
    wrap,
)
from tests.providers.llm_http_fakes import (
    OMLX_ABORTED,
    OMLX_EXCEEDED,
    OMLX_TOO_LARGE,
    anthropic_model,
    anthropic_sse,
    omlx_stream,
    patch_anthropic,
    patch_openai,
)
from tests.providers.ollama_http import OllamaServer, ndjson
from tests.providers.ollama_http import event as line

CONSTRUCTED = "SDK-constructed"
READ = ("read_file", {"file_path": "a.py"})
LIST = ("file_explorer", {"path": "."})
UNKNOWN = Limits(None, None, None, {})

# Every request here carries a reply cap, which Claude's must. It is no part of the length.
OPTIONS = {"max_output_tokens": 64000}

both_wrappings = pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
both_modes = pytest.mark.parametrize("mode", MODES)


async def check_reply(
    provider: Any, reply: Reply, mode: str, sent: Callable[[], list], parts: list,
) -> None:
    """Run ``reply`` and compare everything the driver made of it.

    ``parts`` are the request parts this driver must send, written out by the test. ``sent`` gives
    the parts that reached the server, one list per chat request.
    """
    preflight = provider_request_chars(provider, MODEL, MESSAGES, TOOLS, OPTIONS)
    out = await collect(provider, mode, options=OPTIONS)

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
    out = await collect(provider, mode, options=OPTIONS)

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
        wrap(provider, attempts=reply.attempts) if wrapped else provider, reply, mode,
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
        pytest.param({}, UNKNOWN, id="only-an-id"),
        pytest.param({"context_length": 3, "context_window": 2, "max_model_len": 1},
                     Limits(1, None, None, {"window": "max_model_len"}), id="all-three"),
        pytest.param({"context_length": 3, "context_window": 2, "max_model_len": None},
                     Limits(2, None, None, {"window": "context_window"}), id="first-is-null"),
        pytest.param({"max_model_len": 0, "context_window": 500, "max_output_tokens": 0},
                     Limits(0, None, 0, {"window": "max_model_len",
                                         "max_output": "max_output_tokens"}), id="zero"),
        pytest.param({"max_model_len": -1, "context_window": True, "context_length": 500,
                      "max_output_tokens": -1},
                     Limits(500, None, None, {"window": "context_length"}), id="no-figures"),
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


# Alibaba Cloud: the entry of its OpenAI-compatible list has no figures, its own API has them.
# Entries recorded live 2026-12-26, in the fields used here.
ALIBABA = "https://ws.eu-central-1.maas.aliyuncs.com/compatible-mode/v1"
_QWEN4_MAX = {"model": "m", "model_info": {
    "context_window": 1000000, "max_input_tokens": 991808, "max_output_tokens": 131072,
    "max_reasoning_tokens": 262144, "reasoning_max_input_tokens": 983616,
    "reasoning_max_output_tokens": 262144}}
_CHARACTER = {"model": "m", "model_info": {
    "context_window": 32768, "max_input_tokens": 32768, "max_output_tokens": 4096,
    "max_reasoning_tokens": None, "reasoning_max_input_tokens": None,
    "reasoning_max_output_tokens": None}}
_OWN, _COMPATIBLE = ("ws.eu-central-1.maas.aliyuncs.com", "/api/v1/models", "m"), (
    "ws.eu-central-1.maas.aliyuncs.com", "/compatible-mode/v1/models", None)


def _alibaba_list(*models: dict) -> dict:
    return {"code": None, "message": None, "success": True, "request_id": "r",
            "output": {"total": len(models), "page_no": 1, "page_size": 20, "models": [*models]}}


class AlibabaServer(ChatServer):
    """Both lists of one host: ``answer`` is its own one's, a body, its text or a status alone."""

    def __init__(self, answer: Any) -> None:
        super().__init__(httpx2)
        self._answer, self.asked = answer, []

    def __call__(self, request: Any) -> httpx2.Response:
        url = request.url
        self.asked.append((url.host, url.path, url.params.get("model")))
        assert request.headers["authorization"] == "Bearer k"
        if url.path == "/compatible-mode/v1/models":
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": "m", "object": "model", "created": 0, "owned_by": "system"}]})
        if isinstance(self._answer, int):
            return httpx2.Response(self._answer)
        if isinstance(self._answer, str):
            return httpx2.Response(200, headers={"content-type": "application/json"},
                                   text=self._answer)
        return httpx2.Response(200, json=self._answer)


@pytest.mark.asyncio
@openai_drivers
@both_wrappings
@pytest.mark.parametrize(
    "answer, expected, asked",
    [
        pytest.param(_alibaba_list(_QWEN4_MAX), Limits(1000000, 983616, 131072, {
            "window": "context_window", "max_input": "reasoning_max_input_tokens",
            "max_output": "max_output_tokens"}), [_OWN], id="thinking-model"),
        pytest.param(_alibaba_list(_CHARACTER), Limits(32768, 32768, 4096, {
            "window": "context_window", "max_input": "max_input_tokens",
            "max_output": "max_output_tokens"}), [_OWN], id="plain-model"),
        # Without the figures there, the compatible list is asked as for every other server.
        pytest.param(_alibaba_list(), UNKNOWN, [_OWN, _COMPATIBLE], id="not-listed"),
        pytest.param(_alibaba_list({**_QWEN4_MAX, "model": "m-other"}), UNKNOWN,
                     [_OWN, _COMPATIBLE], id="another-model"),
        pytest.param(_alibaba_list({"model": "m", "model_info": None}), UNKNOWN,
                     [_OWN, _COMPATIBLE], id="no-info"),
        pytest.param({"output": {"models": "none"}}, UNKNOWN, [_OWN, _COMPATIBLE], id="malformed"),
        pytest.param([], UNKNOWN, [_OWN, _COMPATIBLE], id="not-an-object"),
        pytest.param(404, UNKNOWN, [_OWN, _COMPATIBLE], id="token-plan-host"),
        pytest.param("{", UNKNOWN, [_OWN, _COMPATIBLE], id="not-json"),
    ],
)
async def test_alibaba_limits(monkeypatch, driver, wrapped, answer, expected, asked):
    """Baseline regression: a model on Alibaba Cloud has no limits. The token plan's host has no
    list of its own (empty HTTP 404, live)."""
    server = AlibabaServer(answer)
    patch_openai(monkeypatch, server)
    provider = make_provider(driver, base_url=ALIBABA)

    assert await provider_limits(wrap(provider) if wrapped else provider, "m") == expected
    assert server.asked == asked


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", [
    "https://llm.test/compatible-mode/v1", "https://aliyuncs.com.llm.test/v1",
    "https://notaliyuncs.com/v1",
])
async def test_only_alibaba_is_asked_for_its_own_list(monkeypatch, base_url):
    """Preservation: any other server gets one request, for the list it is known to have."""
    server = _openai_server(monkeypatch, listing=httpx2.Response(200, json={"data": []}))

    assert await provider_limits(make_provider("openai", base_url=base_url), "m") == UNKNOWN
    assert server.lookups == [f"{httpx2.URL(base_url).path}/models"]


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
# Alibaba Cloud, recorded live 2026-12-26 (qwen-plus-character).
_RANGE = {"message": "Range of input length should be [1, 32768]"}
_ALIBABA = {"message": f"<400> InternalError.Algo.InvalidParameter: {_RANGE['message']}",
            "type": "invalid_request_error", "code": "invalid_parameter_error", "param": None}


def _alibaba_streamed(message: str) -> httpx2.Response:
    """Its refusal of a streamed request: HTTP 400 with an event inside an event for a body, which
    is no JSON to the SDK."""
    event = {"code": "InvalidParameter", "message": message, "request_id": "r"}
    inner = f"id:1\nevent:error\n:HTTP_STATUS/400\ndata:{json.dumps(event)}\n\n"
    body = {"error": {**_ALIBABA, "message": inner}, "request_id": "r"}
    return httpx2.Response(400, headers={"content-type": "text/event-stream"},
                           text=f"data: {json.dumps(body)}\n\n")


def _refused(error: dict, *, status: int = 400) -> httpx2.Response:
    return httpx2.Response(status, json={"error": error})


def _bad_request(message: str) -> dict:
    return {"message": message, "type": "invalid_request_error",
            "code": "invalid_function_parameters"}


def _refused_in_stream(error: dict, *before: dict) -> httpx2.Response:
    return _sse_response(_sse(*before, {"error": error}, done=False))


# Each of oMLX's two codes also comes in the other's form, which is from its code and not recorded.
_EXCEEDED, _ABORTED = OMLX_EXCEEDED["error"], OMLX_ABORTED["error"]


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
    ("alibaba", MODES, lambda: _refused(_ALIBABA), _RANGE, {"window": 32768}),
    ("alibaba-streamed", ("stream",), lambda: _alibaba_streamed(_ALIBABA["message"]), _RANGE,
     {"window": 32768}),
    ("stream-opened", ("stream",), lambda: _refused_in_stream(_CODE), _CODE, {}),
    ("after-text", ("stream",), lambda: _refused_in_stream(_CODE, _event({"content": "yarım"})),
     _CODE, {"text": "yarım"}),
    ("omlx-exceeded", MODES, lambda: httpx2.Response(400, json=OMLX_EXCEEDED), _EXCEEDED, {}),
    ("omlx-exceeded-in-stream", ("stream",),
     lambda: _refused_in_stream(_EXCEEDED, _event({"role": "assistant", "content": ""})),
     _EXCEEDED, {}),
    ("omlx-aborted", MODES, lambda: httpx2.Response(400, json=OMLX_ABORTED), _ABORTED, {}),
    ("omlx-aborted-in-stream", ("stream",), omlx_stream, _ABORTED, {}),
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
@pytest.mark.parametrize("status, error, kind", [
    pytest.param(400, _bad_request("Invalid schema for function 'read_file': maximum depth is 5."),
                 openai.BadRequestError, id="schema"),
    # Alibaba Cloud's words about a prompt, from another server about something else.
    pytest.param(400, _bad_request("Tool result field: Range of input length should be [1, 32], got 0"),
                 openai.BadRequestError, id="another-length"),
    # The model does not fit: no shorter prompt helps.
    pytest.param(507, OMLX_TOO_LARGE["error"], openai.InternalServerError, id="omlx-507"),
])
async def test_another_openai_error_is_not_overflow(
    monkeypatch, loguru_caplog, driver, mode, status, error, kind
):
    """Preservation: another error stays the SDK's and keeps its traceback in the log."""
    _openai_server(monkeypatch, _refused(error, status=status))

    out = await collect(make_provider(driver), mode)

    assert type(out.error) is kind
    assert out.error.code == error["code"]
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


# -- Ollama: NDJSON over the driver's own POST -----------------------------------------------------

both_protocols = pytest.mark.parametrize("protocol", ["ollama", "xml"], ids=["native", "xml"])

# MESSAGES as the API takes it: no reasoning, no call ids, arguments decoded, tool_name.
OLLAMA_MESSAGES = [
    MESSAGES[0],
    MESSAGES[1],
    {"role": "assistant", "content": "Bakıyorum.", "tool_calls": [ollama_http.call(*READ)]},
    {"role": "tool", "content": "print('ğ')", "tool_name": "read_file"},
]
READ_XML = (
    "<tool_call><function=read_file><parameter=file_path>a.py</parameter></function></tool_call>"
)
NUMBERED = "request (8215 tokens) exceeds the available context size (4096 tokens), try increasing it"
UNNUMBERED = (
    "the prompt is longer than the context length currently available to the model; shorten the "
    "prompt, adjust the context length in settings, or use a model with a longer context length"
)
# The MLX runner's, and the only one it has (Ollama v0.40.25, mlxrunner/pipeline.go:172).
MODEL_MAXIMUM = (
    "input length (270000 tokens) exceeds the model's maximum context length (262144 tokens)"
)


def _ollama_parts(protocol: str) -> list:
    """The parts one attempt sends; on the XML path the tools travel in the system message."""
    if protocol == "ollama":
        return [*OLLAMA_MESSAGES, *TOOLS]
    system = GenericXMLDriver().render_tools_into_messages(MESSAGES, TOOLS)[0]
    return [system, *OLLAMA_MESSAGES[1:]]


def _ollama_sent(server: OllamaServer) -> list:
    return [[*body["messages"], *body["tools"]] for body in server.chats]


def _done(prompt=None, completion=None, cached=None, reason="stop", content="") -> dict:
    """The last line, with a different figure in each timing field."""
    counts = {"prompt_eval_count": prompt, "eval_count": completion,
              "prompt_eval_cached_count": cached, "done_reason": reason}
    return line(content, done=True, prompt_eval_duration=11, eval_duration=22, load_duration=33,
                **{name: value for name, value in counts.items() if value is not None})


def _old(prompt, completion) -> dict:
    return {"total_tokens": prompt + completion, "prompt_tokens": prompt,
            "completion_tokens": completion, "prompt_eval_ns": 11, "eval_ns": 22, "load_ns": 33}


def _ollama_reply(name, usage, *events, old=None, origin=CONSTRUCTED, **made) -> Reply:
    """``chat()`` collects the stream, so both modes read the same lines."""
    return Reply(name, origin, usage, stream=events, whole=events, old_chat=old,
                 old_stream=(old,) if old else (), **made)


OLLAMA_REPLIES = [
    ("ollama", _ollama_reply(
        "cached-prompt", Usage(2078, 4, None, 2074, Stop.END), line("ok"), _done(2078, 4, 2074),
        origin=f"{CONSTRUCTED}, figures measured on Ollama", old=_old(2078, 4), text="ok")),
    ("ollama", _ollama_reply(
        "no-prompt-count", Usage(None, 4, None, None, Stop.END), line("ok"), _done(None, 4),
        old=_old(0, 4), text="ok")),
    ("ollama", _ollama_reply(
        "nothing-cached", Usage(120, 8, None, 0, Stop.END), line(thinking="hm"),
        _done(120, 8, 0, content="ok"), old=_old(120, 8), text="ok", reasoning="hm")),
    ("ollama", _ollama_reply(
        "calls-in-separate-events", Usage(120, 8, None, 64, Stop.TOOL_CALLS),
        line(calls=[ollama_http.call(*READ)]), line(calls=[ollama_http.call(*LIST)]),
        _done(120, 8, 64), old=_old(120, 8), calls=(READ, LIST))),
    ("ollama", _ollama_reply(
        "length", Usage(120, 8, None, None, Stop.LENGTH), line("yarım"),
        _done(120, 8, reason="length"), old=_old(120, 8), text="yarım")),
    ("ollama", _ollama_reply(
        "length-after-a-call", Usage(120, 8, None, None, Stop.LENGTH),
        line(calls=[ollama_http.call(*READ)]), _done(120, 8, reason="length"),
        old=_old(120, 8), calls=(READ,))),
    ("ollama", _ollama_reply(
        "unknown-stop", Usage(120, 8, None, None, Stop.OTHER), line("ok"),
        _done(120, 8, reason="unload"), old=_old(120, 8), text="ok")),
    ("ollama", _ollama_reply(
        "no-last-event", Usage(None, None, None, None, None), line("ok"), text="ok")),
    ("xml", _ollama_reply(
        "xml-text", Usage(2078, 4, None, 2074, Stop.END), line("ok"), _done(2078, 4, 2074),
        old=_old(2078, 4), text="ok")),
    ("xml", _ollama_reply(
        "xml-call-in-text", Usage(120, 8, None, 64, Stop.TOOL_CALLS), line(READ_XML),
        _done(120, 8, 64), old=_old(120, 8), text=READ_XML, calls=(READ,))),
    ("xml", _ollama_reply(
        "xml-call-in-thinking", Usage(120, 8, None, None, Stop.TOOL_CALLS),
        line(thinking=READ_XML), _done(120, 8), old=_old(120, 8), reasoning=READ_XML,
        calls=(READ,))),
    ("xml", _ollama_reply(
        "xml-length-after-a-call", Usage(120, 8, None, None, Stop.LENGTH), line(READ_XML),
        _done(120, 8, reason="length"), old=_old(120, 8), text=READ_XML, calls=(READ,))),
    ("xml", _ollama_reply(
        "xml-no-last-event", Usage(None, None, None, None, None), line("ok"), text="ok")),
]


@pytest.mark.asyncio
@both_modes
@both_wrappings
@pytest.mark.parametrize(
    "protocol, reply", OLLAMA_REPLIES, ids=[reply.id for _, reply in OLLAMA_REPLIES]
)
async def test_ollama_replies(monkeypatch, mode, wrapped, protocol, reply):
    """Baseline regression: the cached count and the stop are read by nobody."""
    server = OllamaServer(ollama_http.stream(*reply.stream)).patch(monkeypatch)
    provider = make_provider("ollama", chat_protocol=protocol)

    await check_reply(
        wrap(provider, attempts=reply.attempts) if wrapped else provider, reply, mode, lambda: _ollama_sent(server),
        _ollama_parts(protocol),
    )


@pytest.mark.asyncio
@both_protocols
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("arrives", ["http-400", "first-line", "after-text"])
@pytest.mark.parametrize(
    "message, figures",
    [
        (NUMBERED, {"window": 4096, "request": 8215}),
        (UNNUMBERED, {}),
        (MODEL_MAXIMUM, {"window": 262144, "request": 270000}),
    ],
    ids=["numbered", "unnumbered", "model-maximum"],
)
async def test_ollama_refusals(
    monkeypatch, loguru_caplog, protocol, wrapper, mode, arrives, message, figures
):
    """Baseline regression: a refusal for length is a ResponseError, which the retry layer sends
    again and every layer logs with a traceback."""
    answer = {
        "http-400": lambda: ollama_http.refused(400, message),
        "first-line": lambda: ollama_http.stream({"error": message}),
        "after-text": lambda: ollama_http.stream(line("yarım"), {"error": message}),
    }[arrives]
    server = OllamaServer(lambda body: answer()).patch(monkeypatch)
    provider = make_provider("ollama", chat_protocol=protocol)
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper == "retry-on")

    await check_refusal(
        provider, mode, _ollama_parts(protocol), message=message,
        text="yarım" if (arrives, mode) == ("after-text", "stream") else "", **figures,
    )
    assert len(server.chats) == 1
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []


def _running(*rows: tuple[str, int | None]) -> dict:
    """``/api/ps``: the loaded models, each with the context it was loaded with."""
    return {"models": [
        {"name": name, "model": name} | ({} if context is None else {"context_length": context})
        for name, context in rows
    ]}


LOADED = {"window": "loaded by the server"}
MAXIMUM = {"window": "model maximum"}
# ``/api/show`` for a model that is not loaded: its maximum, and the context the server would load.
SERVED = {**ollama_http.show("qwen3", 262144), "serving_context_length": 8192}


@pytest.mark.asyncio
@both_wrappings
@pytest.mark.parametrize(
    "model, metadata, asked, expected",
    [
        pytest.param("qwen3-coder", {"ps": _running(), "show": ollama_http.show("qwen3", 262144)},
                     ["ps", "show"], Limits(262144, None, None, MAXIMUM), id="not-loaded"),
        pytest.param("qwen3-coder",
                     {"ps": _running(("llama3:8b", 8192), ("qwen3-coder:30b", 2048),
                                     ("qwen3-coder:latest", 4096))},
                     ["ps"], Limits(4096, None, None, LOADED), id="implicit-latest"),
        pytest.param("hf.co/user/model",
                     {"ps": _running(("model:latest", 8192), ("hf.co/user/model:latest", 4096))},
                     ["ps"], Limits(4096, None, None, LOADED), id="path"),
        pytest.param("qwen3-coder:30b", {"ps": _running(("qwen3-coder:latest", 4096))},
                     ["ps", "show"], Limits(32768, None, None, MAXIMUM), id="other-tag-loaded"),
        pytest.param("m", {"ps": _running(("m:latest", None))}, ["ps"], UNKNOWN,
                     id="loaded-without-figure"),
        pytest.param("m", {"ps": _running(("m:latest", None), ("m:latest", 4096))}, ["ps"],
                     Limits(4096, None, None, LOADED), id="second-row-has-the-figure"),
        pytest.param("m", {"ps": _running(("m:latest", 0))}, ["ps"],
                     Limits(0, None, None, LOADED), id="loaded-with-zero"),
        pytest.param("m", {"ps": _running(), "show": {"model_info": {}, "details": {}}},
                     ["ps", "show"], UNKNOWN, id="no-maximum"),
        pytest.param("m", {"ps": ollama_http.refused(500, "busy")}, ["ps"], UNKNOWN, id="ps-500"),
        pytest.param("m", {"ps": httpx.ConnectError("refused")}, ["ps"], UNKNOWN, id="no-server"),
        pytest.param("m", {"ps": _running(), "show": ollama_http.refused(404, "not found")},
                     ["ps", "show"], UNKNOWN, id="show-404"),
        pytest.param("", {"ps": _running(), "show": SERVED}, ["ps"], UNKNOWN, id="no-name"),
        *(pytest.param("m", {"ps": _running(), "show": {**SERVED, "serving_context_length": figure}},
                       ["ps", "show"], Limits(262144, None, None, MAXIMUM), id=f"serving-{figure!r}")
          for figure in (0, -1, "8192", True, 1.5)),
        *(pytest.param("m", {"ps": _running(), "show": answer}, ["ps", "show"], UNKNOWN, id=name)
          for name, answer in {
              "show-500": httpx.Response(500, json=SERVED),
              "show-cut-off": httpx.Response(200, content=json.dumps(SERVED).encode()[:-1]),
              "model-info-list": {**SERVED, "model_info": [SERVED["model_info"]]},
              "model-info-left-out": {"serving_context_length": 8192},
              "model-info-null": {"model_info": None},
              "bad-date": {**SERVED, "modified_at": "not a date"},
              "show-200-array": httpx.Response(200, json=[]),
              "show-500-array": httpx.Response(500, json=[]),
          }.items()),
    ],
)
async def test_ollama_served_limit(monkeypatch, wrapped, model, metadata, asked, expected):
    """Baseline regression, the two ``array`` rows: an answer that is JSON and no object ends the
    lookup with an exception. Preservation, the others: the context a model was loaded with, else
    its maximum, and unknown where the server does not say."""
    server = OllamaServer(**metadata).patch(monkeypatch)
    provider = make_provider("ollama")

    limits = await provider_limits(wrap(provider) if wrapped else provider, model)

    assert (server.lookups, server.chats) == (asked, [])
    assert limits == expected


@pytest.mark.asyncio
@both_wrappings
@pytest.mark.parametrize(
    "cap, details, options, window",
    [
        pytest.param(None, SERVED["model_info"], {}, 8192, id="server's"),
        pytest.param(None, None, {}, 8192, id="no-maximum"),
        pytest.param(32768, SERVED["model_info"], {"options": {"num_ctx": 32768}}, 32768, id="cap"),
    ],
)
async def test_ollama_window_before_load(monkeypatch, wrapped, cap, details, options, window):
    """Baseline regression: a model that is not loaded counts with its own maximum, though the
    server names the context it would load it with. A request's ``num_ctx`` decides that one, so
    the lookup sends the cap that the chat request will."""
    def answer(body):
        asked = body.get("options", {}).get("num_ctx")
        return httpx.Response(200, json={
            "model_info": details, "serving_context_length": min(asked, 262144) if asked else 8192,
        })

    server = OllamaServer(ps=_running(), show=answer).patch(monkeypatch)
    provider = make_provider("ollama", max_context_tokens=cap)

    limits = await provider_limits(wrap(provider) if wrapped else provider, "qwen3-coder")

    assert (server.lookups, server.chats) == (["ps", "show"], [])
    assert (json.loads(server.requests[-1].content), limits) == (
        {"model": "qwen3-coder", **options},
        Limits(window, None, None, {"window": "to be loaded by the server"}),
    )


@pytest.mark.asyncio
@both_protocols
async def test_ollama_attempt_rendering(monkeypatch, loguru_caplog, protocol):
    """Baseline regression: the count is of the raw history. A prediction is made without a
    request, before and after the model's driver is known, and equals what is then sent."""
    broken = [*MESSAGES, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "bash", "arguments": "{broken"}}]}]
    parts = _ollama_parts(protocol)
    parts.insert(4, {"role": "assistant", "tool_calls": [ollama_http.call("bash", {})]})
    server = OllamaServer(ollama_http.stream(line("ok"), _done(1, 1))).patch(monkeypatch)
    provider = make_provider("ollama", chat_protocol=protocol)

    before = provider_request_chars(provider, "m", broken, TOOLS)
    assert (server.requests, loguru_caplog.only("WARNING").messages) == ([], [])
    out = await collect(provider, "stream", broken)
    asked = len(server.requests)
    after = provider_request_chars(provider, "m", broken, TOOLS)

    assert _ollama_sent(server) == [parts]
    assert (before, after) == (chars(*parts), chars(*parts))
    assert [u.request_chars for u in out.facts] == [chars(*parts)]
    assert len(server.requests) == asked


@pytest.mark.asyncio
@both_wrappings
async def test_xml_prediction_logs_nothing(monkeypatch, loguru_caplog, wrapped):
    """Baseline regression: counting a request whose schemas are not JSON logs the fault that its
    sending reports. Both render the same text."""
    tools = [{"type": "function", "function": {"name": "pick", "parameters": {
        "type": "object", "properties": {"side": {"type": "string", "enum": {"left"}}}}}}]
    server = OllamaServer(ollama_http.stream(line("ok"), _done(1, 1))).patch(monkeypatch)
    provider = make_provider("ollama", chat_protocol="xml")
    provider = wrap(provider) if wrapped else provider

    # asyncio logs the start of the test's own event loop when an earlier test left the
    # bridge from the standard library's logging installed.
    loguru_caplog.records.clear()
    predicted = provider_request_chars(provider, "m", MESSAGES, tools)
    assert loguru_caplog.messages == []
    out = await collect(provider, "stream", tools=tools)

    assert "{'left'}" in server.chats[0]["messages"][0]["content"]
    assert [u.request_chars for u in out.facts] == [predicted]
    assert loguru_caplog.only("WARNING").messages == [
        "Failed to serialize tool schemas; using str()"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["reply", "refusal"])
async def test_ollama_fallback_rendering(monkeypatch, second):
    """Baseline regression: after the native parser fails, the figures are the XML attempt's.
    The request is the one that was asked for, though the history grows while the model is
    looked up; and the next request starts on the native path again."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_show(body):
        entered.set()
        await release.wait()
        return httpx.Response(200, json=ollama_http.show("qwen3"))

    server = OllamaServer(
        ollama_http.stream({"error": "XML syntax error on line 1: unexpected EOF"}),
        ollama_http.stream(line("ok"), _done(500, 3)) if second == "reply"
        else ollama_http.refused(400, NUMBERED),
        show=held_show,
    ).patch(monkeypatch)
    provider = make_provider("ollama")
    history = list(MESSAGES)

    request = asyncio.create_task(collect(provider, "stream", history))
    await asyncio.wait({request, asyncio.create_task(entered.wait())},
                       return_when=asyncio.FIRST_COMPLETED)
    history.append({"role": "user", "content": "sonradan"})
    release.set()
    out = await request

    native, xml = _ollama_parts("ollama"), _ollama_parts("xml")
    assert _ollama_sent(server) == [native, xml]
    assert chars(*native) != chars(*xml)
    if second == "reply":
        assert out.facts == [Usage(500, 3, None, None, Stop.END, chars(*xml))]
    else:
        assert type(out.error) is ContextOverflow
        assert (out.error.window, out.error.request) == (4096, 8215)
        assert out.error.request_chars == chars(*xml)
    assert provider_request_chars(provider, "m", MESSAGES, TOOLS) == chars(*native)


@pytest.mark.asyncio
@both_protocols
async def test_interleaved_ollama_requests(monkeypatch, protocol):
    """Baseline regression: no facts. The second request runs whole between the first one's tool
    call and its last event, and neither takes the other's figures, timings or stop."""
    first_call = line(calls=[ollama_http.call(*READ)]) if protocol == "ollama" else line(READ_XML)
    held = HeldBody(ndjson(first_call), ndjson(_done(2078, 4, 2074)))
    other = [{"role": "user", "content": "kısa"}]
    quick = line("yarım", done=True, done_reason="length", prompt_eval_count=10, eval_count=2,
                 prompt_eval_cached_count=0, prompt_eval_duration=1, eval_duration=2,
                 load_duration=3)
    OllamaServer(
        lambda body: ollama_http.stream(quick) if body["messages"] == other
        else httpx.Response(200, stream=held)
    ).patch(monkeypatch)
    provider = make_provider("ollama", chat_protocol=protocol)

    first, second = await run_between(
        collect(provider, "stream"), held, collect(provider, "stream", other, None)
    )

    assert (first.error, second.error) == (None, None)
    assert (first.calls, second.text) == ([READ], "yarım")
    assert first.old == [_old(2078, 4)]
    assert second.old == [{"total_tokens": 12, "prompt_tokens": 10, "completion_tokens": 2,
                           "prompt_eval_ns": 1, "eval_ns": 2, "load_ns": 3}]
    assert first.facts == [
        Usage(2078, 4, None, 2074, Stop.TOOL_CALLS, chars(*_ollama_parts(protocol)))
    ]
    assert second.facts == [Usage(10, 2, None, 0, Stop.LENGTH, chars(*other))]


# -- Google: generateContent over SSE, through the SDK's httpx2 client ------------------------------

SIGNATURE = "c2lnbmF0dXJl"  # base64, as the API sends it

# MESSAGES and TOOLS as the driver converts them. A tool result goes out twice, as on 2.6.0.
GOOGLE_CONTENTS = [
    {"role": "user", "parts": [{"text": "a.py ne yapıyor?"}]},
    {"role": "model", "parts": [
        {"text": "Bakıyorum."},
        {"function_call": {"name": "read_file", "args": {"file_path": "a.py"}}}]},
    {"role": "user", "parts": [
        {"text": "print('ğ')"},
        {"function_response": {"name": "read_file", "response": {"result": "print('ğ')"}}}]},
]
GOOGLE_TOOLS = [{"function_declarations": [tool["function"]]} for tool in TOOLS]
GOOGLE_PARTS = [*GOOGLE_CONTENTS, *GOOGLE_TOOLS, MESSAGES[0]["content"]]


def _candidate(*parts: dict, finish: str | None = None, usage: dict | None = None) -> dict:
    candidate = {"content": {"role": "model", "parts": list(parts)}} if parts else {}
    if finish:
        candidate["finishReason"] = finish
    return {"candidates": [candidate]} | ({"usageMetadata": usage} if usage else {})


def _google_tokens(prompt, total, candidates=None, thoughts=None, cached=None) -> dict:
    counts = {"promptTokenCount": prompt, "candidatesTokenCount": candidates,
              "thoughtsTokenCount": thoughts, "cachedContentTokenCount": cached,
              "totalTokenCount": total}
    return {name: value for name, value in counts.items() if value is not None}


def _google_call(name: str, arguments: dict) -> dict:
    return {"functionCall": {"name": name, "args": arguments}, "thoughtSignature": SIGNATURE}


_TRAILER = _google_tokens(1000, 1070, 50, 20, 800)
_CUMULATIVE = [_google_tokens(100, 103, 3), _google_tokens(100, 113, 9, 4, 0)]
_BLOCKED = {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": _google_tokens(100, 100)}

GOOGLE_REPLIES = [
    Reply("cap-then-usage", CONSTRUCTED, Usage(1000, 70, 20, 800, Stop.LENGTH), text="yarım",
          stream=[_candidate({"text": "yarım"}, finish="MAX_TOKENS"), {"usageMetadata": _TRAILER}],
          whole=_candidate({"text": "yarım"}, finish="MAX_TOKENS", usage=_TRAILER),
          old_chat={"total_tokens": 1070}),
    Reply("stop-with-calls", CONSTRUCTED, Usage(120, 8, None, None, Stop.TOOL_CALLS),
          calls=(READ, LIST),
          stream=[_candidate(_google_call(*READ)),
                  _candidate(_google_call(*LIST), finish="STOP", usage=_google_tokens(120, 128, 8))],
          whole=_candidate(_google_call(*READ), _google_call(*LIST), finish="STOP",
                           usage=_google_tokens(120, 128, 8)),
          old_stream=({"total_tokens": 128},), old_chat={"total_tokens": 128}),
    Reply("cumulative-counts", CONSTRUCTED, Usage(100, 13, 4, 0, Stop.END), text="tamam",
          stream=[_candidate({"text": "ta"}, usage=_CUMULATIVE[0]),
                  _candidate({"text": "mam"}, finish="STOP", usage=_CUMULATIVE[1])],
          whole=_candidate({"text": "tamam"}, finish="STOP", usage=_CUMULATIVE[1]),
          old_stream=({"total_tokens": 103}, {"total_tokens": 113}),
          old_chat={"total_tokens": 113}),
    Reply("all-thought", CONSTRUCTED, Usage(100, 64, 64, None, Stop.LENGTH),
          stream=[_candidate(finish="MAX_TOKENS", usage=_google_tokens(100, 164, thoughts=64))],
          whole=_candidate(finish="MAX_TOKENS", usage=_google_tokens(100, 164, thoughts=64)),
          old_stream=({"total_tokens": 164},), old_chat={"total_tokens": 164}),
    # Gemma 4 sends its thinking unasked.
    Reply("marked-thought", CONSTRUCTED, Usage(120, 28, 20, None, Stop.TOOL_CALLS),
          text="Bakıyorum.", reasoning="Önce dosya.", calls=(READ,),
          stream=[_candidate({"text": "Önce ", "thought": True}),
                  _candidate({"text": "dosya.", "thought": True}, {"text": "Bakıyorum."}),
                  _candidate(_google_call(*READ), finish="STOP",
                             usage=_google_tokens(120, 148, 8, 20))],
          whole=_candidate({"text": "Önce dosya.", "thought": True}, {"text": "Bakıyorum."},
                           _google_call(*READ), finish="STOP",
                           usage=_google_tokens(120, 148, 8, 20)),
          old_stream=({"total_tokens": 148},), old_chat={"total_tokens": 148}),
    Reply("filtered", CONSTRUCTED, Usage(100, None, None, None, Stop.OTHER), text="ya",
          stream=[_candidate({"text": "ya"}),
                  _candidate(finish="SAFETY", usage=_google_tokens(100, 100))],
          whole=_candidate({"text": "ya"}, finish="SAFETY", usage=_google_tokens(100, 100)),
          old_stream=({"total_tokens": 100},), old_chat={"total_tokens": 100}),
    Reply("prompt-blocked", CONSTRUCTED, Usage(100, None, None, None, None),
          stream=[_BLOCKED], whole=_BLOCKED),
    Reply("nothing-reported", CONSTRUCTED, Usage(None, None, None, None, None), text="ok",
          stream=[_candidate({"text": "ok"})], whole=_candidate({"text": "ok"}),
          old_chat={"total_tokens": 0}),
]


def _google_server(monkeypatch, *replies, listing=None) -> ChatServer:
    """The SDK's real client over a scripted transport, built where the driver builds its own."""
    server = ChatServer(httpx2, *replies, listing=listing)
    real = genai.Client

    def factory(**kwargs):
        options = types.HttpOptions(
            base_url="https://llm.test", httpx_async_client=server.http_client()
        )
        return real(**kwargs, http_options=options)

    monkeypatch.setattr(genai, "Client", factory)
    return server


def _google_reply(reply: Reply, mode: str) -> httpx2.Response:
    if mode == "chat":
        return httpx2.Response(200, json=reply.whole)
    return _sse_response(_sse(*reply.stream, done=False))


def _google_sent(server: ChatServer) -> list:
    """The parts of each request, read back from the SDK's own spelling: camel-case names, capital
    type names, all declarations in one tool, the system text as content."""
    names = {"functionCall": "function_call", "functionResponse": "function_response",
             '"OBJECT"': '"object"', '"STRING"': '"string"'}
    sent = []
    for body in server.chats:
        text = json.dumps(body)
        for theirs, ours in names.items():
            text = text.replace(theirs, ours)
        body = json.loads(text)
        declared = [d for tool in body.get("tools", []) for d in tool["functionDeclarations"]]
        sent.append([*body["contents"], *({"function_declarations": [d]} for d in declared),
                     *(part["text"] for part in body["systemInstruction"]["parts"])])
    return sent


@pytest.mark.asyncio
@both_modes
@both_wrappings
@pytest.mark.parametrize("reply", GOOGLE_REPLIES, ids=lambda r: r.id)
async def test_google_replies(monkeypatch, mode, wrapped, reply):
    """Baseline regression: the usage event without a candidate is dropped, no reply says why it
    stopped, a whole reply without content is an AttributeError, and marked thinking is part of
    the reply."""
    server = _google_server(monkeypatch, _google_reply(reply, mode))
    provider = make_provider("google", base_url=None)

    await check_reply(
        wrap(provider, attempts=reply.attempts) if wrapped else provider, reply, mode,
        lambda: _google_sent(server), GOOGLE_PARTS,
    )


def _google_error(message: str) -> httpx2.Response:
    return httpx2.Response(
        400, json={"error": {"code": 400, "message": message, "status": "INVALID_ARGUMENT"}}
    )


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off"])
@pytest.mark.parametrize(
    "message, figures",
    [
        pytest.param("The input token count (1200000) exceeds the maximum number of tokens allowed "
                     "(1048576).", {"window": 1048576, "request": 1200000}, id="both-figures"),
        pytest.param("The input token count exceeds the maximum number of tokens allowed 1048576.",
                     {"window": 1048576}, id="limit-only"),
    ],
)
async def test_google_limits_and_errors(
    monkeypatch, loguru_caplog, mode, wrapper, message, figures
):
    """Baseline regression: the model's two limits go unread, and an input above the first one
    is the SDK's error, logged as a fault."""
    model = {"name": "models/m", "inputTokenLimit": 1048576, "outputTokenLimit": 65536}
    server = _google_server(
        monkeypatch, _google_error(message), listing=httpx2.Response(200, json=model)
    )
    provider = make_provider("google", base_url=None)
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper == "retry-on")

    limits = await provider_limits(provider, "m")

    assert limits == Limits(None, 1048576, 65536, {
        "max_input": "input_token_limit", "max_output": "output_token_limit"})
    assert (len(server.lookups), len(server.chats)) == (1, 0)
    await check_refusal(provider, mode, GOOGLE_PARTS, message=message, **figures)
    assert len(server.chats) == 1
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, expected",
    [
        pytest.param(lambda _: httpx2.Response(404, json={"error": {"code": 404}}), UNKNOWN,
                     id="http-404"),
        pytest.param(lambda _: httpx2.Response(500, json={"error": {"code": 500}}), UNKNOWN,
                     id="http-500"),
        pytest.param(lambda _: httpx2.Response(200, json={"name": "models/m"}), UNKNOWN,
                     id="no-figures"),
        pytest.param(lambda _: httpx2.Response(200, json={"name": "models/m", "inputTokenLimit": 0}),
                     Limits(None, 0, None, {"max_input": "input_token_limit"}), id="zero"),
        pytest.param(None, UNKNOWN, id="no-server"),
    ],
)
async def test_google_unknown_limits(monkeypatch, answer, expected):
    """Baseline regression: nobody asks. A lookup that fails or names no figure is unknown, and a
    0 it names is a figure."""
    server = _google_server(monkeypatch)

    def respond(request):
        server.lookups.append(request.url.path)
        if answer is None:
            raise httpx2.ConnectError("refused")
        return answer(request)

    server.http_client = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

    limits = await provider_limits(make_provider("google", base_url=None), "m")

    assert [path.split("/")[-2:] for path in server.lookups] == [["models", "m"]]
    assert limits == expected


@pytest.mark.asyncio
@both_modes
async def test_google_unrelated_argument_error(monkeypatch, loguru_caplog, mode):
    """Preservation: another INVALID_ARGUMENT stays the SDK's error, with its traceback logged."""
    _google_server(monkeypatch, _google_error('Unknown name "additional_properties" at tools[0]'))

    out = await collect(make_provider("google", base_url=None), mode)

    assert type(out.error) is genai_errors.ClientError
    assert (out.error.code, out.error.status) == (400, "INVALID_ARGUMENT")
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == [
        "Gemini chat failed" if mode == "chat" else "Gemini streaming failed"
    ]


@pytest.mark.asyncio
async def test_interleaved_google_requests(monkeypatch):
    """Baseline regression: no facts. A signed call on a second request, run whole between the
    first one's stop and its usage, changes neither."""
    held = HeldBody(_sse(GOOGLE_REPLIES[0].stream[0], done=False),
                    _sse(GOOGLE_REPLIES[0].stream[1], done=False))
    quick = _sse(_candidate(_google_call(*READ), finish="STOP", usage=_google_tokens(10, 12, 2)),
                 done=False)
    _google_server(
        monkeypatch, lambda body: _sse_response(quick if len(body["contents"]) == 1 else held)
    )
    provider = make_provider("google", base_url=None)

    first, second = await run_between(
        collect(provider, "stream"), held,
        collect(provider, "stream", [{"role": "user", "content": "kısa"}], None),
    )

    assert (first.error, second.error) == (None, None)
    assert (first.text, second.calls) == ("yarım", [READ])
    assert first.facts == [Usage(1000, 70, 20, 800, Stop.LENGTH, chars(*GOOGLE_PARTS))]
    assert second.facts == [Usage(10, 2, None, None, Stop.TOOL_CALLS, chars(
        {"role": "user", "parts": [{"text": "kısa"}]}))]


# -- GLM: chat completions through ZhipuAI's client over httpx --------------------------------------


def _fragment(arguments, call_id="", name=None, index=0) -> dict:
    """A tool call, whole or in part: GLM names it in the first part only."""
    function = {"arguments": arguments} | ({"name": name} if name else {})
    return {"tool_calls": [
        {"index": index, "id": call_id, "type": "function", "function": function}]}


def _whole_calls(*calls: tuple[str, dict]) -> dict:
    return {"tool_calls": [
        {"index": n, "id": f"call_{n}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(arguments)}}
        for n, (name, arguments) in enumerate(calls)
    ]}


_GLM_CALL_PARTS = [
    _fragment('{"file_path": ', "call_0", "read_file"), _fragment('"a.py"}'),
    _fragment('{"path": ', "call_1", "file_explorer", 1), _fragment('"."}', index=1),
]


def _sent(server: Any) -> list:
    return [[*chat["messages"], *chat["tools"]] for chat in server.chats]


def _glm_whole(message: dict, finish: str | None, usage: dict | None) -> dict:
    return {"id": "c", "model": "m", "created": 0, "usage": usage, "choices": [
        {"index": 0, "finish_reason": finish, "message": {"role": "assistant", **message}}]}


def _glm_reply(name, usage, *, finish="stop", reported=_PLAIN) -> Reply:
    return Reply(
        name, CONSTRUCTED, usage, text="tamam",
        stream=[_event({"content": "tamam"}), _event({}, finish),
                *([_event(usage=reported)] if reported else [])],
        whole=_glm_whole({"content": "tamam"}, finish, reported),
        old_chat={"total_tokens": reported["total_tokens"]} if reported else None,
    )


GLM_REPLIES = [
    _glm_reply("stop-then-usage", Usage(120, 8, 3, 64, Stop.END),
               reported=_tokens(120, 8, cached=64, reasoning=3)),
    _glm_reply("no-details", Usage(120, 8, None, None, Stop.END)),
    _glm_reply("no-usage", Usage(None, None, None, None, Stop.END), reported=None),
    _glm_reply("length", Usage(120, 8, None, None, Stop.LENGTH), finish="length"),
    _glm_reply("filtered", Usage(120, 8, None, None, Stop.OTHER), finish="sensitive"),
    _glm_reply("no-stop", Usage(120, 8, None, None, None), finish=None),
    Reply("parallel-calls", CONSTRUCTED, Usage(120, 8, None, None, Stop.TOOL_CALLS),
          calls=(READ, LIST),
          stream=[*(_event(part) for part in _GLM_CALL_PARTS), _event({}, "tool_calls"),
                  _event(usage=_PLAIN)],
          whole=_glm_whole({"content": None, **_whole_calls(READ, LIST)}, "tool_calls", _PLAIN),
          old_chat={"total_tokens": 128}),
]


def _glm_server(monkeypatch, *replies) -> ChatServer:
    server = ChatServer(httpx, *replies)
    real = zhipuai.ZhipuAI
    monkeypatch.setattr(
        zhipuai, "ZhipuAI", lambda **kwargs: real(**kwargs, http_client=server.blocking_client())
    )
    return server


def _glm_stream(*events: dict, done: bool = True) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=_sse(*events, done=done))


def _glm_provider():
    return make_provider("glm", api_key="id.secret")  # the SDK signs a token with the secret


@pytest.mark.asyncio
@both_modes
@both_wrappings
@pytest.mark.parametrize("reply", GLM_REPLIES, ids=lambda r: r.id)
async def test_glm_replies(monkeypatch, mode, wrapped, reply):
    """Baseline regression: the usage event without choices is dropped and the stop is not read."""
    server = _glm_server(monkeypatch, httpx.Response(200, json=reply.whole) if mode == "chat"
                         else _glm_stream(*reply.stream))
    provider = _glm_provider()

    await check_reply(
        wrap(provider) if wrapped else provider, reply, mode, lambda: _sent(server),
        [*MESSAGES, *TOOLS],
    )


# -- GLM: errors, copies and threads ---------------------------------------------------------------

_GLM_LONG = "Prompt exceeds max length"


def _glm_error(code, message=_GLM_LONG) -> dict:
    return {"error": {"code": code, "message": message}}


GLM_REFUSALS = [
    # id, modes, reply, text before it
    ("text-code", MODES, lambda: httpx.Response(400, json=_glm_error("1261")), ""),
    ("number-code", MODES, lambda: httpx.Response(400, json=_glm_error(1261)), ""),
    ("stream-text-code", ("stream",), lambda: _glm_stream(_glm_error("1261"), done=False), ""),
    ("stream-number-code", ("stream",),
     lambda: _glm_stream(_event({"content": "yarım"}), _glm_error(1261), done=False), "yarım"),
    ("stream-nested", ("stream",),
     lambda: _glm_stream({"error": _glm_error("1261")}, done=False), ""),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off"])
@pytest.mark.parametrize(
    "mode, reply, text",
    [pytest.param(mode, *rest, id=f"{name}-{mode}")
     for name, modes, *rest in GLM_REFUSALS for mode in modes],
)
async def test_glm_refusals(monkeypatch, loguru_caplog, wrapper, mode, reply, text):
    """Baseline regression: a refusal for length is the SDK's error or the driver's own."""
    server, provider = _glm_server(monkeypatch, reply()), _glm_provider()
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper == "retry-on")

    await check_refusal(provider, mode, [*MESSAGES, *TOOLS], message=_GLM_LONG, text=text)
    assert len(server.chats) == 1
    assert loguru_caplog.only("ERROR").messages == []


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(lambda: httpx.Response(400, json=_glm_error("1210", "bad argument")),
                     id="other-code"),
        pytest.param(lambda: httpx.Response(400, text="1261"), id="no-json"),
    ],
)
async def test_glm_non_length_errors(monkeypatch, loguru_caplog, mode, reply):
    """Preservation: an error that does not show the input was too long stays as it is."""
    _glm_server(monkeypatch, reply())

    out = await collect(_glm_provider(), mode)

    assert type(out.error) is zhipuai.APIRequestFailedError
    assert loguru_caplog.only("ERROR").messages == []


def _hold_entry(monkeypatch) -> HeldEntry:
    """Hold the first request at the SDK's blocking entry, before the SDK reads its arguments."""
    held = HeldEntry(Completions.create)
    monkeypatch.setattr(Completions, "create", lambda self, **kwargs: held(self, **kwargs))
    return held


def _glm_scripted(monkeypatch, mode: str) -> tuple[Any, Any]:
    """Answers a long request with two calls and a short one with a text cut for length."""
    long, short = (
        httpx.Response(200, json=r.whole) if mode == "chat" else _glm_stream(*r.stream)
        for r in (GLM_REPLIES[-1], GLM_REPLIES[3])
    )
    return _glm_server(
        monkeypatch, lambda chat: long if len(chat["messages"]) > 1 else short
    ), _glm_provider()


@pytest.mark.asyncio
@both_modes
async def test_worker_attempt_snapshot(monkeypatch, mode):
    """Baseline regression: the worker thread reads the caller's own lists, which may have changed
    by the time the SDK gets to them."""
    server, provider = _glm_scripted(monkeypatch, mode)
    held = _hold_entry(monkeypatch)
    history, offered = json.loads(json.dumps(MESSAGES)), list(TOOLS)

    async def change():
        history[1]["content"] = "başka"
        history.append({"role": "user", "content": "sonradan"})
        offered.clear()

    out, _ = await run_between(collect(provider, mode, history, offered), held, change())

    assert out.error is None
    assert _sent(server) == [[*MESSAGES, *TOOLS]]
    assert [u.request_chars for u in out.facts] == [chars(*MESSAGES, *TOOLS)]


@pytest.mark.asyncio
@both_modes
async def test_interleaved_glm_requests(monkeypatch, mode):
    """Baseline regression: no facts. The second request runs whole while the first one waits in
    its worker, and neither takes the other's calls, figures or stop."""
    _, provider = _glm_scripted(monkeypatch, mode)
    held = _hold_entry(monkeypatch)
    other = [{"role": "user", "content": "kısa"}]

    first, second = await run_between(
        collect(provider, mode), held, collect(provider, mode, other, None)
    )

    assert (first.error, second.error) == (None, None)
    assert (first.calls, second.text) == ([READ, LIST], "tamam")
    assert first.facts == [
        Usage(120, 8, None, None, Stop.TOOL_CALLS, chars(*MESSAGES, *TOOLS))
    ]
    assert second.facts == [Usage(120, 8, None, None, Stop.LENGTH, chars(*other))]


# -- Anthropic: the real client over SSE, in both modes --------------------------------------------

ANTHROPIC_PARTS = [
    MESSAGES[1],
    {"role": "assistant", "content": [
        {"type": "text", "text": "Bakıyorum."},
        {"type": "tool_use", "id": "call_1", "name": READ[0], "input": READ[1]}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "call_1", "content": "print('ğ')"}]},
    *({"name": tool["function"]["name"], "description": tool["function"]["description"],
       "input_schema": tool["function"]["parameters"]} for tool in TOOLS),
    MESSAGES[0]["content"],
]


def _started(**usage) -> dict:
    return {"type": "message_start", "message": {
        "id": "msg", "type": "message", "role": "assistant", "model": "m", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"output_tokens": 1, **usage}}}


def _block(index: int, block: dict) -> dict:
    return {"type": "content_block_start", "index": index, "content_block": block}


def _delta(index: int, **delta) -> dict:
    return {"type": "content_block_delta", "index": index, "delta": delta}


def _json_part(index: int, text: str) -> dict:
    return _delta(index, type="input_json_delta", partial_json=text)


def _tool_use(index: int, name: str) -> dict:
    return _block(index, {"type": "tool_use", "id": f"toolu_{index}", "name": name, "input": {}})


def _counted(stop: str | None, output: int, **usage) -> dict:
    return {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": output, **usage}}


_TEXT = (_block(0, {"type": "text", "text": ""}), _delta(0, type="text_delta", text="ta"),
         _delta(0, type="text_delta", text="mam"), {"type": "content_block_stop", "index": 0})
_CACHE = {"cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500}
_THINKING = {"output_tokens_details": {"thinking_tokens": 30}}


def _anthropic_reply(name, usage, body, *counted, old_chat, start=None, **made) -> Reply:
    """``old_chat`` is the total without the cached parts; a stream names its output alone."""
    return Reply(
        name, CONSTRUCTED, usage,
        stream=[_started(**({"input_tokens": 100} if start is None else start)), *body, *counted,
                {"type": "message_stop"}],
        old_stream=tuple({"total_tokens": event["usage"]["output_tokens"]} for event in counted),
        old_chat={"total_tokens": old_chat}, **made)


ANTHROPIC_REPLIES = [
    _anthropic_reply(
        "window", Usage(9600, 42, 30, 9000, Stop.WINDOW), _TEXT,
        _counted("model_context_window_exceeded", 42, **_THINKING),
        start={"input_tokens": 100, **_CACHE}, old_chat=142, text="tamam"),
    _anthropic_reply(
        "output-cap-counts-repeated", Usage(9600, 42, 30, 9000, Stop.OUTPUT_CAP), _TEXT,
        _counted(None, 20, input_tokens=100, **_CACHE),
        _counted("max_tokens", 42, input_tokens=100, **_CACHE, **_THINKING),
        start={"input_tokens": 100, **_CACHE}, old_chat=142, text="tamam"),
    _anthropic_reply(
        "end-turn-nothing-cached", Usage(100, 42, None, None, Stop.END), _TEXT,
        _counted("end_turn", 42), old_chat=142, text="tamam"),
    _anthropic_reply(
        "stop-sequence", Usage(100, 42, None, 0, Stop.END), _TEXT,
        _counted("stop_sequence", 42), start={"input_tokens": 100, "cache_read_input_tokens": 0},
        old_chat=142, text="tamam"),
    _anthropic_reply(
        "refusal", Usage(100, 42, None, None, Stop.OTHER), _TEXT, _counted("refusal", 42),
        old_chat=142, text="tamam"),
    _anthropic_reply(
        "interleaved-tools", Usage(100, 42, None, None, Stop.TOOL_CALLS),
        [*_TEXT, _tool_use(1, READ[0]), _tool_use(2, LIST[0]), _json_part(1, '{"file_path": '),
         _json_part(2, '{"path": '), _json_part(1, '"a.py"}'), _json_part(2, '"."}')],
        _counted("tool_use", 42), old_chat=142, text="tamam", calls=(READ, LIST)),
    _anthropic_reply(
        "tool-without-input", Usage(100, 42, None, None, Stop.TOOL_CALLS),
        [_tool_use(0, LIST[0]), _json_part(0, "")], _counted("tool_use", 42), old_chat=142,
        calls=((LIST[0], {}),)),
]


def _anthropic_server(monkeypatch, *replies, listing=None) -> ChatServer:
    server = ChatServer(httpx2, *replies, listing=listing)
    patch_anthropic(monkeypatch, server)
    return server


def _anthropic_stream(*events: dict) -> httpx2.Response:
    return _sse_response(anthropic_sse(*events).encode())


def _anthropic_sent(server: ChatServer) -> list:
    return [[*body["messages"], *body["tools"], body["system"]] for body in server.chats]


@pytest.mark.asyncio
@both_modes
@both_wrappings
@pytest.mark.parametrize("reply", ANTHROPIC_REPLIES, ids=lambda r: r.id)
async def test_anthropic_replies(monkeypatch, mode, wrapped, reply):
    """Baseline regression: a stream says nothing of its prompt or its stop, and the SDK refuses a
    whole reply of this length before it sends the request."""
    server = _anthropic_server(monkeypatch, _anthropic_stream(*reply.stream))
    provider = make_provider("anthropic")

    await check_reply(
        wrap(provider) if wrapped else provider, reply, mode, lambda: _anthropic_sent(server),
        ANTHROPIC_PARTS,
    )
    assert ([body["max_tokens"] for body in server.chats], server.lookups) == ([64000], [])


_PROMPT_LONG = "prompt is too long: 250000 tokens > 200000 maximum"


def _anthropic_error(message: str) -> dict:
    return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off"])
@pytest.mark.parametrize("arrives", ["http-400", "stream-opened", "after-text"])
@pytest.mark.parametrize(
    "message, figures",
    [(_PROMPT_LONG, {"window": 200000, "request": 250000}), ("prompt is too long", {})],
    ids=["numbered", "unnumbered"],
)
async def test_anthropic_limits_and_refusal(
    monkeypatch, loguru_caplog, mode, wrapper, arrives, message, figures
):
    """Baseline regression: the model's limits go unread, and a prompt that is too long is the
    SDK's error, logged as a fault."""
    error = _anthropic_error(message)
    answer = {
        "http-400": lambda: httpx2.Response(400, json=error),
        "stream-opened": lambda: _anthropic_stream(error),
        "after-text": lambda: _anthropic_stream(_started(input_tokens=1), *_TEXT, error),
    }[arrives]
    server = _anthropic_server(
        monkeypatch,
        # A request for a whole reply has no stream to refuse it in.
        lambda body: answer() if body.get("stream") else httpx2.Response(400, json=error),
        listing=anthropic_model(max_input_tokens=1000000, max_tokens=64000),
    )
    provider = make_provider("anthropic")
    if wrapper != "bare":
        provider = wrap(provider, enabled=wrapper == "retry-on")

    limits = await provider_limits(provider, "m")

    await check_refusal(
        provider, mode, ANTHROPIC_PARTS, message=message,
        text="tamam" if (arrives, mode) == ("after-text", "stream") else "", **figures,
    )
    assert limits == Limits(
        1000000, None, 64000, {"window": "max_input_tokens", "max_output": "max_tokens"}
    )
    assert (server.lookups, len(server.chats)) == (["/v1/models/m"], 1)
    assert loguru_caplog.only("ERROR").messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, expected",
    [
        pytest.param(lambda: anthropic_model(max_tokens=64000),
                     Limits(None, None, 64000, {"max_output": "max_tokens"}), id="no-window"),
        pytest.param(anthropic_model, UNKNOWN, id="neither"),
        pytest.param(lambda: anthropic_model(max_input_tokens=0, max_tokens=0),
                     Limits(0, None, 0, {"window": "max_input_tokens",
                                         "max_output": "max_tokens"}), id="zero"),
        pytest.param(lambda: httpx2.Response(404, json=_anthropic_error("model: m")), UNKNOWN,
                     id="http-404"),
        pytest.param(lambda: httpx2.Response(401, json=_anthropic_error("invalid x-api-key")),
                     UNKNOWN, id="http-401"),
    ],
)
async def test_anthropic_incomplete_limits(monkeypatch, answer, expected):
    """Baseline regression for the cases with a figure, preservation for the others: what the
    server does not say stays unknown, a 0 it says stays 0, and the driver raises nothing."""
    _anthropic_server(monkeypatch, listing=answer())

    assert await provider_limits(make_provider("anthropic"), "m") == expected


@pytest.mark.asyncio
@both_modes
async def test_anthropic_unrelated_argument_error(monkeypatch, loguru_caplog, mode):
    """Preservation: another refused request is the SDK's error, logged once by the driver."""
    _anthropic_server(
        monkeypatch, httpx2.Response(400, json=_anthropic_error("temperature: too high"))
    )

    out = await collect(make_provider("anthropic"), mode, options=OPTIONS)

    assert type(out.error).__name__ == "BadRequestError"
    assert len(loguru_caplog.only("ERROR").messages) == 1


@pytest.mark.asyncio
@both_modes
async def test_interleaved_claude_requests(monkeypatch, mode):
    """Baseline regression: neither request names its prompt or stop. The second one runs whole
    after the first one's start event, and each keeps its own counts and the model's maximum."""
    other = [{"role": "user", "content": "kısa"}]
    long, short = ANTHROPIC_REPLIES[1], ANTHROPIC_REPLIES[3]
    held = HeldBody(
        anthropic_sse(long.stream[0]).encode(), anthropic_sse(*long.stream[1:]).encode()
    )
    server = _anthropic_server(
        monkeypatch,
        lambda body: _sse_response(held) if len(body["messages"]) > 1
        else _anthropic_stream(*short.stream),
        listing=anthropic_model(max_tokens=64000),
    )
    provider = make_provider("anthropic")

    first, second = await run_between(
        collect(provider, mode), held, collect(provider, mode, other, None)
    )

    assert (first.error, second.error) == (None, None)
    assert first.facts == [replace(long.usage, request_chars=chars(*ANTHROPIC_PARTS))]
    assert second.facts == [replace(short.usage, request_chars=chars(*other))]
    assert [body["max_tokens"] for body in server.chats] == [64000, 64000]


# -- Every driver, and a driver from before the facts ----------------------------------------------


def _serve_openai(monkeypatch, driver, reply, mode):
    server = _openai_server(monkeypatch, _openai_reply(reply) if reply else _refused(_PROMPT))
    return make_provider(driver), lambda: _sent(server)


def _serve_ollama(monkeypatch, driver, reply, mode):
    server = OllamaServer(
        ollama_http.stream(*reply.stream) if reply else ollama_http.refused(400, NUMBERED)
    ).patch(monkeypatch)
    return make_provider(driver, chat_protocol="ollama"), lambda: _ollama_sent(server)


def _serve_anthropic(monkeypatch, driver, reply, mode):
    server = _anthropic_server(
        monkeypatch, _anthropic_stream(*reply.stream) if reply
        else httpx2.Response(400, json=_anthropic_error(_PROMPT_LONG)),
    )
    return make_provider(driver), lambda: _anthropic_sent(server)


def _serve_google(monkeypatch, driver, reply, mode):
    server = _google_server(
        monkeypatch, _google_reply(reply, mode) if reply else _google_error(_GOOGLE_LONG)
    )
    return make_provider(driver, base_url=None), lambda: _google_sent(server)


def _serve_glm(monkeypatch, driver, reply, mode):
    if reply is None:
        answer = httpx.Response(400, json=_glm_error("1261"))
    else:
        answer = (httpx.Response(200, json=reply.whole) if mode == "chat"
                  else _glm_stream(*reply.stream))
    server = _glm_server(monkeypatch, answer)
    return _glm_provider(), lambda: _sent(server)


_GOOGLE_LONG = ("The input token count (1200000) exceeds the maximum number of tokens allowed "
                "(1048576).")
_CHAT_PARTS = [*MESSAGES, *TOOLS]
# driver: its replies, the parts it sends, its server, and its refusal for length
FAMILIES = {
    "openai": (OPENAI_REPLIES, _CHAT_PARTS, _serve_openai,
               {"message": _PROMPT["message"], "window": 8192, "request": 9000}),
    "deepseek": (OPENAI_REPLIES, _CHAT_PARTS, _serve_openai,
                 {"message": _PROMPT["message"], "window": 8192, "request": 9000}),
    "ollama": ([reply for protocol, reply in OLLAMA_REPLIES if protocol == "ollama"],
               _ollama_parts("ollama"), _serve_ollama,
               {"message": NUMBERED, "window": 4096, "request": 8215}),
    "anthropic": (ANTHROPIC_REPLIES, ANTHROPIC_PARTS, _serve_anthropic,
                  {"message": _PROMPT_LONG, "window": 200000, "request": 250000}),
    "google": (GOOGLE_REPLIES, GOOGLE_PARTS, _serve_google,
               {"message": _GOOGLE_LONG, "window": 1048576, "request": 1200000}),
    "glm": (GLM_REPLIES, _CHAT_PARTS, _serve_glm, {"message": _GLM_LONG}),
}
CANONICAL = ("openai", "ollama", "deepseek", "anthropic", "google", "glm")


@pytest.mark.asyncio
@both_modes
@both_wrappings
@pytest.mark.parametrize("driver", CANONICAL)
async def test_canonical_reply_coverage(monkeypatch, driver, mode, wrapped):
    """Preservation, for Anthropic a baseline regression: every built-in driver answers a text reply, a reply with calls and a refusal
    for length through this suite, and a new driver has to join it."""
    assert set(ProviderOrchestrator().available_drivers()) == set(CANONICAL) == set(FAMILIES)
    replies, parts, serve, refusal = FAMILIES[driver]
    usable = [reply for reply in replies if (reply.whole or reply.stream) and reply.origin]
    text = next(reply for reply in usable if reply.text and not reply.calls)
    calls = next(reply for reply in usable if reply.calls)

    for reply in (text, calls):
        with monkeypatch.context() as patch:
            provider, sent = serve(patch, driver, reply, mode)
            await check_reply(wrap(provider) if wrapped else provider, reply, mode, sent, parts)
    with monkeypatch.context() as patch:
        provider, _ = serve(patch, driver, None, mode)
        await check_refusal(wrap(provider) if wrapped else provider, mode, parts, **refusal)


class OldPlugin:
    """A plugin's driver from before the facts, without AIProvider: the two calls, old fields,
    and a helper that shares its name with a step ayder's own drivers may have."""

    def __init__(self, config, interaction_sink=None):
        self.prepared = 0

    def prepare(self):
        self.prepared += 1

    async def chat(self, messages, model, tools=None, options=None, verbose=False):
        return NormalizedStreamChunk(content="ok", usage={"total_tokens": 7})

    async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        yield NormalizedStreamChunk(content="ok", usage={"total_tokens": 7})


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wrapper", ["bare", "retry-on", "retry-off", "nested"])
async def test_legacy_registered_plugin(mode, wrapper):
    """Preservation, in the wrapper a baseline regression: a registered driver without the new
    methods answers as before, its limits are unknown, its request is counted as plain JSON and
    its own ``prepare`` is left alone."""
    orchestrator = ProviderOrchestrator()
    orchestrator.register("old", f"{__name__}.OldPlugin")
    plugin = orchestrator.create(SimpleNamespace(driver="old"))
    provider = plugin if wrapper == "bare" else wrap(plugin, enabled=wrapper != "retry-off")
    if wrapper == "nested":
        provider = wrap(provider)

    out = await collect(provider, mode)

    assert (out.text, out.old, out.facts, out.error) == ("ok", [{"total_tokens": 7}], [], None)
    assert plugin.prepared == 0
    assert await provider_limits(provider, "m") == UNKNOWN
    assert provider_request_chars(provider, "m", MESSAGES, TOOLS) == chars(*MESSAGES, *TOOLS)

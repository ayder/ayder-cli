"""The Ollama driver posts its chat request itself (Context 1, step 4).

The SDK's ``chat()`` cannot send ``truncate`` or ``shift``, so the driver posts to ``/api/chat``
through the SDK's own HTTP client. Everything but those two fields stays what the SDK sent: body,
host, headers, timeouts, redirects, errors.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import platform

import httpx
import ollama
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers.impl.ollama import OllamaProvider
from ayder_cli.providers.impl.ollama_drivers.generic_xml import GenericXMLDriver
from ayder_cli.providers.request_slots import RequestSlots
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.providers.facts_suite import MESSAGES, TOOLS, HeldBody
from tests.providers.llm_http_fakes import RecordingSleep
from tests.providers.ollama_http import OllamaServer, call, event, ndjson, refused, stream

HI = [{"role": "user", "content": "hi"}]
OK = stream(event("ok", done=True, done_reason="stop"))
DONE = event(done=True, done_reason="stop")

# MESSAGES as the Ollama API takes it: no reasoning, no call ids, arguments decoded, tool_name.
CONVERTED = [
    MESSAGES[0],
    MESSAGES[1],
    {"role": "assistant", "content": "Bakıyorum.",
     "tool_calls": [call("read_file", {"file_path": "a.py"})]},
    {"role": "tool", "content": "print('ğ')", "tool_name": "read_file"},
]


def _provider(**config) -> OllamaProvider:
    return OllamaProvider(Config(provider="p", driver="ollama", model="m", **config))


async def _drain(provider, messages=None, tools=None) -> list:
    return [c async for c in provider.stream_with_tools(messages or HI, "m", tools)]


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["ollama", "xml"])
@pytest.mark.parametrize("tools", [TOOLS, [], None], ids=["tools", "empty", "none"])
@pytest.mark.parametrize(
    "config, think",
    [({}, True), ({"think": True}, True), ({"think": False}, False), ({"think": None}, None)],
    ids=["omitted", "true", "false", "null"],
)
async def test_chat_body_matches_sdk_plus_switches(monkeypatch, protocol, tools, config, think):
    """Baseline regression: the request lets the server cut and shift the history in silence."""
    messages, native = CONVERTED, protocol == "ollama"
    if not native:  # the tools travel in the system message
        system = GenericXMLDriver().render_tools_into_messages(MESSAGES, tools or [])[0]
        messages = [system, *CONVERTED[1:]]
    sdk = OllamaServer(OK)
    async for _ in await sdk.client().chat(
        "m", messages, tools=tools if native else None, stream=True, keep_alive=-1, think=think,
    ):
        pass

    server = OllamaServer(OK).patch(monkeypatch)
    await _drain(_provider(chat_protocol=protocol, **config), MESSAGES, tools)

    assert ("think" in sdk.chats[0]) is (think is not None)
    assert server.chats == [{**sdk.chats[0], "truncate": False, "shift": False}]


@pytest.mark.asyncio
async def test_null_url_uses_environment_host(monkeypatch):
    """Baseline regression: an explicit ``base_url`` of None ends in an AttributeError."""
    monkeypatch.setenv("OLLAMA_HOST", "http://env.test:9999/ollama")
    server = OllamaServer(OK).patch(monkeypatch)

    failure = None
    try:
        await _drain(_provider(base_url=None))
    except AttributeError as exc:
        failure = exc

    assert failure is None
    assert [str(r.url) for r in server.requests] == [
        "http://env.test:9999/ollama/api/show", "http://env.test:9999/ollama/api/chat",
    ]


@pytest.mark.asyncio
async def test_chat_keeps_all_native_calls(monkeypatch):
    """Baseline regression: ``chat()`` keeps the calls of the last event that has any."""
    first, second = call("read_file", {"file_path": "a.py"}), call("bash", {"command": "ls"})
    OllamaServer(stream(event(calls=[first]), event(calls=[second]), DONE)).patch(monkeypatch)

    reply = await _provider().chat(HI, "m", TOOLS)

    assert [(c.name, c.arguments) for c in reply.tool_calls] == [
        ("read_file", '{"file_path": "a.py"}'), ("bash", '{"command": "ls"}'),
    ]
    assert len({c.id for c in reply.tool_calls}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config, url",
    [
        pytest.param({}, "http://localhost:11434/api/chat", id="omitted"),
        pytest.param({"base_url": "http://gpu.test:8080"}, "http://gpu.test:8080/api/chat",
                     id="port"),
        pytest.param({"base_url": "http://gpu.test"}, "http://gpu.test/api/chat", id="no-port"),
        pytest.param({"base_url": "http://gpu.test:8080/v1/"}, "http://gpu.test:8080/api/chat",
                     id="v1-suffix"),
        pytest.param({"base_url": "https://gpu.test/proxy/v1"}, "https://gpu.test/proxy/api/chat",
                     id="proxy-path"),
    ],
)
@pytest.mark.parametrize("key", [None, "secret"], ids=["no-key", "key"])
async def test_sdk_transport_settings(monkeypatch, config, url, key):
    """Preservation: host, headers, timeouts and redirects are the SDK client's."""
    monkeypatch.setenv("OLLAMA_HOST", "http://env.test:9999")
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    if key:
        monkeypatch.setenv("OLLAMA_API_KEY", key)
    moved = httpx.Response(307, headers={"location": f"{url}?moved=1"})
    server = OllamaServer(moved, OK).patch(monkeypatch)

    chunks = await _drain(_provider(**config))

    assert "".join(c.content for c in chunks) == "ok"
    first, second = [r for r in server.requests if r.url.path.endswith("/chat")]
    assert (str(first.url), str(second.url)) == (url, f"{url}?moved=1")
    assert (first.method, second.method, second.content) == ("POST", "POST", first.content)
    assert first.headers["accept"] == first.headers["content-type"] == "application/json"
    assert first.headers["user-agent"].startswith("ollama-python/")
    assert platform.python_version() in first.headers["user-agent"]
    assert first.headers.get("authorization") == (f"Bearer {key}" if key else None)
    assert first.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, error, status, retried",
    [
        pytest.param(lambda: refused(404, "model 'm' not found"), ollama.ResponseError, 404, False,
                     id="http-404"),
        pytest.param(lambda: refused(500, "server busy"), ollama.ResponseError, 500, True,
                     id="http-500"),
        pytest.param(lambda: stream({"error": "server busy"}), ollama.ResponseError, -1, True,
                     id="error-line"),
        pytest.param(lambda: httpx.ConnectError("refused"), httpx.ConnectError, None, True,
                     id="connect-error"),
    ],
)
async def test_transport_retry_parity(monkeypatch, failure, error, status, retried):
    """Preservation: each failure keeps its exception, its status and its retry decision."""
    OllamaServer(failure()).patch(monkeypatch)
    with pytest.raises(error) as bare:
        await _drain(_provider())
    assert type(bare.value) is error
    assert getattr(bare.value, "status_code", None) == status

    server = OllamaServer(failure(), OK).patch(monkeypatch)
    retry = RetryConfig(initial_delay_seconds=0.0, jitter=False, retry_on_names=("ResponseError",))
    wrapped = RetryingProvider(_provider(), retry, sleep=RecordingSleep())
    outcome = None
    try:
        outcome = "".join(c.content for c in await _drain(wrapped))
    except error as exc:
        outcome = exc

    assert len(server.chats) == (2 if retried else 1)
    assert outcome == "ok" if retried else type(outcome) is error


def _held() -> HeldBody:
    return HeldBody(ndjson(event("partial")), ndjson(DONE))


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["ollama", "xml"])
async def test_cancel_closes_response(monkeypatch, protocol):
    """Preservation: cancelling a turn while the next line is awaited closes the HTTP response
    and frees the request slot before the cancellation returns."""
    held, slots, seen = _held(), RequestSlots(1), []
    OllamaServer(httpx.Response(200, stream=held)).patch(monkeypatch)
    provider = RetryingProvider(_provider(chat_protocol=protocol), RetryConfig(), slots=slots)

    async def read():
        async for chunk in provider.stream_with_tools(HI, "m"):
            seen.append(chunk.content)

    turn = asyncio.create_task(read())
    entered = asyncio.create_task(held.entered.wait())
    await asyncio.wait({turn, entered}, return_when=asyncio.FIRST_COMPLETED)
    assert (seen, slots.in_use, held.closed) == (["partial"], 1, False)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn

    assert (held.closed, slots.in_use) == (True, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["ollama", "xml"])
async def test_leaving_the_stream_closes_response(monkeypatch, protocol):
    """Baseline regression: a consumer that stops reading leaves the response open until the
    garbage collector finds the driver's inner generators."""
    held = _held()
    OllamaServer(httpx.Response(200, stream=held)).patch(monkeypatch)

    chunks = _provider(chat_protocol=protocol).stream_with_tools(HI, "m")
    assert (await anext(chunks)).content == "partial"
    await chunks.aclose()

    assert held.closed

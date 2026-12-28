"""The shared runner behind ``test_driver_facts.py``: scripted servers and one reply collector.

A ``Reply`` is one provider reply as the server sends it, streamed and whole, with what the driver
must make of it. ``collect`` runs it through a driver the way the chat loop does and gathers the
result for the test to compare.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
import httpx2

from ayder_cli.context.facts import Usage
from ayder_cli.core.config import Config
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.providers.llm_http_fakes import RecordingSleep

MODEL = "m"
MODES = ("stream", "chat")
# The wrapper's settings a refusal has to survive: named as retryable itself, by each SDK's error
# class and by their common ancestor; and retry switched off.
RETRY_NAMES = (
    "ContextOverflow", "APIError", "BadRequestError", "ResponseError", "ClientError",
    "APIStatusError", "ZhipuAIError", "Exception",
)

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Dosyayı oku",
        "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}},
                       "required": ["file_path"]}}},
    {"type": "function", "function": {
        "name": "file_explorer", "description": "List a folder",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
]
MESSAGES = [
    {"role": "system", "content": "Kısa yanıt ver 🙂"},
    {"role": "user", "content": "a.py ne yapıyor?"},
    {"role": "assistant", "content": "Bakıyorum.", "reasoning_content": "düşünce " * 40,
     "tool_calls": [{"id": "call_1", "type": "function", "function": {
         "name": "read_file", "arguments": '{"file_path": "a.py"}'}}]},
    {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "print('ğ')"},
]


def length(part: Any) -> int:
    """Characters of one request part as JSON: Unicode, compact, nothing escaped to ASCII."""
    return len(json.dumps(part, ensure_ascii=False, separators=(",", ":")))


def chars(*parts: Any) -> int:
    return sum(length(part) for part in parts)


@dataclass(frozen=True)
class Reply:
    """One reply as the server sends it, and what the driver must report about it."""

    id: str
    # "recorded live: <where>" or "SDK-constructed". An envelope built around recorded figures is
    # constructed; the note after it names the figures' source.
    origin: str
    usage: Usage  # request_chars belongs to the request and is added by the check
    stream: Any = None  # None: the reply has no streamed form
    whole: Any = None  # None: the reply has no non-streamed form
    text: str = ""
    reasoning: str = ""
    calls: tuple[tuple[str, dict], ...] = ()
    old_stream: tuple[dict, ...] = ()  # today's mapping, event by event
    old_chat: dict | None = None

    @property
    def attempts(self) -> int:
        """How often the wrapper may ask: it takes a reply without text or calls for a failure."""
        return 3 if self.text or self.reasoning or self.calls else 1


@dataclass
class Outcome:
    text: str = ""
    reasoning: str = ""
    calls: list[tuple[str, dict]] = field(default_factory=list)
    ids: list[str] = field(default_factory=list)
    facts: list[Usage] = field(default_factory=list)
    old: list[dict] = field(default_factory=list)
    error: BaseException | None = None


def make_provider(driver: str, **config: Any) -> Any:
    """The built-in driver under its canonical name, built the way the app builds it."""
    settings = {"base_url": "https://llm.test/v1", "api_key": "k", "model": MODEL, **config}
    return ProviderOrchestrator().create(Config(provider="p", driver=driver, **settings))


def wrap(
    inner: Any, *, enabled: bool = True, attempts: int = 3, **settings: Any
) -> RetryingProvider:
    """``inner`` in the retry wrapper, with every error class it may see named as retryable.
    A reply without text or calls is asked for again, so such a case allows one attempt."""
    retry = RetryConfig(
        enabled=enabled, max_attempts=attempts, initial_delay_seconds=0.0, jitter=False,
        retry_on_names=RETRY_NAMES,
    )
    return RetryingProvider(inner, retry, sleep=RecordingSleep(), **settings)


def _call_key(call: Any, joined: dict) -> Any:
    """The driver's stream index, else its id; a fragment without either continues the last call."""
    index = getattr(call, "_stream_index", None)
    key = call.id if index is None else index
    return next(reversed(joined), key) if key == "" else key


async def collect(
    provider: Any, mode: str, messages: list | None = None, tools: list | None = TOOLS,
    options: dict | None = None, model: str = MODEL,
) -> Outcome:
    """Run one request and gather its reply, call fragments joined by the driver's index or id."""
    out, joined = Outcome(), {}
    messages = MESSAGES if messages is None else messages
    try:
        if mode == "chat":
            chunks = [await provider.chat(messages, model, tools, options)]
            _gather(out, joined, chunks[0])
        else:
            async for chunk in provider.stream_with_tools(messages, model, tools, options):
                _gather(out, joined, chunk)
    except Exception as exc:  # the caller asserts on its type
        out.error = exc
    for call in joined.values():
        out.calls.append((call["name"], json.loads(call["arguments"] or "{}")))
        out.ids.append(call["id"])
    return out


def _gather(out: Outcome, joined: dict, chunk: Any) -> None:
    out.text += chunk.content
    out.reasoning += chunk.reasoning
    if chunk.usage is not None:
        out.old.append(chunk.usage)
    if chunk.facts is not None:
        out.facts.append(chunk.facts)
    for call in chunk.tool_calls:
        entry = joined.setdefault(_call_key(call, joined), {"id": call.id, "name": "", "arguments": ""})
        entry["name"] = entry["name"] or call.name
        entry["arguments"] += call.arguments


class HeldBody(httpx.AsyncByteStream, httpx2.AsyncByteStream):
    """A streamed body that sends ``first``, reports it, and waits before it sends ``rest``."""

    def __init__(self, first: bytes, rest: bytes) -> None:
        self._first, self._rest = first, rest
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        yield self._first
        self.entered.set()
        await self.release.wait()
        yield self._rest

    async def aclose(self) -> None:
        self.closed = True



class HeldEntry:
    """Holds the first call of a blocking SDK entry in its worker thread, before the SDK runs."""

    def __init__(self, entry: Any) -> None:
        self._entry, self._loop, self._calls = entry, asyncio.get_running_loop(), 0
        self.entered, self.release = asyncio.Event(), threading.Event()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._calls += 1
        if self._calls == 1:
            self._loop.call_soon_threadsafe(self.entered.set)
            self.release.wait()
        return self._entry(*args, **kwargs)


async def run_between(
    first: Coroutine[Any, Any, Outcome], held: Any, second: Coroutine[Any, Any, Any]
) -> tuple[Outcome, Any]:
    """Run ``second`` whole while ``first`` waits at ``held``, then let ``first`` finish."""
    task = asyncio.create_task(first)
    entered = asyncio.create_task(held.entered.wait())
    # A first request that ends early never reaches the hold; its outcome says why.
    await asyncio.wait({task, entered}, return_when=asyncio.FIRST_COMPLETED)
    entered.cancel()
    other = await second
    held.release.set()
    return await task, other


class ChatServer:
    """One scripted server over an httpx-style library: chat replies in order, one model listing.

    A chat reply is a ``Response``, or a function of the request body that returns one. The last
    reply repeats. The listing is a ``Response`` or an async function that returns one. Chat and
    metadata requests are recorded apart.
    """

    def __init__(self, lib: Any, *replies: Any, listing: Any = None) -> None:
        self._lib, self._replies, self._listing = lib, replies, listing
        self.chats: list[dict] = []
        self.lookups: list[str] = []

    def __call__(self, request: Any) -> Any:
        if request.method == "GET":
            self.lookups.append(request.url.path)
            return self._listing() if callable(self._listing) else self._listing
        body = json.loads(request.content)
        self.chats.append(body)
        reply = self._replies[min(len(self.chats), len(self._replies)) - 1]
        return reply(body) if callable(reply) else reply

    def http_client(self) -> Any:
        return self._lib.AsyncClient(transport=self._lib.MockTransport(self))

    def blocking_client(self) -> Any:
        return self._lib.Client(transport=self._lib.MockTransport(self))

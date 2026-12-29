"""Retry wrapper for AIProvider — exponential backoff with jitter + mid-stream recovery."""
from __future__ import annotations

import asyncio
import copy
import enum
import math
import random
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import (
    Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, Dict, Iterable, List, Optional,
)

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits
from ayder_cli.log import get_logger
from ayder_cli.providers.base import (
    AIProvider,
    NormalizedStreamChunk,
    PreparedDriver,
    describe_llm_error,
    field_at,
    prepared_provider,
    provider_limits,
    provider_request_chars,
)
from ayder_cli.providers.request_slots import LimitFrom, RequestSlots

logger = get_logger("llm")


# Where a retry is announced: ChatLoop sets this to its system-message callback
# for the turn, so the notice reaches the chat (or the agent) that is waiting.
retry_notice: ContextVar[Optional[Callable[[str], None]]] = ContextVar(
    "ayder_retry_notice", default=None
)


async def nothing_to_recheck() -> None:
    pass


class RequestCheck:
    """Asked wherever a request may have lost whoever waits for it: before and after a retry is
    told and waited for, and with ``attempt`` right before a driver gets the request, once there
    is a slot for it. What ``ask`` raises ends the request here. ``ended`` tells it from an error
    of the provider, which another attempt might not have.

    ``recheck`` is awaited before each attempt, for what takes time to find out. ``ask`` comes
    after it, with True, and nothing comes between that and the driver.
    """

    def __init__(
        self,
        ask: Callable[[bool], None],
        recheck: Callable[[], Awaitable[None]] = nothing_to_recheck,
    ) -> None:
        self._ask = ask
        self._recheck = recheck
        self.ended = False

    def __call__(self) -> None:
        self.ended = True
        self._ask(False)
        self.ended = False

    async def attempt(self) -> None:
        self.ended = True
        await self._recheck()
        self._ask(True)
        self.ended = False


request_check: ContextVar[Optional[RequestCheck]] = ContextVar("ayder_request_check", default=None)


def _check() -> None:
    check = request_check.get()
    if check is not None:
        check()


class RetryVerdict(enum.Enum):
    RETRYABLE = "retryable"
    FATAL = "fatal"


class ProviderStallTimeout(TimeoutError):
    """The provider sent no chunk for request_timeout_seconds."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        super().__init__(
            f"the provider sent nothing for {seconds:g} s. Raise "
            "request_timeout_seconds in the [llm.<provider>] profile, or set it "
            "to 0 to remove the timeout."
        )


@dataclass(frozen=True)
class RetryConfig:
    """Config for RetryingProvider. Kept separate from the pydantic
    Config section so retry.py has zero dependencies on core.config."""

    enabled: bool = True
    max_attempts: int = 6
    initial_delay_seconds: float = 10.0
    max_delay_seconds: float = 30.0
    backoff_coefficient: float = 2.0
    jitter: bool = True
    retry_on_names: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.max_attempts <= 0:
            raise ValueError("max_attempts must be positive")
        if self.initial_delay_seconds < 0:
            raise ValueError("initial_delay_seconds must be >= 0")
        if self.max_delay_seconds < self.initial_delay_seconds:
            raise ValueError("max_delay_seconds must be >= initial_delay_seconds")
        if self.backoff_coefficient < 1.0:
            raise ValueError("backoff_coefficient must be >= 1.0")


_RETRYABLE_NAMES: frozenset[tuple[str, str]] = frozenset({
    # httpx — ollama's transport
    ("httpx", "ConnectError"),
    ("httpx", "ReadError"),
    ("httpx", "ReadTimeout"),
    ("httpx", "RemoteProtocolError"),
    ("httpx", "TransportError"),
    # httpx2 — openai 3.x, anthropic 2.x and google-genai transport; raw errors can
    # escape a stream
    ("httpx2", "ConnectError"),
    ("httpx2", "ReadError"),
    ("httpx2", "ReadTimeout"),
    ("httpx2", "RemoteProtocolError"),
    ("httpx2", "TransportError"),
    # aiohttp — google-genai's transport where it is installed. A refused or lost
    # connection, and one that drops while the reply is read.
    ("aiohttp", "ClientConnectionError"),
    ("aiohttp", "ClientPayloadError"),
    # openai
    ("openai", "APIConnectionError"),
    ("openai", "APITimeoutError"),
    ("openai", "RateLimitError"),
    ("openai", "InternalServerError"),
    # anthropic
    ("anthropic", "APIConnectionError"),
    ("anthropic", "APITimeoutError"),
    ("anthropic", "RateLimitError"),
    ("anthropic", "InternalServerError"),
    # google-genai — 5xx (503 "high demand"); a 429 ClientError is matched in
    # classify_error. The SDK itself does not retry (retry_options=None).
    ("google", "ServerError"),
    # ollama — covers bare "EOF (status code: -1)" mid-stream (transport
    # drop, server crash, OOM kill) and other transient server failures.
    # The committed=False gate above ensures we never retry after content
    # has been yielded to the chat loop.
    ("ollama", "ResponseError"),
})


# The types of Anthropic's 429, 500, 504 and 529, which are retried by their class above.
_ANTHROPIC_TRANSIENT_TYPES: frozenset[str] = frozenset({
    "rate_limit_error", "api_error", "timeout_error", "overloaded_error",
})


def _match_name(exc: BaseException, extra: Iterable[str]) -> bool:
    """Return True if exc's class (or any ancestor) matches a retryable entry."""
    extra_set = set(extra)
    for cls in type(exc).__mro__:
        mod = getattr(cls, "__module__", "") or ""
        name = getattr(cls, "__name__", "") or ""
        top = mod.split(".", 1)[0] if mod else ""
        if (top, name) in _RETRYABLE_NAMES:
            return True
        if name in extra_set:
            return True
        if f"{top}.{name}" in extra_set:
            return True
    return False


def classify_error(
    exc: BaseException,
    retry_on_names: Iterable[str] = (),
) -> RetryVerdict:
    """Return RETRYABLE if `exc` matches a known transient failure."""
    # A request refused for its length is refused again, whatever the settings name.
    if isinstance(exc, ContextOverflow):
        return RetryVerdict.FATAL
    # An absent Ollama model cannot recover by retrying, even by configured name.
    if getattr(exc, "status_code", None) == 404 and any(
        cls.__name__ == "ResponseError" and cls.__module__.split(".", 1)[0] == "ollama"
        for cls in type(exc).__mro__
    ):
        return RetryVerdict.FATAL
    if isinstance(exc, ProviderStallTimeout):
        return RetryVerdict.RETRYABLE
    if _match_name(exc, retry_on_names):
        return RetryVerdict.RETRYABLE
    # 408 and 409 have no error class of their own in openai and anthropic; the SDKs
    # retried them before their own retries were turned off, so ayder does.
    if (
        type(exc).__module__.split(".", 1)[0] in ("openai", "anthropic")
        and getattr(exc, "status_code", None) in (408, 409)
    ):
        return RetryVerdict.RETRYABLE
    # An error event in an open Anthropic stream has the stream's status, 200, and the SDK's
    # bare status class: only the type in its body tells what it is.
    if (
        type(exc).__module__.split(".", 1)[0] == "anthropic"
        and getattr(exc, "status_code", None) == 200
        and isinstance(kind := field_at(exc, "body", "error", "type"), str)
        and kind in _ANTHROPIC_TRANSIENT_TYPES
    ):
        return RetryVerdict.RETRYABLE
    # google-genai raises one ClientError class for every 4xx; only 429 is transient.
    # By name and module, so retry.py does not import google-genai.
    if (
        type(exc).__name__ == "ClientError"
        and type(exc).__module__.startswith("google.genai")
        and getattr(exc, "code", None) == 429
    ):
        return RetryVerdict.RETRYABLE
    return RetryVerdict.FATAL


def compute_delay(cfg: RetryConfig, attempt: int) -> float:
    """Exponential backoff with equal jitter.

    attempt 0 → base = initial_delay
    attempt 1 → base = initial_delay * coeff
    base is clamped to max_delay. With jitter, result ∈ [base/2, base].
    """
    base = cfg.initial_delay_seconds * (cfg.backoff_coefficient ** attempt)
    base = min(base, cfg.max_delay_seconds)
    if not cfg.jitter:
        return base
    return random.uniform(base / 2.0, base)


def retry_after_seconds(exc: BaseException) -> Optional[float]:
    """Seconds the server asked to wait, from the error response's Retry-After header.

    The header holds seconds or an HTTP-date. None when the error has no response,
    the header is absent, or its value cannot be read.
    """
    headers = getattr(getattr(exc, "response", None), "headers", None)
    value = headers.get("retry-after") if headers is not None else None
    if not isinstance(value, str):
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(seconds, 0.0)


def _is_meaningful(chunk: NormalizedStreamChunk) -> bool:
    """A chunk counts as meaningful (point-of-no-return for retries) if it
    carries content, reasoning, or tool-call deltas. Usage-only chunks are
    NOT meaningful — an empty-response stream consists entirely of them."""
    return bool(chunk.content) or bool(chunk.reasoning) or bool(chunk.tool_calls)


def _final_records(chunks: List[NormalizedStreamChunk]) -> List[NormalizedStreamChunk]:
    """What an empty reply still reports: the last chunk with the old mapping and the last
    with the facts, in stream order; the very last chunk when none has either."""
    usage = [c for c in chunks if c.usage is not None][-1:]
    # A plugin's own chunk type may be older than the facts.
    facts = [c for c in chunks if getattr(c, "facts", None) is not None][-1:]
    kept = usage + facts or chunks[-1:]
    return [c for c in chunks if any(c is k for k in kept)]


def _keep_until_ended(lookup: asyncio.Task[Limits], left: set[asyncio.Task[Limits]]) -> None:
    def ended(_: asyncio.Task[Limits]) -> None:
        left.discard(lookup)
        if not lookup.cancelled():
            # Taken, or asyncio reports an error that nobody waits for now. Bound first, as in
            # ChatLoop._reap_task: the logging gate cannot tell this from a logger's call.
            retrieve_outcome = lookup.exception
            retrieve_outcome()

    left.add(lookup)
    lookup.add_done_callback(ended)


async def limits_within(
    provider: Any, model: str, seconds: float, left: set[asyncio.Task[Limits]],
    entered: Callable[[], None] = lambda: None,
) -> Limits:
    """`provider`'s limits for `model`; unknown when the whole lookup takes longer than
    `seconds`. 0 = no limit. Only this timer's expiry is unknown: a TimeoutError the
    driver raised itself is not ours to relabel.

    The lookup is a task of its own, so one that ignores its cancellation holds nobody
    up: what it comes to goes nowhere, and `left` keeps it until it ends. That task calls
    `entered` as it goes into the driver."""

    async def ask() -> Limits:
        entered()
        return await provider_limits(provider, model)

    lookup = asyncio.create_task(ask())
    guard = asyncio.timeout(seconds if seconds > 0 else None)
    try:
        async with guard:
            return await asyncio.shield(lookup)
    except TimeoutError:
        if guard.expired():
            return UNKNOWN_LIMITS
        raise
    finally:
        if not lookup.done():
            lookup.cancel()
            _keep_until_ended(lookup, left)


async def _stall_guarded(
    stream: AsyncGenerator[NormalizedStreamChunk, None], seconds: float
) -> AsyncGenerator[NormalizedStreamChunk, None]:
    """Yield from `stream`; raise ProviderStallTimeout when no chunk arrives
    within `seconds` (time to the first chunk, then between chunks). 0 = off.
    Closes `stream` on every exit; a plugin's iterator may have nothing to close."""
    iterator = stream.__aiter__()
    try:
        while True:
            guard = asyncio.timeout(seconds if seconds > 0 else None)
            try:
                async with guard:
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            except TimeoutError:
                if guard.expired():
                    raise ProviderStallTimeout(seconds) from None
                raise  # the provider's own TimeoutError: not ours to relabel
            yield chunk
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()


def unwrapped(provider: Any) -> tuple[Any, float]:
    """The driver inside every retry wrapper around it, and the shortest of the wrappers'
    timeouts; 0 when none of them has one. A registered driver may bring its own wrapper."""
    timeouts = []
    while isinstance(provider, RetryingProvider):
        timeouts.append(provider._request_timeout)
        provider = provider._inner
    return provider, min((seconds for seconds in timeouts if seconds > 0), default=0.0)


class RetryingProvider(PreparedDriver, AIProvider):
    """Decorator that wraps an inner AIProvider with retry + empty-response
    recovery. Transparent w.r.t. chat / list_models / limits / request_chars.

    Retry invariant: we only retry while no meaningful chunk has been emitted
    to the outer consumer. Once a meaningful chunk passes through, the stream
    is committed and subsequent errors propagate unchanged.
    """

    def __init__(
        self,
        inner: AIProvider,
        retry_config: RetryConfig,
        *,
        sleep: Callable[[float], Any] = asyncio.sleep,
        request_timeout_seconds: float = 0.0,
        slots: Optional[RequestSlots] = None,
        limit_from: Optional[LimitFrom] = None,
    ) -> None:
        # Deliberately bypass AIProvider.__init__ — we delegate to `inner`.
        self._inner = inner
        self._slots = slots
        self._limit_from = limit_from
        self._request_timeout = request_timeout_seconds
        self._left_lookups: set[asyncio.Task[Limits]] = set()
        self._retry = retry_config
        self._sleep = sleep

    def _hold(self) -> AbstractAsyncContextManager[None]:
        """A slot from the profile's pool, or no wait when there is no pool."""
        if self._slots is None:
            return nullcontext()
        return self._slots.hold(self._limit_from)

    def _announce(
        self, reason: str, delay: float, attempt: int, error: Optional[BaseException]
    ) -> None:
        """Tell the waiting chat why the next attempt is delayed and for how long, on one line
        that ends with ``error``'s text, as the turn would show it if it failed now."""
        notice = retry_notice.get()
        if notice is None:
            return
        try:
            said = "" if error is None else describe_llm_error(error)
            notice(" ".join([
                f"{reason}: retrying in {round(delay, 1):g} s "
                f"(attempt {attempt + 2} of {self._retry.max_attempts}).",
                *said.split(),
            ]))
        except Exception:  # noqa: BLE001 - notice boundary: a chat that cannot show the notice must not abort the retry
            logger.opt(exception=True).warning("Retry notice callback raised")

    async def _back_off(
        self, reason: str, delay: float, attempt: int, error: Optional[BaseException] = None
    ) -> None:
        self._announce(reason, delay, attempt, error)
        _check()  # the notice may have ended the turn
        await self._sleep(delay)
        _check()

    def _busy(self, exc: BaseException) -> str:
        """``exc`` as the provider's limit on requests at a time, or "" for any other error."""
        limit = self._limit_from(exc) if self._limit_from is not None else None
        if not limit:
            return ""
        code = getattr(exc, "code", None)
        return f"Provider busy ({getattr(exc, 'status_code', '?')} {code}, limit {limit})"

    async def list_models(self) -> List[str]:
        return await self._inner.list_models()

    async def limits(self, model: str) -> Limits:
        """The driver's limits, once: no request slot and no retry, one timer for it all."""
        driver, seconds = unwrapped(self)
        return await limits_within(driver, model, seconds, self._left_lookups)

    def request_chars(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        return provider_request_chars(self._inner, model, messages, tools, options)

    async def prepare(
        self,
        model: str,
        lookup: Callable[[str], Awaitable[Limits]],
        options: Optional[Dict[str, Any]] = None,
    ) -> RetryingProvider:
        """This wrapper with its driver prepared, for a wrapper around it that is about to
        take a slot and start a timer of its own."""
        driver = await prepared_provider(self._inner, model, lookup, options)
        if driver is self._inner:
            return self
        ready = copy.copy(self)
        ready._inner = driver
        return ready

    async def _prepared(self, model: str, options: Optional[Dict[str, Any]]) -> Any:
        """The driver for one request and all its attempts. Outside the slot and the stall
        guard: the driver may have to wait for the model's limits."""
        return await prepared_provider(self._inner, model, self.limits, options)

    @asynccontextmanager
    async def _attempt(
        self,
        driver: Any,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]],
        options: Optional[Dict[str, Any]],
        verbose: bool,
    ) -> AsyncIterator[AsyncGenerator[NormalizedStreamChunk, None]]:
        """One request's guarded stream. Leaving the block closes it at once, the driver's
        own stream included, so a slot held around the block is free only after that."""
        if isinstance(driver, RetryingProvider):  # that one asks before each attempt of its own
            _check()
        elif check := request_check.get():
            await check.attempt()
        stream = _stall_guarded(
            driver.stream_with_tools(
                messages, model, tools=tools, options=options, verbose=verbose
            ),
            self._request_timeout,
        )
        async with aclosing(stream):
            yield stream

    async def chat(self, *args, **kwargs) -> NormalizedStreamChunk:
        # As the interface has them: messages, model, tools, options.
        driver = await self._prepared(
            args[1] if len(args) > 1 else kwargs["model"],
            args[3] if len(args) > 3 else kwargs.get("options"),
        )
        async with self._hold():
            return await driver.chat(*args, **kwargs)

    async def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        driver = await self._prepared(model, options)
        if not self._retry.enabled:
            async with (
                self._hold(),
                self._attempt(driver, messages, model, tools, options, verbose) as stream,
            ):
                async for chunk in stream:
                    yield chunk
            return

        last_error: Optional[BaseException] = None
        for attempt in range(self._retry.max_attempts):
            committed = False
            usage_only_this_attempt: List[NormalizedStreamChunk] = []
            try:
                # One slot per attempt, taken before the stall guard starts (waiting
                # for a slot is not a stall) and given back before any backoff sleep.
                async with (
                    self._hold(),
                    self._attempt(driver, messages, model, tools, options, verbose) as stream,
                ):
                    async for chunk in stream:
                        if _is_meaningful(chunk):
                            committed = True
                            # Flush any usage-only prelude from this attempt first,
                            # then yield the meaningful chunk.
                            for pending in usage_only_this_attempt:
                                yield pending
                            usage_only_this_attempt = []
                            yield chunk
                        else:
                            if committed:
                                yield chunk
                            else:
                                usage_only_this_attempt.append(chunk)

                if committed:
                    return  # stream committed and completed cleanly

                # Attempt produced no meaningful chunks — treat as empty response.
                remaining = self._retry.max_attempts - attempt - 1
                if remaining <= 0:
                    logger.warning(
                        "Provider returned empty response after "
                        "{} attempts; yielding final usage-only chunk",
                        attempt + 1,
                    )
                    # Yield the final usage-only chunks so token accounting survives.
                    for pending in _final_records(usage_only_this_attempt):
                        yield pending
                    return
                _check()
                delay = compute_delay(self._retry, attempt)
                logger.info(
                    "Empty response from provider; retrying in {:.2f}s "
                    "({} attempts left)",
                    delay, remaining,
                )
                await self._back_off("Empty response", delay, attempt)
                continue

            except ContextOverflow:
                raise  # an expected outcome: never sent again, and not logged here
            except Exception as exc:  # noqa: BLE001 — we re-classify below
                logger.opt(exception=True).debug("Provider stream raised; evaluating retry")
                check = request_check.get()
                if committed or (check is not None and check.ended):
                    raise
                verdict = classify_error(exc, self._retry.retry_on_names)
                if verdict is RetryVerdict.FATAL:
                    raise
                last_error = exc
                remaining = self._retry.max_attempts - attempt - 1
                if remaining <= 0:
                    logger.warning(
                        "Provider retry budget exhausted after {} "
                        "attempts; raising {}",
                        attempt + 1, type(exc).__name__,
                    )
                    raise
                _check()
                # The server's Retry-After wins over ayder's own backoff.
                server_delay = retry_after_seconds(exc)
                delay = (
                    server_delay if server_delay is not None
                    else compute_delay(self._retry, attempt)
                )
                logger.info(
                    "Provider stream failed ({}); "
                    "retrying in {:.2f}s ({} attempts left)",
                    type(exc).__name__, delay, remaining,
                )
                if busy := self._busy(exc):
                    await self._back_off(busy, delay, attempt)
                else:
                    await self._back_off(type(exc).__name__, delay, attempt, exc)
                continue

        if last_error is not None:
            raise last_error

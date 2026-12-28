"""
Base abstractions for the OCP-compliant Provider Architecture.

These interfaces are closed for modification. All new models must implement 
the AIProvider strategy to map their specific behaviors into the NormalizedStreamChunk.
"""

import inspect
import json
import re
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import List, Dict, Any, AsyncGenerator, Optional

from ayder_cli.context.facts import (
    UNKNOWN_LIMITS,
    ContextOverflow,
    Limits,
    Stop,
    Usage,
)

@dataclass
class _FunctionCall:
    name: str
    arguments: str


@dataclass
class _ToolCall:
    id: str
    function: _FunctionCall
    type: str = "function"


@dataclass
class ToolCallDef:
    """A strictly defined tool call extracted from the model's native format."""
    id: str
    name: str
    arguments: str  # Always a JSON string representing the arguments
    # Gemini attaches a thought_signature to the Part carrying a function call and
    # rejects replayed history without it. Base64 text, so history stays JSON
    # (session files, the size of a request). None for every other provider.
    thought_signature: Optional[str] = None


@dataclass
class NormalizedStreamChunk:
    """Normalized stream format for ALL providers.
    
    Providers must map their specific streaming chunk variants (e.g. content_block_delta,
    FunctionCall, reasoning_content, thought) into this standard structure.
    """
    content: str = ""
    reasoning: str = ""
    tool_calls: List[ToolCallDef] = field(default_factory=list)
    raw_chunk: Any = None  # Original raw chunk object for debugging/logging
    usage: Optional[Dict[str, int]] = None
    # What the server said about the whole request; one record per completed request,
    # beside the ``usage`` mapping, which keeps its own keys and values.
    facts: Optional[Usage] = None


def rendered_chars(
    messages: Iterable[Any], tools: Optional[Iterable[Any]] = None, system: Any = None
) -> int:
    """Characters of a rendered request: the JSON text of each message and each tool,
    and of the system text where the API takes it apart from the messages.

    Unicode characters, compact separators, no ASCII escapes. The model name, the
    sampling options and the HTTP framing are not counted.
    """
    parts = [*messages, *(tools or ())]
    if system:
        parts.append(system)
    return sum(
        len(json.dumps(part, ensure_ascii=False, separators=(",", ":"), default=str))
        for part in parts
    )


# The finish reasons of the chat completions API, which several drivers speak.
CHAT_COMPLETION_STOPS: Mapping[str, Stop] = {
    "stop": Stop.END,
    "tool_calls": Stop.TOOL_CALLS,
    "length": Stop.LENGTH,
}
_LENGTH_STOPS = (Stop.OUTPUT_CAP, Stop.WINDOW, Stop.LENGTH)


def reported_int(value: Any) -> Optional[int]:
    """``value`` where the server sent an integer, else None: "not reported" is never 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def reported_limit(value: Any) -> Optional[int]:
    """``value`` where it can be a limit, a reported 0 included, else None."""
    limit = reported_int(value)
    return limit if limit is not None and limit >= 0 else None


def served_limits(entry: Any, **fields: Sequence[str]) -> Limits:
    """The limits on ``entry``, a model's own record, object or mapping: for each figure of
    ``Limits``, the first of its ``fields`` that reports one, which is then named as its source."""
    figures: Dict[str, Optional[int]] = dict.fromkeys(("window", "max_input", "max_output"))
    source: Dict[str, str] = {}
    for figure, names in fields.items():
        for name in names:
            if (value := reported_limit(field_at(entry, name))) is not None:
                figures[figure], source[figure] = value, name
                break
    return Limits(**figures, source=source)


def field_at(source: Any, *path: str) -> Any:
    """The field at ``path`` of an SDK object or a plain mapping; None where a part is missing."""
    for name in path:
        source = source.get(name) if isinstance(source, Mapping) else getattr(source, name, None)
    return source


class RequestFacts:
    """Merges what the events of one request report into its one ``Usage``.

    A later figure replaces an earlier one and an absent one changes nothing. The stop is
    named at the end: the calls that decide it may come after the provider's reason.
    One instance belongs to one request; a driver never keeps it on itself.
    """

    def __init__(self, stops: Mapping[str, Stop], request_chars: int) -> None:
        self._stops = stops
        self._request_chars = request_chars
        self._counts: Dict[tuple[str, int], int] = {}
        self._reason: Optional[str] = None
        self._calls = False

    def add(
        self,
        *,
        prompt: Sequence[Any] = (),
        completion: Sequence[Any] = (),
        reasoning: Any = None,
        cached: Any = None,
        reason: Any = None,
        calls: Any = None,
    ) -> None:
        """Take in one event. ``prompt`` and ``completion`` hold the parts the API counts
        apart, always in the same order; their sum is the figure. Anything that is not an
        integer, or not a text for ``reason``, counts as not reported."""
        parts = {"prompt": prompt, "completion": completion,
                 "reasoning": (reasoning,), "cached": (cached,)}
        for name, values in parts.items():
            for index, value in enumerate(values):
                if (count := reported_int(value)) is not None:
                    self._counts[name, index] = count
        if isinstance(reason, str) and reason:
            self._reason = reason
        self._calls = self._calls or bool(calls)

    def _count(self, name: str) -> Optional[int]:
        reported = [value for (part, _), value in self._counts.items() if part == name]
        return sum(reported) if reported else None

    def _stop(self) -> Optional[Stop]:
        stop = None if self._reason is None else self._stops.get(self._reason, Stop.OTHER)
        return Stop.TOOL_CALLS if self._calls and stop not in _LENGTH_STOPS else stop

    def usage(self) -> Usage:
        return Usage(
            prompt_tokens=self._count("prompt"),
            completion_tokens=self._count("completion"),
            reasoning_tokens=self._count("reasoning"),
            cached_tokens=self._count("cached"),
            stop=self._stop(),
            request_chars=self._request_chars,
        )


def read_chat_completion(facts: RequestFacts, reply: Any, tool_calls: List[ToolCallDef]) -> None:
    """Take in one stream event or one whole response of the chat completions API."""
    usage = getattr(reply, "usage", None)
    choices = getattr(reply, "choices", None)
    facts.add(
        prompt=(field_at(usage, "prompt_tokens"),),
        completion=(field_at(usage, "completion_tokens"),),
        reasoning=field_at(usage, "completion_tokens_details", "reasoning_tokens"),
        # Part of prompt_tokens already.
        cached=field_at(usage, "prompt_tokens_details", "cached_tokens"),
        reason=getattr(choices[0], "finish_reason", None) if choices else None,
        calls=tool_calls,
    )


@contextmanager
def length_refusals(
    errors: type[Exception], read: Callable[[Any], Optional[ContextOverflow]]
) -> Iterator[None]:
    """Raise ContextOverflow in place of an SDK error that says the request is too long.
    ``read`` turns one of ``errors`` into the refusal, or into None for anything else."""
    try:
        yield
    except errors as exc:
        if refusal := read(exc):
            raise refusal from exc
        raise


_ERROR_BODY_CHARS = 2000


def describe_llm_error(exc: BaseException) -> str:
    """str(exc), plus the API error body when the SDK's message is only the status.

    openai 3.x builds "Error code: <status>" and appends only a body's
    error.message; a body of another shape (Gemini's OpenAI-compat endpoint
    sends a JSON list) is kept on exc.body and never shown.
    """
    text = str(exc)
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    if status is None or body is None or body == "" or text.strip() != f"Error code: {status}":
        return text
    detail = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    if len(detail) > _ERROR_BODY_CHARS:
        detail = f"{detail[:_ERROR_BODY_CHARS]}... ({len(detail) - _ERROR_BODY_CHARS} more chars)"
    return f"{text} - {detail}"


_AVAILABLE_SIZE = "exceeds the available context size"
_AVAILABLE_FIGURES = re.compile(
    rf"request \((\d+) tokens\) {_AVAILABLE_SIZE} \((\d+) tokens\)"
)


def available_size_refusal(message: str, request_chars: int) -> Optional[ContextOverflow]:
    """``message`` as a refusal in llama.cpp's wording, which Ollama passes on, or None.
    Its request figure is the prompt alone."""
    if _AVAILABLE_SIZE not in message:
        return None
    named = _AVAILABLE_FIGURES.search(message)
    return ContextOverflow(
        message,
        request=int(named[1]) if named else None,
        window=int(named[2]) if named else None,
        request_chars=request_chars,
    )


class AIProvider(ABC):
    """The base execution strategy for all LLM interactions."""

    def __init__(self, config: Any, interaction_sink: Any = None) -> None:
        """Initialize the provider with config and optional interaction sink."""
        pass

    async def list_models(self) -> List[str]:
        """
        List available models from the provider.
        
        Returns:
            List of model name strings. Empty list if the driver does not
            support listing; drivers may raise on server errors.
        """
        return []

    async def limits(self, model: str) -> Limits:
        """What the server says about ``model``'s limits; unknown by default."""
        return UNKNOWN_LIMITS

    def request_chars(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Characters of the request this driver would send. Sends and changes nothing."""
        return rendered_chars(messages, tools)

    @abstractmethod
    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        """Non-streaming completion call."""
        pass

    @abstractmethod
    def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        """
        Stream a chat completion, resolving model-specific native tool calls and reasoning.

        Args:
            messages: The standard OpenAI-like conversation history.
            model: The target model name.
            tools: Optional internal tool schemas. The provider translates these if necessary.
            options: This request's caps and stop sequences: ``max_context_tokens``,
                ``max_output_tokens``, ``stop_sequences``. One that is not set is not there.
            verbose: Whether to log low-level debugging info.

        Yields:
            NormalizedStreamChunk objects ready for direct consumption by the chat loop.
        """
        pass


def _own_method(provider: Any, name: str) -> Any:
    """``provider``'s method ``name``, or None when it has none of its own.

    A registered driver need not inherit from AIProvider, so its optional methods may
    be missing. The static lookup ignores attributes made up on access (a loose mock's).
    """
    if inspect.getattr_static(provider, name, None) is None:
        return None
    method = getattr(provider, name)
    return method if callable(method) else None


class PreparedDriver(ABC):
    """For a built-in driver that must know something before it can send a request, and for
    the retry wrapper, which may have such a driver inside.

    Inheriting from this is what asks for the step: a plugin's own ``prepare`` is no such thing.
    """

    @abstractmethod
    async def prepare(
        self,
        model: str,
        lookup: Callable[[str], Awaitable[Limits]],
        options: Optional[Dict[str, Any]] = None,
    ) -> AIProvider:
        """The driver to send one request for ``model`` through, with these ``options``.
        ``lookup`` asks for the model's limits."""


async def prepared_provider(
    provider: Any,
    model: str,
    lookup: Callable[[str], Awaitable[Limits]],
    options: Optional[Dict[str, Any]] = None,
) -> Any:
    """``provider``, ready for one request for ``model``. This may wait, so a caller does it
    before the request takes a slot or starts a timer."""
    if isinstance(provider, PreparedDriver):
        return await provider.prepare(model, lookup, options)
    return provider


async def provider_limits(provider: Any, model: str) -> Limits:
    """``provider``'s limits for ``model``, or unknown when the driver has no such method."""
    method = _own_method(provider, "limits")
    return UNKNOWN_LIMITS if method is None else await method(model)


def provider_request_chars(
    provider: Any,
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    options: Optional[Dict[str, Any]] = None,
) -> int:
    """``provider``'s count for this request. The plain JSON count without the method, or where a
    plugin's says something else than a length."""
    method = _own_method(provider, "request_chars")
    said = method(model, messages, tools, options) if method else None
    return said if type(said) is int and said >= 0 else rendered_chars(messages, tools)


@asynccontextmanager
async def closing(stream: Any) -> AsyncIterator[None]:
    """Close a provider's stream on every exit; a plugin's iterator may have nothing to close."""
    try:
        yield
    finally:
        if (aclose := getattr(stream, "aclose", None)) is not None:
            await aclose()


class ProviderUnavailableError(RuntimeError):
    """Raised when a driver's optional dependency is not installed.

    The string form is a complete, ASCII, user-facing message (already
    prefixed with 'Error:') so entry points can print str(e) verbatim.
    """

    def __init__(self, driver: str, extra: str, available: dict[str, bool]) -> None:
        self.driver = driver
        self.extra = extra
        self.available = available
        super().__init__(self._format())

    def _format(self) -> str:
        installed = [name for name, ok in self.available.items() if ok]
        missing = [name for name, ok in self.available.items() if not ok]
        return (
            f"Error: the '{self.driver}' driver is not installed.\n"
            f"  Install it with:  pip install ayder-cli[{self.extra}]\n"
            f"\n"
            f"Drivers in this install:\n"
            f"  available:      {', '.join(installed)}\n"
            f"  not installed:  {', '.join(missing)}"
        )


class DriverRemovedError(ProviderUnavailableError):
    """Raised for a profile whose driver ayder no longer has. ``instead`` says what to do."""

    def __init__(self, driver: str, instead: str) -> None:
        self.driver = driver
        RuntimeError.__init__(self, f"Error: the '{driver}' driver was removed in {instead}")

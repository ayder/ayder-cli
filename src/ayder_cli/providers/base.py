"""
Base abstractions for the OCP-compliant Provider Architecture.

These interfaces are closed for modification. All new models must implement 
the AIProvider strategy to map their specific behaviors into the NormalizedStreamChunk.
"""

import inspect
import json
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import List, Dict, Any, AsyncGenerator, Optional

from ayder_cli.context.facts import UNKNOWN_LIMITS, Limits, Usage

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
    # (session files, token estimates). None for every other provider.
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
            options: Execution options (num_ctx, max_output_tokens, etc).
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
    """``provider``'s count for this request, or the plain JSON count without the method."""
    method = _own_method(provider, "request_chars")
    if method is None:
        return rendered_chars(messages, tools)
    return method(model, messages, tools, options)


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

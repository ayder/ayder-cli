"""
OpenAI Provider implementation.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, AsyncGenerator, Dict, List, Optional
from openai import APIError, APIStatusError, AsyncOpenAI, BadRequestError

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits
from ayder_cli.core.config import Config
from ayder_cli.core.reasoning import OPENAI_EFFORTS
from ayder_cli.log import get_logger
from ayder_cli.providers.base import (
    CHAT_COMPLETION_STOPS,
    AIProvider,
    NormalizedStreamChunk,
    RequestFacts,
    ToolCallDef,
    available_size_refusal,
    reported_int,
)

logger = get_logger("llm")

# Each server spells the window its own way on the model's list entry:
# oMLX and vLLM, DeepSeek, evren.
_WINDOW_FIELDS = ("max_model_len", "context_window", "context_length")
_OUTPUT_FIELDS = ("max_output_tokens",)

_OVERFLOW_CODE = "context_length_exceeded"
_MAXIMUM = "maximum context length"
_MAXIMUM_FIGURE = re.compile(rf"{_MAXIMUM} is (\d+) tokens")
_REQUESTED = re.compile(r"you requested (\d+) tokens")  # the requested reply included
_PROMPT = re.compile(r"your (?:messages resulted in|request has) (\d+) (?:input )?tokens")


def _figure(pattern: re.Pattern[str], message: str) -> int | None:
    named = pattern.search(message)
    return int(named[1]) if named else None


def _length_refusal(exc: APIError, request_chars: int) -> ContextOverflow | None:
    """``exc`` as a refusal for length, or None when it is any other error.

    An HTTP 400 says so by its code or its wording, an error event in an opened
    stream (an APIError without a status) by its code.
    """
    opened = not isinstance(exc, APIStatusError)
    if not (opened or isinstance(exc, BadRequestError)):
        return None
    # The SDK hands over the body's ``error`` object, or the whole body without one.
    body: Any = exc.body if isinstance(exc.body, dict) else {}
    if isinstance(body.get("error"), dict):
        body = body["error"]
    said = body.get("message")
    message = said if isinstance(said, str) else exc.message
    if not opened and (refusal := available_size_refusal(message, request_chars)):
        return refusal
    if body.get("code") != _OVERFLOW_CODE and (opened or _MAXIMUM not in message):
        return None
    requested = _figure(_REQUESTED, message)
    return ContextOverflow(
        message,
        window=_figure(_MAXIMUM_FIGURE, message),
        request=_figure(_PROMPT, message) if requested is None else requested,
        request_chars=request_chars,
        request_is_prompt_only=requested is None,
    )


@contextmanager
def _length_refusals(request_chars: int) -> Iterator[None]:
    """Raise ContextOverflow in place of an SDK error that says the request is too long."""
    try:
        yield
    except APIError as exc:
        if refusal := _length_refusal(exc, request_chars):
            raise refusal from exc
        raise


def _read_facts(facts: RequestFacts, reply: Any, tool_calls: List[ToolCallDef]) -> None:
    """Take in one stream event or one whole response."""
    usage = getattr(reply, "usage", None)
    choices = getattr(reply, "choices", None)
    facts.add(
        prompt=(getattr(usage, "prompt_tokens", None),),
        completion=(getattr(usage, "completion_tokens", None),),
        reasoning=getattr(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None
        ),
        # Part of prompt_tokens already.
        cached=getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None),
        reason=getattr(choices[0], "finish_reason", None) if choices else None,
        calls=tool_calls,
    )


class OpenAIProvider(AIProvider):
    """Provider for OpenAI-compatible APIs."""

    # OpenAI API uses max_completion_tokens for all current models.
    # Subclasses for OpenAI-compatible APIs (Ollama, DeepSeek, …) that
    # still expect the legacy name can override this to "max_tokens".
    MAX_TOKENS_PARAM = "max_completion_tokens"

    def __init__(self, config: Config, interaction_sink=None):
        self.config = config
        self.interaction_sink = interaction_sink
        # RetryingProvider is the only retry layer: the SDK's own retries would
        # repeat every failed request under each of its attempts.
        self.client = AsyncOpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            max_retries=0,
        )

    async def list_models(self) -> List[str]:
        """
        List available models from the OpenAI-compatible API.

        Server and transport errors propagate so the caller can report them.
        """
        response = await self.client.models.list()
        return [model.id for model in response.data if hasattr(model, "id")]

    async def limits(self, model: str) -> Limits:
        """The figures on ``model``'s entry in the server's model list; unknown without them.

        The list is what every measured server answers; the single-model lookup is not.
        """
        try:
            listed = (await self.client.models.list()).data
        except APIError:
            return UNKNOWN_LIMITS
        entry = next((m for m in listed or () if getattr(m, "id", None) == model), None)
        source: Dict[str, str] = {}

        def known(figure: str, fields: tuple[str, ...]) -> int | None:
            for name in fields:
                if value := reported_int(getattr(entry, name, None)):
                    source[figure] = name
                    return value
            return None

        return Limits(
            window=known("window", _WINDOW_FIELDS),
            max_input=None,
            max_output=known("max_output", _OUTPUT_FIELDS),
            source=source,
        )

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        effort = getattr(self.config, "reasoning_effort", None)
        if isinstance(effort, str) and effort in OPENAI_EFFORTS:
            kwargs["reasoning_effort"] = effort
        if tools:
            kwargs["tools"] = tools
        if options:
            if stop := options.get("stop_sequences"):
                kwargs["stop"] = stop
            if max_tokens := options.get("max_output_tokens"):
                kwargs[self.MAX_TOKENS_PARAM] = max_tokens
            extra = self._build_extra_body(options)
            if extra:
                kwargs["extra_body"] = extra

        if verbose:
            logger.debug("OpenAI Chat Request: model={}, tools={}", model, len(tools) if tools else 0)
            if self.interaction_sink:
                self.interaction_sink.on_llm_request_debug(messages, model, tools, options)

        request_chars = self.request_chars(model, messages, tools, options)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        try:
            with _length_refusals(request_chars):
                response = await self.client.chat.completions.create(**kwargs)
            reply = self._normalize_response(response)
            _read_facts(facts, response, reply.tool_calls)
            reply.facts = facts.usage()
            return reply
        except ContextOverflow:
            raise
        except Exception:
            logger.exception("OpenAI chat failed")
            raise

    def _normalize_response(self, response: Any) -> NormalizedStreamChunk:
        """Map full OpenAI response object to normalized format."""
        msg = response.choices[0].message
        content = msg.content or ""
        # OpenAI uses "reasoning_content", Ollama uses "reasoning"
        reasoning = getattr(msg, "reasoning_content", "") or getattr(msg, "reasoning", "") or ""
        tool_calls = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                tool_calls.append(
                    ToolCallDef(
                        id=tc.id,
                        name=tc.function.name,
                        arguments=tc.function.arguments
                    )
                )
        usage = {"total_tokens": response.usage.total_tokens} if response.usage else None
        return NormalizedStreamChunk(
            content=content,
            reasoning=reasoning,
            tool_calls=tool_calls,
            raw_chunk=response,
            usage=usage
        )

    async def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages, # OpenAI handles the standard format natively
            "stream": True,
        }

        # stream_options is OpenAI-specific; subclasses can disable via class attr
        if getattr(self, "_STREAM_OPTIONS", True):
            kwargs["stream_options"] = {"include_usage": True}

        effort = getattr(self.config, "reasoning_effort", None)
        if isinstance(effort, str) and effort in OPENAI_EFFORTS:
            kwargs["reasoning_effort"] = effort
        if tools:
            kwargs["tools"] = tools

        if options:
            if stop := options.get("stop_sequences"):
                kwargs["stop"] = stop
            if max_tokens := options.get("max_output_tokens"):
                kwargs[self.MAX_TOKENS_PARAM] = max_tokens
            extra = self._build_extra_body(options)
            if extra:
                kwargs["extra_body"] = extra

        if verbose:
            logger.debug("OpenAI Stream Request: model={}, tools={}", model, len(tools) if tools else 0)
            if self.interaction_sink:
                self.interaction_sink.on_llm_request_debug(messages, model, tools, options)

        request_chars = self.request_chars(model, messages, tools, options)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        try:
            logger.trace(
                "Stream kwargs keys: {}",
                ', '.join(sorted(k for k in kwargs if k != 'messages')),
            )
            chunk_count = 0
            with _length_refusals(request_chars):
                async_stream = await self.client.chat.completions.create(**kwargs)
                async for chunk in async_stream:
                    chunk_count += 1

                    normalized = self._normalize_chunk(chunk)
                    _read_facts(facts, chunk, normalized.tool_calls)
                    yield normalized

            if chunk_count == 0:
                logger.warning("Stream yielded zero chunks")
            else:
                logger.debug("Stream completed: {} chunks total", chunk_count)
            # The stop and the usage come on different events, so the record goes last.
            yield NormalizedStreamChunk(facts=facts.usage())

        except ContextOverflow:
            raise
        except Exception:
            logger.exception("OpenAI streaming failed")
            raise

    def _build_extra_body(self, options: Dict[str, Any]) -> Dict[str, Any] | None:
        """Build extra_body dict for provider-specific options. Override in subclasses."""
        return None

    def _normalize_chunk(self, chunk: Any) -> NormalizedStreamChunk:
        """Map the OpenAI chunk object directly to our normalized format.
        
        Handles both complete tool calls (non-streaming) and partial tool call deltas (streaming).
        """
        content = ""
        reasoning = ""
        tool_calls = []
        usage = None

        if hasattr(chunk, "usage") and chunk.usage:
            # Map usage dict safely
            usage = {
                "total_tokens": getattr(chunk.usage, "total_tokens", 0) or 0
            }

        if not chunk.choices:
            return NormalizedStreamChunk(raw_chunk=chunk, usage=usage)

        delta = chunk.choices[0].delta
        if not delta:
            return NormalizedStreamChunk(raw_chunk=chunk, usage=usage)

        content = getattr(delta, "content", "") or ""
        # OpenAI uses "reasoning_content", Ollama uses "reasoning"
        reasoning = getattr(delta, "reasoning_content", "") or getattr(delta, "reasoning", "") or ""

        if delta.tool_calls:
            for tc in delta.tool_calls:
                # Streaming deltas include 'index' to identify which tool call is being built
                call_index = getattr(tc, "index", 0)
                call_id = getattr(tc, "id", "") or ""
                
                func = getattr(tc, "function", None)
                if func:
                    name = getattr(func, "name", "") or ""
                    args = getattr(func, "arguments", "") or ""
                    
                    # We pass the index back as an ID if none is provided yet,
                    # so the ChatLoop buffer can stitch streaming arguments together
                    tool_calls.append(
                        ToolCallDef(
                            id=call_id or f"idx_{call_index}", 
                            name=name, 
                            arguments=args,
                        )
                    )
                    # We dynamically patch the index onto the definition object for the accumulator
                    setattr(tool_calls[-1], "_stream_index", call_index)

        return NormalizedStreamChunk(
            content=content,
            reasoning=reasoning,
            tool_calls=tool_calls,
            raw_chunk=chunk,
            usage=usage
        )

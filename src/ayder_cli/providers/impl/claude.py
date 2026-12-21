"""
Claude Provider implementation using AsyncAnthropic.
"""

import copy
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from functools import partial
from typing import Any, AsyncGenerator, Dict, List, Optional

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits, Stop
from ayder_cli.core.config import Config
from ayder_cli.log import get_logger
from ayder_cli.providers.base import (
    AIProvider,
    NormalizedStreamChunk,
    PreparedDriver,
    RequestFacts,
    ToolCallDef,
    field_at,
    length_refusals,
    rendered_chars,
    reported_int,
)
from ayder_cli.providers.facts_session import request_limits

logger = get_logger("llm")

_STOPS = {
    "end_turn": Stop.END,
    "stop_sequence": Stop.END,
    "tool_use": Stop.TOOL_CALLS,
    "max_tokens": Stop.OUTPUT_CAP,
    "model_context_window_exceeded": Stop.WINDOW,
}
_TOO_LONG = re.compile(r"prompt is too long(?:: (\d+) tokens > (\d+) maximum)?")


def _length_refusal(exc: Any, request_chars: int) -> Optional[ContextOverflow]:
    """An SDK error as a refusal for length, or None when it is any other error."""
    message = field_at(exc.body, "error", "message")
    named = _TOO_LONG.search(message) if isinstance(message, str) else None
    # An error event in an open stream has the status of the response it came in.
    if named is None or exc.status_code not in (400, 200):
        return None
    request, window = (int(figure) if figure else None for figure in named.groups())
    return ContextOverflow(message, window=window, request=request, request_chars=request_chars)


def _event_usage(event: Any) -> Any:
    """The counts on a stream event: the first event has them on its message."""
    return field_at(event, "message", "usage") or field_at(event, "usage")


def _read_facts(facts: RequestFacts, event: Any, tool_calls: List[ToolCallDef]) -> None:
    """Take in one stream event. Its counts are totals so far, not additions."""
    usage = _event_usage(event)
    cached = field_at(usage, "cache_read_input_tokens")
    facts.add(
        # The API counts the prompt in three parts that do not overlap.
        prompt=(
            field_at(usage, "input_tokens"),
            field_at(usage, "cache_creation_input_tokens"),
            cached,
        ),
        completion=(field_at(usage, "output_tokens"),),
        reasoning=field_at(usage, "output_tokens_details", "thinking_tokens"),
        cached=cached,
        reason=field_at(event, "delta", "stop_reason"),
        calls=tool_calls,
    )


class ClaudeProvider(PreparedDriver, AIProvider):
    """Provider for Anthropic Claude models."""

    # The reply cap of the one request a copy of the driver was prepared for.
    _reply_cap: Optional[int] = None

    def __init__(self, config: Config, interaction_sink=None):
        self.config = config
        self.interaction_sink = interaction_sink
        # Lazy import
        from anthropic import AsyncAnthropic
        # RetryingProvider is the only retry layer (see the openai driver).
        self.client = AsyncAnthropic(api_key=config.api_key, max_retries=0)

    async def limits(self, model: str) -> Limits:
        """The figures on ``model``'s own entry. The window holds the prompt and the reply."""
        from anthropic import AnthropicError

        try:
            entry = await self.client.models.retrieve(model)
        except AnthropicError:
            return UNKNOWN_LIMITS
        fields = {"window": "max_input_tokens", "max_output": "max_tokens"}
        known = {
            figure: value
            for figure, name in fields.items()
            if (value := reported_int(getattr(entry, name, None)))
        }
        return Limits(
            window=known.get("window"),
            max_input=None,
            max_output=known.get("max_output"),
            source={figure: fields[figure] for figure in known},
        )

    def request_chars(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        system_prompt, anthropic_messages = self._convert_messages(messages)
        return rendered_chars(
            anthropic_messages, self._convert_tools(tools or []), system_prompt
        )

    def _configured_cap(self) -> Optional[int]:
        """The reply cap the user set. The default that Config fills in is not one."""
        name = "max_output_tokens"
        if isinstance(self.config, Config) and name not in self.config.model_fields_set:
            return None
        return reported_int(getattr(self.config, name, None)) or None

    async def prepare(
        self, model: str, lookup: Callable[[str], Awaitable[Limits]]
    ) -> "ClaudeProvider":
        """This driver with the reply cap of one request, which the API requires: the configured
        one, or else the model's maximum, which may still be on its way."""
        if self._reply_cap is not None:
            return self
        cap = self._configured_cap()
        if cap is None:
            cap = (await request_limits(self, model, lookup)).max_output
        if cap is None:
            raise RuntimeError(
                f"The longest reply of {model} is unknown: the server did not say, or could not "
                "be asked. Set max_output_tokens in the [llm.<provider>] profile, or check its "
                "API key and model."
            )
        ready = copy.copy(self)
        ready._reply_cap = cap
        return ready

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        """The stream, collected: the SDK does not send a request for a whole long reply."""
        reply = NormalizedStreamChunk()
        calls: Dict[str, ToolCallDef] = {}
        counted: Dict[str, int] = {}
        stream = self.stream_with_tools(messages, model, tools, options, verbose)
        async with aclosing(stream):
            async for chunk in stream:
                reply.content += chunk.content
                for part in chunk.tool_calls:
                    call = calls.setdefault(part.id, ToolCallDef(part.id, part.name, ""))
                    call.arguments += part.arguments
                # Today's total leaves the cached parts out.
                for name in ("input_tokens", "output_tokens"):
                    count = reported_int(field_at(_event_usage(chunk.raw_chunk), name))
                    if count is not None:
                        counted[name] = count
                reply.raw_chunk = field_at(chunk.raw_chunk, "message") or reply.raw_chunk
                reply.facts = chunk.facts or reply.facts
        for call in calls.values():
            call.arguments = call.arguments or "{}"  # a call without input sends no fragment
        reply.tool_calls = list(calls.values())
        reply.usage = {"total_tokens": sum(counted.values())} if counted else None
        return reply

    async def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        from anthropic import APIStatusError

        # The retry wrapper has done this already, outside its slot and timer.
        ready = await self.prepare(model, self.limits)
        system_prompt, anthropic_messages = self._convert_messages(messages)
        
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": ready._reply_cap,
        }
        if system_prompt:
            kwargs["system"] = system_prompt
            
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
            
        if options and (stop := options.get("stop_sequences")):
            kwargs["stop_sequences"] = stop

        if verbose:
            logger.debug("Claude Stream Request: model={}, tools={}", model, len(tools) if tools else 0)
            if self.interaction_sink:
                self.interaction_sink.on_llm_request_debug(messages, model, tools, options)

        # Anthropic identifies an argument delta only by its content-block index;
        # map each tool_use block's index to its id so every delta carries it.
        block_ids: Dict[int, str] = {}
        request_chars = rendered_chars(anthropic_messages, kwargs.get("tools"), system_prompt)
        facts = RequestFacts(_STOPS, request_chars)
        try:
            with length_refusals(
                APIStatusError, partial(_length_refusal, request_chars=request_chars)
            ):
                async with self.client.messages.stream(**kwargs) as stream:
                    async for chunk in stream:
                        if verbose:
                            logger.trace("Claude Chunk: type={}", chunk.type)
                        normalized = self._normalize_chunk(chunk, block_ids)
                        _read_facts(facts, chunk, normalized.tool_calls)
                        yield normalized
            yield NormalizedStreamChunk(facts=facts.usage())
        except ContextOverflow:
            raise  # an expected outcome, reported once by whoever ends the turn
        except Exception:
            logger.exception("Claude streaming failed")
            raise

    def _normalize_chunk(
        self, chunk: Any, block_ids: Optional[Dict[int, str]] = None
    ) -> NormalizedStreamChunk:
        """Map Anthropic stream events to our normalized format.

        ``block_ids`` maps a content-block index to its tool_use id. It is owned
        by one stream: filled on ``content_block_start`` and read on every
        ``input_json_delta``, so the chat loop's id match appends each delta to
        its own call. Block indices also count text blocks, so they are not
        usable as the loop's ``_stream_index``.
        """
        content = ""
        tool_calls = []
        usage = None
        if block_ids is None:
            block_ids = {}

        if chunk.type == "content_block_delta":
            if chunk.delta.type == "text_delta":
                content = chunk.delta.text
            elif chunk.delta.type == "input_json_delta":
                # Anthropic sends tool arguments as a continuous JSON string delta
                tool_calls.append(
                    ToolCallDef(
                        id=block_ids.get(chunk.index, ""),
                        name="",
                        arguments=chunk.delta.partial_json,
                    )
                )

        elif chunk.type == "content_block_start":
            if chunk.content_block.type == "tool_use":
                # Start of a new tool call. We grab the ID and Name here.
                block_ids[chunk.index] = chunk.content_block.id
                tool_calls.append(
                    ToolCallDef(
                        id=chunk.content_block.id,
                        name=chunk.content_block.name,
                        arguments=""
                    )
                )
                
        elif chunk.type == "message_delta":
            if hasattr(chunk, "usage") and chunk.usage:
                usage = {
                    "total_tokens": getattr(chunk.usage, "output_tokens", 0)
                }

        return NormalizedStreamChunk(
            content=content,
            tool_calls=tool_calls,
            raw_chunk=chunk,
            usage=usage
        )

    @staticmethod
    def _convert_messages(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
        """Extract system prompt and format messages for Anthropic."""
        system_prompt = ""
        anthropic_messages = []
        
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "") or ""
            tool_calls_raw = msg.get("tool_calls")
            
            if role == "system":
                system_prompt += content + "\n"
                continue
                
            # Handle tool calls (Anthropic expects them in the content array)
            if tool_calls_raw:
                content_blocks = []
                if content:
                    content_blocks.append({"type": "text", "text": content})
                for tc in tool_calls_raw:
                    args = tc["function"]["arguments"]
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    content_blocks.append({
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["function"]["name"],
                        "input": args,
                    })
                anthropic_messages.append({"role": "assistant", "content": content_blocks})
            elif role == "tool":
                # Anthropic expects tool results wrapped in a 'user' message
                tool_id = msg.get("tool_call_id", "")
                anthropic_messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": content,
                    }]
                })
            else:
                anthropic_messages.append({"role": role, "content": content})
                
        return system_prompt.strip(), anthropic_messages

    @staticmethod
    def _convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Convert OpenAI tool schema to Anthropic tool schema."""
        anthropic_tools = []
        for tool in tools:
            func = tool.get("function", {})
            anthropic_tools.append({
                "name": func.get("name"),
                "description": func.get("description", ""),
                "input_schema": func.get("parameters", {"type": "object", "properties": {}}),
            })
        return anthropic_tools

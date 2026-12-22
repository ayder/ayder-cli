"""
GLM Native Provider implementation using ZhipuAI SDK.
"""

import asyncio
import copy
from functools import partial
from typing import Any, AsyncGenerator, Dict, List, Optional

from ayder_cli.context.facts import ContextOverflow
from ayder_cli.core.config import Config
from ayder_cli.providers.base import (
    CHAT_COMPLETION_STOPS,
    AIProvider,
    NormalizedStreamChunk,
    RequestFacts,
    ToolCallDef,
    field_at,
    length_refusals,
    read_chat_completion,
)

_PROMPT_TOO_LONG = "1261"


def _length_refusal(exc: Any, request_chars: int) -> Optional[ContextOverflow]:
    """An SDK error as a refusal for length, or None when it is any other error."""
    # An error event carries its body; an HTTP error carries the response it came in.
    body = getattr(exc, "json_data", None)
    if response := getattr(exc, "response", None):
        try:
            body = response.json()
        except ValueError:
            return None
    error = field_at(body, "error") or body
    if str(field_at(error, "code")) != _PROMPT_TOO_LONG:
        return None
    return ContextOverflow(
        str(field_at(error, "message") or exc), request_chars=request_chars
    )


class GLMNativeProvider(AIProvider):
    """
    Provider for ZhipuAI GLM models using the official SDK.
    Natively supports GLM's unique tool schemas and reasoning tokens.
    """

    def __init__(self, config: Config, interaction_sink=None):
        self.config = config
        self.interaction_sink = interaction_sink
        # Lazy import ZhipuAI
        from zhipuai import ZhipuAI
        self.client = ZhipuAI(api_key=config.api_key)

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        
        from zhipuai import ZhipuAIError

        # The SDK reads its arguments in a worker thread: it gets a copy of its own.
        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        request_chars = self.request_chars(model, messages, tools, options)
        with length_refusals(ZhipuAIError, partial(_length_refusal, request_chars=request_chars)):
            # GLM-5/4 support OpenAI-like tools parameter
            response = await asyncio.to_thread(
                self.client.chat.completions.create,
                model=model,
                messages=messages,
                tools=tools,
                stream=False,
            )
        reply = self._normalize_response(response)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        read_chat_completion(facts, response, reply.tool_calls)
        reply.facts = facts.usage()
        return reply

    async def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        
        from zhipuai import ZhipuAIError

        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        request_chars = self.request_chars(model, messages, tools, options)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        with length_refusals(ZhipuAIError, partial(_length_refusal, request_chars=request_chars)):
            response_stream = await asyncio.to_thread(
                self.client.chat.completions.create,
                model=model,
                messages=messages,
                tools=tools,
                stream=True,
            )

            for chunk in response_stream:
                normalized = self._normalize_chunk(chunk)
                read_chat_completion(facts, chunk, normalized.tool_calls)
                yield normalized
        # The usage comes after the stop, on an event without choices.
        yield NormalizedStreamChunk(facts=facts.usage())

    def _normalize_response(self, response: Any) -> NormalizedStreamChunk:
        msg = response.choices[0].message
        content = msg.content or ""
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
            tool_calls=tool_calls,
            raw_chunk=response,
            usage=usage
        )

    def _normalize_chunk(self, chunk: Any) -> NormalizedStreamChunk:
        content = ""
        tool_calls = []
        
        if not chunk.choices:
            return NormalizedStreamChunk(raw_chunk=chunk)
            
        delta = chunk.choices[0].delta
        if delta.content:
            content = delta.content
            
        if delta.tool_calls:
            for tc in delta.tool_calls:
                tool_calls.append(
                    ToolCallDef(
                        id=tc.id or "",
                        name=tc.function.name or "",
                        arguments=tc.function.arguments or ""
                    )
                )
                
        return NormalizedStreamChunk(
            content=content,
            tool_calls=tool_calls,
            raw_chunk=chunk
        )

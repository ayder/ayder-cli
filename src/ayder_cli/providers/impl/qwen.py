"""
Qwen Native Provider implementation using DashScope SDK.
"""

import asyncio
import copy
import os
import re
import threading
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Optional, cast

from ayder_cli.context.facts import ContextOverflow
from ayder_cli.core.config import Config
from ayder_cli.log import get_logger
from ayder_cli.providers.base import (
    CHAT_COMPLETION_STOPS,
    AIProvider,
    NormalizedStreamChunk,
    RequestFacts,
    ToolCallDef,
    field_at,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from dashscope import GenerationResponse, Message

logger = get_logger("llm")

# The server names the accepted range for an input that is too long and for one that is too
# short, so only a length named beside it says which of the two it refused.
_INPUT_RANGE = re.compile(
    r"Range of input length should be \[\d+, ?(\d+)\],? (?:but )?(?:got|is|was) (\d+)"
)


def _length_refusal(response: Any, request_chars: int) -> ContextOverflow | None:
    """A non-200 response as a refusal for length, or None when it is any other error."""
    message = response.message
    named = _INPUT_RANGE.search(message) if isinstance(message, str) else None
    if response.status_code != 400 or named is None or int(named[2]) <= int(named[1]):
        return None
    return ContextOverflow(
        message, window=int(named[1]), request=int(named[2]), request_chars=request_chars
    )


def _on_wrong_path(response: Any) -> bool:
    """Whether the server refused the model on this path, not the request."""
    message = getattr(response, "message", None)
    return (
        getattr(response, "status_code", None) == 400
        and isinstance(message, str)
        and message.startswith("url error")
    )


def _text(content: Any) -> str:
    """A message's text: a string on the text path, a list of parts on the multimodal one."""
    if isinstance(content, list):
        return "".join(part.get("text") or "" for part in content)
    return content or ""


def _read_facts(facts: RequestFacts, response: Any, tool_calls: List[ToolCallDef]) -> None:
    """Take in one stream event or one whole response."""
    usage = getattr(response, "usage", None)
    reason = getattr(response.output.choices[0], "finish_reason", None)
    facts.add(
        # The SDK fills in 0 for a count the server did not send.
        prompt=(field_at(usage, "input_tokens") or None,),
        completion=(field_at(usage, "output_tokens") or None,),
        reasoning=field_at(usage, "output_tokens_details", "reasoning_tokens"),
        cached=field_at(usage, "prompt_tokens_details", "cached_tokens"),
        reason=None if reason == "null" else reason,  # "null" while the reply is written
        calls=tool_calls,
    )


class QwenStreamError(Exception):
    """DashScope answered a streaming request with a non-200 status (R13).

    ``str()`` is only ``Error code: <status>``; the upstream text is on ``body``, so the user
    sees the reason and no log record or traceback carries it.
    """

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(f"Error code: {status_code}")


class QwenNativeProvider(AIProvider):
    """
    Provider for Alibaba Qwen models using the official DashScope SDK.
    Optimized for Qwen's specific ReAct tool-calling and reasoning patterns.
    """

    # The profile's own endpoint. None: the SDK's default.
    _endpoint: Optional[str] = None
    # Models the server refused on the text path.
    _multimodal: frozenset[str] = frozenset()

    def __init__(self, config: Config, interaction_sink=None):
        self.config = config
        self.interaction_sink = interaction_sink
        # DashScope often uses an environment variable or explicit key
        self.api_key = config.api_key or os.environ.get("DASHSCOPE_API_KEY")
        # Without a base_url in the profile, the config names a local Ollama there.
        if "base_url" in config.model_fields_set:
            self._endpoint = config.base_url

    def _request(self, model: str, messages: List[Dict[str, Any]], tools: Any) -> Dict[str, Any]:
        # Qwen prefers 'result_format="message"' for tool calling.
        # dashscope types `messages` as List[Message] (a dict subclass; plain
        # dicts are accepted at runtime).
        return dict(
            model=model,
            api_key=self.api_key,
            base_address=self._endpoint,
            messages=cast("List[Message]", messages),
            tools=tools,
            result_format='message',
        )

    # DashScope serves text models and multimodal ones on separate paths and refuses a model on
    # the other one, so the first refusal tells which path a model needs. Both methods below
    # block, so they belong in a worker thread.

    def _reply(self, request: Dict[str, Any]) -> Any:
        """The whole reply, from the path that serves the model."""
        from dashscope import Generation, MultiModalConversation

        if request["model"] not in self._multimodal:
            reply = Generation.call(**request)
            if not _on_wrong_path(reply):
                return reply
            self._multimodal |= {request["model"]}
        return MultiModalConversation.call(**request)

    def _events(self, request: Dict[str, Any]) -> "Generator[Any, None, None]":
        """The events of a streamed reply, from the path that serves the model."""
        from dashscope import Generation, MultiModalConversation

        # incremental_output: Qwen specific streaming
        request = {**request, "stream": True, "incremental_output": True}
        if request["model"] not in self._multimodal:
            events = iter(cast("Generator[Any, None, None]", Generation.call(**request)))
            first = next(events, None)
            # Only a refusal before any output is about the path; a later error ends the reply.
            if not _on_wrong_path(first):
                if first is not None:
                    yield first
                    yield from events
                return
            self._multimodal |= {request["model"]}
        yield from cast("Generator[Any, None, None]", MultiModalConversation.call(**request))

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        # The SDK reads its arguments in a worker thread: it gets a copy of its own.
        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        request_chars = self.request_chars(model, messages, tools, options)
        response = cast(
            "GenerationResponse",
            await asyncio.to_thread(self._reply, self._request(model, messages, tools)),
        )
        
        if response.status_code != 200:
            if refusal := _length_refusal(response, request_chars):
                raise refusal
            raise RuntimeError(f"Qwen API failed: {response.message}")

        reply = self._normalize_response(response)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        _read_facts(facts, response, reply.tool_calls)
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
        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        request_chars = self.request_chars(model, messages, tools, options)
        facts = RequestFacts(CHAT_COMPLETION_STOPS, request_chars)
        events = self._events(self._request(model, messages, tools))
        reading = threading.Lock()

        def read() -> "Optional[GenerationResponse]":
            with reading:
                return next(events, None)

        def leave() -> None:
            with reading:
                events.close()

        # The SDK blocks until the next event is there, so worker threads do the reading. A
        # cancelled request ends at once, and its connection with the read still on its way.
        try:
            while (response := await asyncio.to_thread(read)) is not None:
                if response.status_code != 200:
                    if refusal := _length_refusal(response, request_chars):
                        raise refusal
                    # Read once: the message is arbitrary upstream text, so only
                    # its size reaches the log. `is None`, not truthiness — a
                    # falsy-but-present message still has a real length.
                    message = response.message
                    message_chars = len("" if message is None else str(message))
                    logger.error(
                        "Qwen streaming error: status={} message_chars={}",
                        response.status_code, message_chars,
                    )
                    # Raise, never end the stream quietly: a stream cut off by an
                    # upstream error would otherwise look like a finished reply (R13).
                    raise QwenStreamError(
                        response.status_code, "" if message is None else str(message)
                    )
                normalized = self._normalize_chunk(response)
                _read_facts(facts, response, normalized.tool_calls)
                yield normalized
        finally:
            asyncio.get_running_loop().run_in_executor(None, leave)
        yield NormalizedStreamChunk(facts=facts.usage())

    def _normalize_response(self, response: Any) -> NormalizedStreamChunk:
        msg = response.output.choices[0].message
        content = _text(msg.get("content"))
        tool_calls = []
        
        raw_calls = msg.get("tool_calls", [])
        if raw_calls:
            for tc in raw_calls:
                tool_calls.append(
                    ToolCallDef(
                        id=tc.get("id", ""),
                        name=tc["function"]["name"],
                        arguments=tc["function"]["arguments"]
                    )
                )
        
        return NormalizedStreamChunk(
            content=content,
            reasoning=msg.get("reasoning_content") or "",
            tool_calls=tool_calls,
            raw_chunk=response
        )

    def _normalize_chunk(self, response: Any) -> NormalizedStreamChunk:
        # DashScope incremental output sends the delta in the message
        msg = response.output.choices[0].message
        content = _text(msg.get("content"))
        tool_calls = []
        
        raw_calls = msg.get("tool_calls", [])
        if raw_calls:
            for tc in raw_calls:
                tool_calls.append(
                    ToolCallDef(
                        id=tc.get("id", ""),
                        name=tc["function"].get("name", ""),
                        arguments=tc["function"].get("arguments", "")
                    )
                )
                
        return NormalizedStreamChunk(
            content=content,
            reasoning=msg.get("reasoning_content") or "",
            tool_calls=tool_calls,
            raw_chunk=response
        )

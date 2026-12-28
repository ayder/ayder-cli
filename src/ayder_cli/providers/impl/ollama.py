"""Ollama provider routed through per-family chat drivers."""

import copy
import json
import re
from collections.abc import Mapping
from contextlib import aclosing
from typing import Any, AsyncGenerator, Dict, List, Literal, Optional

import httpx
from ollama import AsyncClient, ChatResponse, ResponseError, ShowResponse
from ollama._client import _copy_messages, _copy_tools
from ollama._types import ChatRequest, ShowRequest

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits, Stop
from ayder_cli.core.reasoning import validate_effort
from ayder_cli.log import get_logger
from ayder_cli.providers.base import (
    AIProvider,
    NormalizedStreamChunk,
    RequestFacts,
    ToolCallDef,
    available_size_refusal,
    rendered_chars,
    reported_int,
    reported_limit,
)
from ayder_cli.providers.impl.ollama_drivers._errors import (
    OllamaServerToolBug,
    classify_ollama_error,
)
from ayder_cli.providers.impl.ollama_drivers.base import ChatDriver, DriverMode
from ayder_cli.providers.impl.ollama_drivers.generic_xml import GenericXMLDriver
from ayder_cli.providers.impl.ollama_drivers.registry import DriverRegistry
from ayder_cli.providers.impl.ollama_inspector import OllamaInspector

logger = get_logger("llm")

ThinkOption = bool | Literal["low", "medium", "high"] | None

_STOPS: Mapping[str, Stop] = {"stop": Stop.END, "length": Stop.LENGTH}
# ayder's name of a request option, and the server's.
_OPTIONS = {
    "max_context_tokens": "num_ctx",
    "max_output_tokens": "num_predict",
    "stop_sequences": "stop",
}

# What the server says with ``shift`` off when the prompt leaves no room for a reply
# (Ollama v0.40.25, llm/llama_server.go:2805). It names no figures.
_NO_ROOM = "the prompt is longer than the context length currently available to the model"
# The MLX runner refuses only at the model's own maximum (Ollama v0.40.25,
# mlxrunner/pipeline.go:172). Its request figure is the prompt alone.
_MODEL_MAXIMUM = re.compile(
    r"input length \((\d+) tokens\) exceeds the model's maximum context length \((\d+) tokens\)"
)


def _request_error(error: str, status: int, request_chars: int) -> Exception:
    """The exception for an error the server sent, as an HTTP status or inside the stream (-1)."""
    failure = ResponseError(error, status)
    message = failure.error  # the SDK takes it out of a JSON body, whatever its type
    if status not in (400, -1) or not isinstance(message, str):
        return failure
    if _NO_ROOM in message:
        return ContextOverflow(message, request_chars=request_chars)
    if named := _MODEL_MAXIMUM.search(message):
        request, window = int(named[1]), int(named[2])
        return ContextOverflow(
            message, window=window, request=request, request_chars=request_chars
        )
    return available_size_refusal(message, request_chars) or failure


def _tagged(name: str | None) -> str:
    """``name`` with the tag the server fills in where none is given."""
    name = name or ""
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _read_facts(facts: RequestFacts, event: dict[str, Any], tool_calls: list) -> None:
    """Take in one event as the server sent it: the SDK's type has no cached count."""
    facts.add(
        prompt=(event.get("prompt_eval_count"),),
        completion=(event.get("eval_count"),),
        cached=event.get("prompt_eval_cached_count"),
        reason=event.get("done_reason"),
        calls=tool_calls,
    )


class OllamaProvider(AIProvider):
    """Native wire-protocol provider for local Ollama models.

    Family-specific prompt rendering and tool-call parsing live in
    ollama_drivers. DriverRegistry resolves the active driver via explicit
    chat_protocol override, matrix lookup, driver self-claim, then the native
    default. Reactive fallback runs only for classified Ollama server tool bugs
    before the stream has committed user-visible output.
    """

    def __init__(self, config: Any, interaction_sink: Any = None) -> None:
        super().__init__(config, interaction_sink)
        self.config = config
        host = getattr(config, "base_url", "http://localhost:11434")
        # Strip /v1 suffix if present (legacy config). An explicit None leaves the
        # host to the SDK, which reads OLLAMA_HOST.
        if host is not None and host.rstrip("/").endswith("/v1"):
            host = host.rstrip("/")[:-3]
        self._host = host
        self._client = AsyncClient(host=host)
        self._registry: DriverRegistry | None = None

    async def list_models(self) -> List[str]:
        try:
            response = await self._client.list()
            return [m.model for m in response.models if m.model]
        except Exception:  # noqa: BLE001 - Ollama SDK boundary: list() surfaces transport, protocol and model-parse failures
            logger.opt(exception=True).warning("Failed to list Ollama models")
            return []

    async def limits(self, model: str) -> Limits:
        """The context ``model`` is loaded with. While it is not loaded, the context the server
        would load it with for a request of this profile, or the model's own maximum where the
        server does not name one. A server that does not say what it loaded the model with leaves
        that unknown: the maximum can be far above it."""
        try:
            loaded = [
                row for row in (await self._client.ps()).models
                if _tagged(model) in [_tagged(name) for name in (row.model, row.name) if name]
            ]
            for row in loaded:
                if (window := reported_limit(row.context_length)) is not None:
                    return Limits(window, None, None, {"window": "loaded by the server"})
            if loaded:
                return UNKNOWN_LIMITS
            # The SDK's show() can neither send options nor return the context, hence its HTTP
            # client, as in ``_post_chat``. A chat request's ``num_ctx`` decides the context.
            body = ShowRequest(model=model).model_dump(exclude_none=True)
            cap = reported_int(getattr(self.config, "max_context_tokens", None))
            if cap is not None and cap > 0:
                body["options"] = {"num_ctx": cap}
            response = await self._client._client.post("/api/show", json=body)
            response.raise_for_status()
            shown = response.json()
            details = ShowResponse.model_validate(shown).modelinfo or {}
        except (ResponseError, ConnectionError, httpx.HTTPError, ValueError):
            return UNKNOWN_LIMITS
        if window := reported_limit(shown.get("serving_context_length")):  # 0 is not known
            return Limits(window, None, None, {"window": "to be loaded by the server"})
        for key, value in details.items():
            if not key.endswith(".context_length"):
                continue
            if (window := reported_limit(value)) is not None:
                return Limits(window, None, None, {"window": "model maximum"})
        return UNKNOWN_LIMITS

    def request_chars(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Characters of the first attempt at this request, as far as it is known now: a
        model's driver is found by its first request, and until then counts as native."""
        driver: ChatDriver | None = None
        if self.config.chat_protocol != "ollama":
            driver = GenericXMLDriver()
        elif self._registry is not None:
            driver = self._registry.peek(model)
        if driver is not None and driver.mode is not DriverMode.NATIVE:
            messages, tools = driver.predict_messages(messages, tools or []), None
        return self._body_chars(
            self._chat_body(
                model, self._convert_messages(messages, warn=False), tools, None, options
            )
        )

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> NormalizedStreamChunk:
        # Collect full response from streaming
        final = NormalizedStreamChunk()
        async for chunk in self.stream_with_tools(messages, model, tools, options, verbose):
            final.content += chunk.content
            final.reasoning += chunk.reasoning
            # Each native call arrives whole, in an event of its own.
            final.tool_calls.extend(chunk.tool_calls)
            if chunk.usage:
                final.usage = chunk.usage
            if chunk.facts:
                final.facts = chunk.facts
        return final

    async def stream_with_tools(
        self,
        messages: List[Dict[str, Any]],
        model: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        options: Optional[Dict[str, Any]] = None,
        verbose: bool = False,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        if self._registry is None:
            inspector = OllamaInspector(host=self._host)
            self._registry = DriverRegistry(inspector)

        driver_override_name = (
            None if self.config.chat_protocol == "ollama" else "generic_xml"
        )
        if (
            driver_override_name is not None
            and self.config.chat_protocol not in {"ollama", "xml"}
        ):
            logger.warning(
                "Ollama chat_protocol={!r} is not "
                "recognized; forcing generic_xml fallback",
                self.config.chat_protocol,
            )

        # The caller's lists may change while the model is looked up or an attempt fails.
        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        driver = await self._registry.resolve(model, override=driver_override_name)
        logger.info("Ollama driver={} mode={} for {!r}", driver.name, driver.mode.value, model)

        committed = False
        try:
            async with aclosing(
                self._stream_with_driver(driver, messages, model, tools, options)
            ) as chunks:
                async for chunk in chunks:
                    if chunk.content or chunk.reasoning or chunk.tool_calls:
                        committed = True
                    yield chunk
        except OllamaServerToolBug as exc:
            if committed or not driver.fallback_driver:
                raise
            fallback = self._registry.get(driver.fallback_driver)
            logger.info(
                "{} ({}) failed mid-stream (error_type={}); "
                "transparently retrying with {} ({})",
                driver.name, driver.mode.value, type(exc).__name__,
                fallback.name, fallback.mode.value,
            )
            async with aclosing(
                self._stream_with_driver(fallback, messages, model, tools, options)
            ) as chunks:
                async for chunk in chunks:
                    yield chunk

    def _configured_think(self) -> ThinkOption:
        """Return the configured Ollama think option.

        ``Config`` defaults this to True. Tests often pass loose mocks without a
        real ``think`` field; those should behave like the real default.
        """
        effort = getattr(self.config, "reasoning_effort", None)
        if isinstance(effort, str):
            validate_effort("ollama", effort)
            if effort == "none":
                return False
            if effort == "low":
                return "low"
            if effort == "medium":
                return "medium"
            if effort == "high":
                return "high"
        value = getattr(self.config, "think", True)
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "yes", "on", "1"}:
                return True
            if normalized in {"false", "no", "off", "0"}:
                return False
            if normalized == "low":
                return "low"
            if normalized == "medium":
                return "medium"
            if normalized == "high":
                return "high"
        return True

    @staticmethod
    def _is_unsupported_thinking_error(exc: BaseException) -> bool:
        """Return True when Ollama rejected the requested thinking mode."""
        message = str(exc).lower()
        if "think" not in message and "thinking" not in message:
            return False
        return any(
            marker in message
            for marker in (
                "not support",
                "unsupported",
                "invalid",
                "unknown field",
                "unrecognized",
            )
        )

    @staticmethod
    def _chunk_committed(chunk: NormalizedStreamChunk) -> bool:
        return bool(chunk.content or chunk.reasoning or chunk.tool_calls)

    async def _stream_with_driver(
        self,
        driver: ChatDriver,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None,
        options: dict[str, Any] | None,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        if driver.mode is DriverMode.NATIVE:
            attempt = self._stream_native(messages, model, tools, options)
        else:
            attempt = self._stream_in_content(driver, messages, model, tools, options)
        try:
            async with aclosing(attempt) as chunks:
                async for chunk in chunks:
                    yield chunk
        except ContextOverflow:
            raise
        except Exception as exc:
            logger.opt(exception=True).debug("Ollama stream raised; classifying error")
            classified = classify_ollama_error(exc)
            if classified is exc:
                raise
            raise classified from exc

    @staticmethod
    def _usage_mapping(chunk: ChatResponse) -> dict[str, int] | None:
        """The mapping the loop reads; only the last event has one."""
        if not chunk.done:
            return None
        prompt, completion = chunk.prompt_eval_count or 0, chunk.eval_count or 0
        return {
            "total_tokens": prompt + completion,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "prompt_eval_ns": chunk.prompt_eval_duration or 0,
            "eval_ns": chunk.eval_duration or 0,
            "load_ns": chunk.load_duration or 0,
        }

    @staticmethod
    def _chat_body(
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        think: ThinkOption,
        options: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """One attempt's request body, built by the SDK's request type.

        The SDK's own chat() can send neither ``truncate`` nor ``shift``. Without a cap the
        server chooses the context itself.
        """
        named = {
            theirs: value for ours, theirs in _OPTIONS.items() if (value := (options or {}).get(ours))
        }
        body = ChatRequest(
            model=model,
            messages=list(_copy_messages(messages)),
            tools=list(_copy_tools(tools)),
            stream=True,
            keep_alive=-1,
            think=think,
            options=named or None,
        ).model_dump(exclude_none=True)
        # Neither drop the oldest messages of a prompt that is too long nor shift them out
        # while the reply is written: the server refuses, or stops the reply, instead.
        body["truncate"] = False
        body["shift"] = False
        return body

    @staticmethod
    def _body_chars(body: dict[str, Any]) -> int:
        return rendered_chars(body["messages"], body["tools"])

    async def _post_chat(
        self, body: dict[str, Any]
    ) -> AsyncGenerator[tuple[dict[str, Any], ChatResponse], None]:
        """Send one chat request and yield its events: as the server sent them, and parsed.

        The request goes through the SDK's HTTP client, so the host, headers, timeouts and
        redirects are the SDK's.
        """
        async with self._client._client.stream("POST", "/api/chat", json=body) as response:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                await response.aread()
                raise _request_error(
                    response.text, response.status_code, self._body_chars(body)
                ) from None
            async for line in response.aiter_lines():
                event = json.loads(line)
                if error := event.get("error"):
                    raise _request_error(error, -1, self._body_chars(body))
                yield event, ChatResponse(**event)

    async def _stream_native(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None,
        options: dict[str, Any] | None,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        think = self._configured_think()
        committed = False
        try:
            async with aclosing(
                self._stream_native_once(messages, model, tools, options, think)
            ) as chunks:
                async for chunk in chunks:
                    if self._chunk_committed(chunk):
                        committed = True
                    yield chunk
        except ContextOverflow:
            raise
        except Exception as exc:
            logger.opt(exception=True).debug("Ollama native stream raised; evaluating fallback")
            if (
                committed
                or think is False
                or isinstance(getattr(self.config, "reasoning_effort", None), str)
                or not self._is_unsupported_thinking_error(exc)
            ):
                raise
            logger.info(
                "Ollama model {!r} rejected think={!r}; retrying with think=False",
                model, think,
            )
            async with aclosing(
                self._stream_native_once(messages, model, tools, options, False)
            ) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def _stream_native_once(
        self,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None,
        options: dict[str, Any] | None,
        think: ThinkOption,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        body = self._chat_body(
            model,
            self._convert_messages(messages),
            self._convert_tools(tools) if tools else None,
            think,
            options,
        )
        facts = RequestFacts(_STOPS, self._body_chars(body))
        reported = False

        # Tool-call ids must be unique across the WHOLE stream. Ollama sends
        # each parallel tool call complete in its own chunk, and the chat loop
        # falls back to matching by id when a chunk carries no stream index.
        # Enumerating per chunk made every chunk's first call "call_0", so
        # distinct calls merged into one entry: their arguments were
        # concatenated and the later names discarded.
        call_seq = 0

        async with aclosing(self._post_chat(body)) as events:
            async for event, chunk in events:
                msg = chunk.message
                tool_calls = []
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        raw_args = tc.function.arguments
                        args = raw_args if isinstance(raw_args, str) else json.dumps(raw_args)
                        tool_calls.append(
                            ToolCallDef(
                                id=f"call_{call_seq}",
                                name=tc.function.name,
                                arguments=args,
                            )
                        )
                        call_seq += 1

                _read_facts(facts, event, tool_calls)
                last = bool(chunk.done) and not reported
                reported = reported or last
                yield NormalizedStreamChunk(
                    content=msg.content or "",
                    reasoning=msg.thinking or "",
                    tool_calls=tool_calls,
                    raw_chunk=chunk,
                    usage=self._usage_mapping(chunk),
                    facts=facts.usage() if last else None,
                )
        if not reported:  # the stream ended without its last event
            yield NormalizedStreamChunk(facts=facts.usage())

    async def _stream_in_content(
        self,
        driver: ChatDriver,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None,
        options: dict[str, Any] | None,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        think = self._configured_think()
        committed = False
        try:
            async with aclosing(
                self._stream_in_content_once(driver, messages, model, tools, options, think)
            ) as chunks:
                async for chunk in chunks:
                    if self._chunk_committed(chunk):
                        committed = True
                    yield chunk
        except ContextOverflow:
            raise
        except Exception as exc:
            logger.opt(exception=True).debug("Ollama in-content stream raised; evaluating fallback")
            if (
                committed
                or think is False
                or isinstance(getattr(self.config, "reasoning_effort", None), str)
                or not self._is_unsupported_thinking_error(exc)
            ):
                raise
            logger.info(
                "Ollama model {!r} rejected think={!r}; retrying with think=False",
                model, think,
            )
            async with aclosing(
                self._stream_in_content_once(driver, messages, model, tools, options, False)
            ) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def _stream_in_content_once(
        self,
        driver: ChatDriver,
        messages: list[dict[str, Any]],
        model: str,
        tools: list[dict[str, Any]] | None,
        options: dict[str, Any] | None,
        think: ThinkOption,
    ) -> AsyncGenerator[NormalizedStreamChunk, None]:
        formatted_messages = driver.render_tools_into_messages(messages, tools or [])
        body = self._chat_body(
            model, self._convert_messages(formatted_messages), None, think, options
        )
        facts = RequestFacts(_STOPS, self._body_chars(body))

        raw_content = ""
        raw_thinking = ""
        display_filter = driver.display_filter()

        async with aclosing(self._post_chat(body)) as events:
            async for event, chunk in events:
                _read_facts(facts, event, [])
                msg = chunk.message
                content_text = msg.content or ""
                thinking_text = msg.thinking or ""
                raw_content += content_text
                raw_thinking += thinking_text

                if content_text or thinking_text or chunk.done:
                    if display_filter is not None:
                        visible_content, visible_thinking = display_filter.feed(
                            content_text, thinking_text
                        )
                    else:
                        visible_content = content_text
                        visible_thinking = thinking_text

                    yield NormalizedStreamChunk(
                        content=visible_content,
                        reasoning=visible_thinking,
                        tool_calls=[],
                        raw_chunk=chunk,
                        usage=self._usage_mapping(chunk),
                    )

        # Only the whole text says whether it holds calls, so the stop is named after it.
        final_calls = driver.parse_tool_calls(raw_content, raw_thinking)
        facts.add(calls=final_calls)
        yield NormalizedStreamChunk(tool_calls=final_calls, facts=facts.usage())

    def _convert_messages(self, messages: List[Dict[str, Any]], *, warn: bool = True) -> list:
        """Convert OpenAI-format messages to ollama SDK-compatible format.

        The ollama SDK's _copy_messages() runs each dict through:
            {k: v for k, v in dict(msg).items() if v}  → Message.model_validate()

        This means:
        - Falsy values (empty string, None, empty list) are DROPPED before validation
        - Message.tool_calls[].function.arguments must be dict, not JSON string
        - Tool result messages use 'tool_name' (not 'name')
        - Extra fields (tool_call_id, type, reasoning_content) are silently ignored
        """
        converted = []
        for msg in messages:
            role = msg["role"]
            content = msg.get("content") or None  # Normalize "" → None (SDK drops "" anyway)

            entry: Dict[str, Any] = {"role": role}

            # Only set content if non-empty (SDK drops falsy values anyway)
            if content:
                entry["content"] = content

            if role == "assistant" and msg.get("tool_calls"):
                tool_calls = []
                for tc in msg["tool_calls"]:
                    func = tc.get("function", {})
                    name = func.get("name", "").strip()

                    # Skip dummy/placeholder tool calls from streaming gaps
                    if not name:
                        continue

                    args = func.get("arguments", {})
                    # SDK requires arguments as dict (Mapping[str, Any]), not JSON string
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except (json.JSONDecodeError, ValueError):
                            if warn:  # a request, not a count of one
                                logger.warning(
                                    "Malformed tool arguments for '{}': "
                                    "{} chars — replacing with empty dict",
                                    name, len(args),
                                )
                            args = {}
                    if not isinstance(args, dict):
                        args = {}

                    tool_calls.append({
                        "function": {
                            "name": name,
                            "arguments": args,
                        }
                    })

                if tool_calls:
                    entry["tool_calls"] = tool_calls

            elif role == "tool":
                # SDK uses 'tool_name' not 'name' for tool result correlation
                tool_name = msg.get("name") or msg.get("tool_name") or ""
                if tool_name:
                    entry["tool_name"] = tool_name

            converted.append(entry)
        return converted

    def _convert_tools(self, tools: List[Dict[str, Any]]) -> list:
        """Convert OpenAI-format tool schemas to ollama format."""
        return tools

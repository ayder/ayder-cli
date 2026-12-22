"""Shared fakes for the chat-loop turn tests (environment: local-faked).

A scripted provider, recording callbacks and a recording registry stand in for
everything ``ChatLoop`` talks to, so a whole turn runs without a network, a UI
or a real tool. The turn-integrity plan reuses these
in every step, so they stay general: tests choose what each piece does.

The provider replays one scripted list per LLM call. A script item is a stream
chunk, an exception (raised when the stream reaches it) or a ``Stall`` (the
stream waits there until the test releases it). The callbacks log every call,
in order, and raise from any callback a test names.
"""

from __future__ import annotations

import asyncio
import copy
import threading
from types import SimpleNamespace
from math import ceil
from typing import Any, Awaitable, Callable

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits, Usage
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig
from ayder_cli.providers.request_slots import RequestSlots
from ayder_cli.providers.base import (
    NormalizedStreamChunk,
    ToolCallDef,
    available_size_refusal,
    rendered_chars,
)
from tests.conversations import conversation, history

DEFAULT_PERMISSIONS = frozenset({"r", "w", "x", "http"})
TURN_TIMEOUT = 5.0
PARK_TIMEOUT = 5.0  # how long a parked tool, prompt or turn may wait for its test


# -- Scripted provider ---------------------------------------------------------


def chunk(
    content: str = "",
    reasoning: str = "",
    usage: dict[str, int] | None = None,
    calls: tuple[ToolCallDef, ...] | list[ToolCallDef] = (),
) -> NormalizedStreamChunk:
    """One stream chunk. ``calls`` are the tool-call deltas it carries."""
    built = NormalizedStreamChunk(content=content, reasoning=reasoning, usage=usage)
    built.tool_calls = list(calls)
    return built


def delta(
    id: str = "",
    name: str = "",
    arguments: str = "",
    index: int | None = None,
    thought_signature: str | None = None,
) -> ToolCallDef:
    """A tool-call delta as a provider yields it.

    ``index`` is the provider's stream position (``_stream_index``, which the
    OpenAI driver sets); None leaves the attribute off, as the other drivers do.
    """
    call = ToolCallDef(id=id, name=name, arguments=arguments, thought_signature=thought_signature)
    if index is not None:
        setattr(call, "_stream_index", index)
    return call


class Stall:
    """A point in a scripted stream where the provider waits for ``release``.

    ``entered`` is set when the stream reaches the stall, so a test can act
    while the turn is parked there (cancel it, raise a signal, ...). A stream
    that is cancelled at the stall never resumes.
    """

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()


class Late(asyncio.Event):
    """A reply on its way whose server does not heed the cancellation, but answers after it."""

    async def wait(self):
        try:
            return await super().wait()
        except asyncio.CancelledError:
            return await super().wait()


class Pool(RequestSlots):
    """A pool of one slot. ``parked`` is set when a request finds it taken and waits."""

    def __init__(self) -> None:
        super().__init__(1)
        self.parked = asyncio.Event()

    def hold(self, limit_from=None):
        if self.in_use:
            self.parked.set()
        return super().hold(limit_from)


class ScriptedProvider:
    """Replays one scripted item list per LLM call; the last list repeats.

    ``iterations`` are lists of ``NormalizedStreamChunk``, exceptions and
    ``Stall`` objects. ``calls`` counts the LLM calls made, ``requests``
    keeps a copy of the messages each call was given and ``options`` its options.
    """

    def __init__(self, *iterations: list[Any]) -> None:
        if not iterations:
            raise ValueError("a script needs at least one iteration")
        self.iterations = [list(items) for items in iterations]
        self.calls = 0
        self.requests: list[list[dict]] = []
        self.schemas: list[list[dict]] = []
        self.models: list[str | None] = []
        self.options: list[dict] = []

    def answer(self, messages, tools) -> list[Any]:
        """The items that come back for the request just noted."""
        return self.iterations[min(self.calls, len(self.iterations)) - 1]

    async def stream_with_tools(self, messages, model=None, tools=None, options=None, verbose=False):
        self.calls += 1
        self.requests.append(copy.deepcopy(list(messages)))
        self.schemas.append(copy.deepcopy(tools or []))
        self.models.append(model)
        self.options.append(copy.deepcopy(options or {}))
        # Yield to the event loop, so a loop that never ends still lets the
        # test's wait_for time out instead of hanging the suite.
        await asyncio.sleep(0)
        for item in self.answer(messages, tools):
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, Stall):
                item.entered.set()
                await item.release.wait()
                continue
            yield item


class CountingProvider(ScriptedProvider):
    """Also counts as a server does, from request ``counts_from`` on: a token for every ``per``
    characters, and 500 for each reply. Whoever asks for its limits waits until ``serve`` names
    the window."""

    REPLY = 500
    per = 4

    def __init__(self, *iterations: list[Any], counts_from: int = 0) -> None:
        super().__init__(*iterations)
        self._counts_from = counts_from
        self._served: Limits | None = None
        self._known = asyncio.Event()

    def serve(self, window: int) -> None:
        self._served = Limits(window, None, None, {"window": "model list"})
        self._known.set()

    async def limits(self, model: str) -> Limits:
        await self._known.wait()
        return self._served

    async def stream_with_tools(self, messages, model=None, tools=None, options=None, verbose=False):
        tokens, per = ceil(rendered_chars(messages, tools) / self.per), self.per
        async for item in super().stream_with_tools(messages, model, tools, options, verbose):
            yield item
        if self.calls > self._counts_from:
            yield NormalizedStreamChunk(
                facts=Usage(tokens, self.REPLY, None, None, None, request_chars=per * tokens)
            )


class LimitedProvider(CountingProvider):
    """The same server with ``limits`` that it names at once, or with None those of ``serve``, and
    its model, which also answers a summary request, with the next of ``summaries``: a text, or
    items as in a script. The server
    refuses a prompt of more than ``holds`` tokens, with its figures unless ``numbered`` is False.

    ``kinds`` says what came in, in order: "request", "summary", or "refused ..." for either, and
    ``sizes`` how many tokens long it was.
    """

    def __init__(
        self, *iterations: list[Any], limits: Limits | None = UNKNOWN_LIMITS,
        holds: int | None = None, numbered: bool = True, summaries: tuple[Any, ...] = (), counts_from: int = 0,
    ) -> None:
        super().__init__(*iterations, counts_from=counts_from)
        self.named, self.holds, self.numbered = limits, holds, numbered
        self.summaries = list(summaries)
        self.kinds: list[str] = []
        self.sizes: list[int] = []

    async def limits(self, model: str) -> Limits:
        return self.named or await super().limits(model)

    def of(self, kind: str) -> list[list[dict]]:
        return [view for what, view in zip(self.kinds, self.requests) if what == kind]

    def answer(self, messages, tools) -> list[Any]:
        size = ceil(rendered_chars(messages, tools) / self.per)
        kind = "request"
        if str(messages[-1]["content"]).startswith("A summary is about to"):
            kind = "summary"
        too_long = self.holds is not None and size > self.holds
        self.sizes.append(size)
        self.kinds.append(f"refused {kind}" if too_long else kind)
        if too_long:
            words = (
                f"request ({size} tokens) exceeds the available context size ({self.holds} tokens)"
            )
            if self.numbered:
                return [available_size_refusal(words, self.per * size)]
            return [ContextOverflow("the prompt is too long")]
        if kind == "summary":
            given = self.summaries.pop(0) if self.summaries else "They read the files."
            return [chunk(given)] if isinstance(given, str) else given
        return self.iterations[min(self.kinds.count("request"), len(self.iterations)) - 1]


def window_with(loop: ChatLoop, space: int) -> int:
    """The window that leaves ``space`` tokens for the results of the batch that ``loop`` runs,
    beside what no fold can take away and the room for a reply."""
    now = loop.conversation.snapshot
    size = loop.context.budget.size([*now.prefix(), now.view()[-1]])
    return ceil(size) + CountingProvider.REPLY + space


# -- Recording callbacks -------------------------------------------------------

_Raises = BaseException | Callable[..., None]


class RecordingCallbacks:
    """``ChatCallbacks`` that logs every call, in order, and can raise on demand.

    ``calls`` holds ``(callback name, arguments)`` for every call, including
    ``is_cancelled`` polls; ``of(*names)`` filters it. ``raises`` maps a
    callback name to an exception (raised after the call is logged) or to a
    function that receives the call's arguments and may raise. ``confirm`` is
    what ``request_confirmation`` answers: an action string (``approve``,
    ``deny`` or ``instruct``), None (the dialog was closed), or a function of
    the tool name and arguments that returns one of those.
    """

    def __init__(
        self,
        *,
        confirm: str | None | Callable[[str, dict], Any] = "approve",
        raises: dict[str, _Raises] | None = None,
        cancelled: bool = False,
    ) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.confirm = confirm
        self.raises: dict[str, _Raises] = dict(raises or {})
        self.cancelled = cancelled

    def _note(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        spec = self.raises.get(name)
        if spec is None:
            return
        if isinstance(spec, BaseException):
            raise spec
        spec(*args)

    def of(self, *names: str) -> list[tuple[str, tuple]]:
        """The logged calls to the named callbacks, in order."""
        return [call for call in self.calls if call[0] in names]

    @property
    def system(self) -> list[str]:
        return [args[0] for _, args in self.of("on_system_message")]

    def starts_by_key(self) -> dict[str, list[tuple[str, dict]]]:
        """``on_tool_start`` calls as ``{call_id: [(name, arguments), ...]}``."""
        grouped: dict[str, list[tuple[str, dict]]] = {}
        for _, (call_id, name, arguments) in self.of("on_tool_start"):
            grouped.setdefault(call_id, []).append((name, arguments))
        return grouped

    def completes_by_key(self) -> dict[str, list[str]]:
        """``on_tool_complete`` calls as ``{call_id: [result, ...]}``."""
        grouped: dict[str, list[str]] = {}
        for _, (call_id, result) in self.of("on_tool_complete"):
            grouped.setdefault(call_id, []).append(result)
        return grouped

    def on_thinking_start(self) -> None:
        self._note("on_thinking_start")

    def on_thinking_stop(self) -> None:
        self._note("on_thinking_stop")

    def on_assistant_content(self, text: str) -> None:
        self._note("on_assistant_content", text)

    def on_thinking_content(self, text: str) -> None:
        self._note("on_thinking_content", text)

    def on_token_usage(self, total_tokens: int) -> None:
        self._note("on_token_usage", total_tokens)

    def on_tool_start(self, call_id: str, name: str, arguments: dict) -> None:
        self._note("on_tool_start", call_id, name, arguments)

    def on_tool_complete(self, call_id: str, result: str) -> None:
        self._note("on_tool_complete", call_id, result)

    def on_tools_cleanup(self) -> None:
        self._note("on_tools_cleanup")

    def on_system_message(self, text: str) -> None:
        self._note("on_system_message", text)

    async def request_confirmation(self, name: str, arguments: dict) -> object | None:
        self._note("request_confirmation", name, arguments)
        answer = self.confirm(name, arguments) if callable(self.confirm) else self.confirm
        if answer is None or not isinstance(answer, str):
            return answer
        return SimpleNamespace(action=answer, instructions="do X instead")

    def is_cancelled(self) -> bool:
        self._note("is_cancelled")
        return self.cancelled


# -- Recording registry and context --------------------------------------------


class RecordingRegistry:
    """A tool registry that records what ran.

    ``calls`` holds ``(name, arguments)`` for every executed call. ``results``
    maps a tool name to its result (``default`` otherwise); ``raises`` maps a
    tool name to an exception raised when it runs.
    """

    def __init__(
        self,
        *,
        results: dict[str, Any] | None = None,
        raises: dict[str, BaseException] | None = None,
        default: Any = "ok",
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.results = dict(results or {})
        self.raises = dict(raises or {})
        self.default = default

    def agent_definition(self, name: str):
        from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

        return TOOL_DEFINITIONS_BY_NAME.get(name)

    def execute(self, name: str, arguments: dict) -> Any:
        self.calls.append((name, dict(arguments)))
        if name in self.raises:
            raise self.raises[name]
        return self.results.get(name, self.default)

    def get_schemas(self, tags=None) -> list:
        return []


def make_loop(
    provider: Any,
    *,
    registry: RecordingRegistry | None = None,
    callbacks: RecordingCallbacks | None = None,
    messages: list[dict] | None = None,
    permissions: set[str] | frozenset[str] = DEFAULT_PERMISSIONS,
    **config: Any,
) -> ChatLoop:
    """A ``ChatLoop`` over the fakes. Read them back as ``loop.registry`` and
    ``loop.cb``; ``config`` goes to ``ChatLoopConfig``."""
    return ChatLoop(
        llm=provider,
        registry=registry or RecordingRegistry(),
        conversation=conversation(
            messages
            if messages is not None
            else [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        ),
        config=ChatLoopConfig(permissions=set(permissions), **config),
        callbacks=callbacks or RecordingCallbacks(),
    )


def turn_tasks(monkeypatch) -> list[asyncio.Task]:
    """The task of each turn from now on, in the order they start. A driver runs in another."""
    tasks, run = [], ChatLoop.run

    async def noted(self, *args: Any, **kwargs: Any) -> None:
        tasks.append(asyncio.current_task())
        await run(self, *args, **kwargs)

    monkeypatch.setattr(ChatLoop, "run", noted)
    return tasks


def run_turn(loop: ChatLoop, *, timeout: float = TURN_TIMEOUT, **kwargs: Any) -> None:
    """Run one turn to its end; a turn that never ends times out instead of hanging."""
    asyncio.run(asyncio.wait_for(loop.run(**kwargs), timeout=timeout))


def tool_messages(loop: ChatLoop) -> list[dict]:
    """The ``tool`` messages in the loop's history, in order."""
    return [m for m in history(loop) if m["role"] == "tool"]


def assistant_calls(loop: ChatLoop) -> list[dict]:
    """Every tool call recorded on an assistant message, in history order."""
    return [call for m in history(loop) if m["role"] == "assistant" for call in m.get("tool_calls", [])]


# -- Parking a turn, and what leaves a call ------------------------------------


class HeldRegistry(RecordingRegistry):
    """A registry whose tool blocks its worker thread until ``release`` is set.

    ``entered`` is set when the tool starts, so a test can act while it runs.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def execute(self, name: str, arguments: dict) -> Any:
        self.entered.set()
        self.release.wait(PARK_TIMEOUT)
        return super().execute(name, arguments)


class WaitingConfirmation(RecordingCallbacks):
    """Callbacks whose confirmation prompt stays open until ``gate`` is set.

    ``asked`` is set when the prompt opens.
    """

    def __init__(self) -> None:
        super().__init__()
        self.asked = asyncio.Event()
        self.gate = asyncio.Event()

    async def request_confirmation(self, name: str, arguments: dict) -> object | None:
        await super().request_confirmation(name, arguments)
        self.asked.set()
        await self.gate.wait()
        return SimpleNamespace(action="approve")


def cancel_parked_turn(
    loop: ChatLoop,
    parked: Callable[[], Awaitable[Any]],
    release: Callable[[], None] = lambda: None,
) -> tuple[str, asyncio.Task]:
    """Run a turn as a task, cancel it once ``parked`` returns, and say how it ended.

    Returns ``returned`` when ``run()`` returned normally or ``raised`` when the task ended with
    ``CancelledError``, and the task. ``release`` runs once the task has ended, to let a blocked
    worker finish after settlement.
    """

    async def main() -> tuple[str, asyncio.Task]:
        task = asyncio.create_task(loop.run())
        await asyncio.wait_for(parked(), PARK_TIMEOUT)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            assert task.cancelled()
            return "raised", task
        finally:
            release()
        return "returned", task

    return asyncio.run(main())


def escape(fn: Callable[..., Any], *args: Any) -> BaseException | None:
    """What leaves ``fn(*args)``, or None. Lets a test assert that nothing escaped."""
    try:
        fn(*args)
    except BaseException as exc:  # noqa: BLE001 - the test wants whatever escaped
        return exc
    return None

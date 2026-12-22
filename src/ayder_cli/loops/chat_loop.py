"""
ChatLoop — async chat loop for LLM agent interactions.

Extracts all LLM call + tool execution logic into a testable,
widget-free class. Communication with UI happens exclusively
through the ChatCallbacks protocol.

Renamed from TuiChatLoop (originally in tui/chat_loop.py) to enable
reuse by agents and other consumers beyond the TUI.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import json
import sys
import threading
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, List, Protocol, runtime_checkable

from ayder_cli.application.context_runtime import Allowance, ContextRuntime, OutOfCalls, Target
from ayder_cli.application.execution_policy import (
    ExecutionPolicy,
    ExecutionResult,
    PermissionDeniedError,
    ToolRequest,
    ValidationError,
)
from ayder_cli.context.compaction import Compaction
from ayder_cli.context.conversation import Conversation
from ayder_cli.context.facts import ContextOverflow, Usage
from ayder_cli.context.recovery import Next, Verdict
from ayder_cli.context.settlement import Outcome, ToolResult, settle
from ayder_cli.core.tool_results import truncate_tool_result
from ayder_cli.core.result import SuppliedSummary, ToolResultText, ToolSuccess
from ayder_cli.core.skills import loaded_text, unloaded_names
from ayder_cli.log import emit_event, get_logger
from ayder_cli.providers.base import _FunctionCall, _ToolCall, closing
from ayder_cli.providers.facts_session import FactsSession, ModelSwitched
from ayder_cli.providers.retry import retry_notice
from ayder_cli.tools.builtins.context import snapshot_conversation_for_clear
from ayder_cli.tools.definition import is_parallel_safe
from ayder_cli.tools.normalization import canonicalize_arguments
from ayder_cli.tools.schemas import TOOL_PERMISSIONS

llm_log = get_logger("llm")
tool_log = get_logger("tool")

if TYPE_CHECKING:
    from ayder_cli.providers import AIProvider
    from ayder_cli.tools.registry import ToolRegistry


@dataclass
class ChatLoopConfig:
    """Configuration for the chat loop."""

    model: str = "qwen3-coder:latest"
    provider: str = "ollama"  # Needed for provider initialization
    max_context_tokens: int | None = None  # the user's caps; None: the provider's own
    max_output_tokens: int | None = None
    stop_sequences: list = field(default_factory=list)
    permissions: set = field(default_factory=lambda: {"r"})
    tool_tags: frozenset | None = field(
        default_factory=lambda: frozenset({"core", "metadata"})
    )
    max_iterations: int = 0  # LLM calls per run(); 0 = unlimited
    verbose: bool = False
    pre_iteration_hook: Any | None = None  # async callable(conversation) -> None
    session_id: str | None = None
    run_id: int | None = None  # set only for agent loops; None for parent loops
    agent_permissions: Callable[[], set[str]] | None = field(default=None, kw_only=True)
    record_denial: Callable[[str, str], None] | None = field(default=None, kw_only=True)
    track_tool: Callable[[], Callable[[], None]] | None = field(default=None, kw_only=True)
    # Called when a skill was loaded or unloaded, once the conversation holds that.
    skills_changed: Callable[[], Any] = field(default=lambda: None, kw_only=True)


@dataclass(frozen=True)
class TurnOutcome:
    """How one ``ChatLoop.run()`` turn ended (R1).

    ``status`` is ``completed``, ``escalated``, ``failed`` or ``cancelled``.
    ``stage`` and ``message`` are set for ``failed`` only; ``reported`` says
    whether ``on_system_message`` delivered the message without raising.
    """

    status: str
    stage: str | None = None
    message: str | None = None
    reported: bool = False


_UNREPORTED = object()  # the report's default: the receiver did not return
_UNDESCRIBABLE_TEXT = "Error: the turn failed, and its error could not be described."
_NO_OUTCOME_TEXT = "Error: internal error in the chat loop: the turn ended without an outcome."
# The request is too long for the model. It is a stage of its own, because the provider works.
CONTEXT_OVERFLOW = "context_overflow"
_STAGE_PREFIX = {
    "llm": "Error: ",
    CONTEXT_OVERFLOW: "Error: the request is too long for the model: ",
    "hook": "Error: the pre-iteration hook failed: ",
    "tools": "Error: preparing the tool calls failed: ",
    "confirmation": "Error: the confirmation prompt failed: ",
    "ui": "Error: the user interface failed: ",
    "internal": "Error: internal error in the chat loop: ",
}


@dataclass
class _TurnEnd:
    """How one ``run()`` ends, kept local until the outer ``finally`` publishes it.

    ``decided`` is set by each exit and by the boundary's clauses; ``reported``
    is None until a report was attempted, then whether the receiver returned.
    ``finished`` is set once the turn's end has run: when it is False, a
    ``BaseException`` or a delivered cancellation left the turn's end, and the
    turn is ``cancelled``. ``cancels_at_entry`` is the task's cancel count when
    ``run()`` started.
    """

    decided: TurnOutcome | None = None
    reported: bool | None = None
    finished: bool = False
    cancels_at_entry: int = 0
    # The calls of the appended reply that the batch has not taken yet (R3b).
    unsettled: list = field(default_factory=list)

    def final(self) -> TurnOutcome:
        """The frozen outcome to publish. It cannot raise."""
        if not self.finished:
            return TurnOutcome("cancelled")
        decided = self.decided
        if decided is None:
            return TurnOutcome("failed", "internal", _NO_OUTCOME_TEXT, reported=bool(self.reported))
        if decided.status == "failed":
            return TurnOutcome("failed", decided.stage, decided.message, reported=bool(self.reported))
        return decided


def _failure_message(stage: str, exc: BaseException) -> str:
    """The text a failed turn shows for ``exc`` raised at ``stage`` (R7a).

    An empty description reads as the exception's class name, so a bare
    ``CancelledError`` is not shown as ``Error: ``.
    """
    description = _describe_llm_error(exc) if stage == "llm" else str(exc)
    return _STAGE_PREFIX[stage] + (description or type(exc).__name__)


def new_session_id() -> str:
    """Short unique id used to correlate events from one session."""
    import uuid

    return uuid.uuid4().hex[:12]


@runtime_checkable
class ChatCallbacks(Protocol):
    """Protocol so ChatLoop never touches UI widgets directly."""

    def on_thinking_start(self) -> None: ...
    def on_thinking_stop(self) -> None: ...
    def on_assistant_content(self, text: str) -> None: ...
    def on_thinking_content(self, text: str) -> None: ...
    def on_token_usage(self, total_tokens: int) -> None: ...

    def on_tool_start(self, call_id: str, name: str, arguments: dict) -> None: ...
    def on_tool_complete(self, call_id: str, result: str) -> None: ...
    def on_tools_cleanup(self) -> None: ...
    def on_system_message(self, text: str) -> None: ...
    async def request_confirmation(
        self, name: str, arguments: dict
    ) -> object | None: ...
    def is_cancelled(self) -> bool: ...


# Consecutive reasoning-only replies the loop prompts again before stopping.
_MAX_REASONING_RETRIES = 2
# The result of a call that lost part of its arguments to fragments the stream could not attribute.
_UNATTRIBUTED_CALL = (
    "Error: part of this call's arguments could not be attributed to it, so it was not run. "
    "Send the call again."
)
# The repeat count of an identical tool call from which its result gets a note.
_REPEAT_NOTE_AT = 3
# How much of a refused call's raw arguments the missing-argument error echoes.
_ECHO_MAX_CHARS = 300
_REPAIRED_PREFIX = (
    "[harness] arguments were truncated and repaired; "
    "verify the target is what you intended.\n"
)

_CANCELLED_BEFORE_RUN = "Tool call was cancelled before it ran."
_NOT_RUN_TURN_FAILED = "Tool call was not run because the turn failed."
_NOT_RUN_REFUSED = "Tool call was not run because the server refused the request."
_PARTIAL_REPLY_NOTICE = "The partial reply above was not saved."
_INTERRUPTED_WHILE_RUNNING = (
    "Tool call was interrupted while running and may have partially applied. "
    "Check the current state before retrying."
)


@dataclass
class _ToolBatch:
    """State owned by one ``_execute_tool_calls`` batch and all its workers.

    Worker threads keep a reference for their whole lifetime, and nothing is
    reset between batches, so a late worker of a cancelled batch can only
    touch its own batch. ``lock`` guards the start transition and the
    ``started``/``results`` records; ``cancelled`` is the batch's latch.
    """

    lock: threading.Lock = field(default_factory=threading.Lock)
    cancelled: threading.Event = field(default_factory=threading.Event)
    started: set[str] = field(default_factory=set)
    results: dict[str, dict] = field(default_factory=dict)


@dataclass
class _ToolItems:
    """The tool items one turn opened, and what became of them (R4b).

    ``opened`` holds the keys in opening order; ``attempted`` the keys whose finish was tried (it is
    recorded before the receiver is called, so a receiver that raised is never called again for
    that item); ``published`` the text and status settlement gave the calls it handled; ``fresh``
    is True while an item has opened since the last cleanup attempt.
    """

    opened: dict[str, None] = field(default_factory=dict)
    attempted: set[str] = field(default_factory=set)
    published: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    fresh: bool = False


_ATOMIC_TYPES = frozenset({str, int, float, bool, type(None)})


def _copy_arguments(value: Any) -> Any:
    """A deep copy of parsed arguments that needs no recursion, so any nesting the parser accepts
    can be copied (R10).

    ``copy.deepcopy`` recurses in Python and fails at about 500 levels, a depth ``json.loads``
    accepts and the loop ran before arguments were copied. Plain dicts and lists, which is
    everything a JSON parse yields, are copied with an explicit stack. Anything else is handed to
    ``copy.deepcopy``, so a value that is not a JSON type (a tuple, a set, an object a provider
    passes in dict arguments) copies as it always did. The copy keeps shared references and cycles,
    as ``deepcopy`` does.
    """
    memo: dict[int, Any] = {}  # the format copy.deepcopy shares, so both see what is copied
    pending: list[tuple[Any, Any]] = []

    def shell(source: Any) -> Any:
        if type(source) in _ATOMIC_TYPES:
            return source
        known = memo.get(id(source))
        if known is not None:
            return known
        if type(source) is dict:
            target: Any = {}
        elif type(source) is list:
            target = []
        else:
            return copy.deepcopy(source, memo)
        memo[id(source)] = target
        pending.append((source, target))
        return target

    root = shell(value)
    while pending:
        source, target = pending.pop()
        if type(source) is dict:
            for key, item in source.items():
                target[key if type(key) in _ATOMIC_TYPES else copy.deepcopy(key, memo)] = shell(item)
        else:
            target.extend([shell(item) for item in source])
    return root


@dataclass
class _ParsedCall:
    """One call's arguments, parsed once (seam B, R10).

    ``raw`` is the argument text as the provider streamed it, which execution keeps, never the
    repaired JSON that history stores. ``args`` is the parse and ``status`` says how far to trust it
    (``ok``, ``repaired`` or ``invalid``, see ``_parse_arguments``). ``strict`` is True when
    ``raw`` was JSON text that decodes to an object as it stands.

    ``args`` stays private: a consumer that may mutate what it is given (the parallel-safe
    predicate, the receivers of the running display and of the confirmation preview, the executor)
    gets ``arguments()``, its own deep copy (at any nesting depth, ``_copy_arguments``), so nothing
    it does can reach the call that runs.
    """

    raw: Any
    args: dict
    status: str
    strict: bool

    @classmethod
    def of(cls, raw: Any) -> "_ParsedCall":
        """Parse ``raw`` once. Any recovery warnings are logged here, once per call."""
        status: list[str] = []
        strict: list[bool] = []
        args = _parse_arguments(raw, status, strict)
        return cls(raw, args, status[0], bool(strict))

    def arguments(self) -> dict:
        """A fresh deep copy of the parsed arguments, for one consumer."""
        return _copy_arguments(self.args)


class ChatLoop:
    """Async chat loop that drives LLM agent interactions.

    Does NOT own any UI widgets.
    """

    def __init__(
        self,
        llm: AIProvider,
        registry: ToolRegistry,
        conversation: Conversation,
        config: ChatLoopConfig,
        callbacks: ChatCallbacks,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.conversation = conversation
        self.config = config
        # The skill tool reads the active skills from the conversation, and
        # offers plugin skills by the tags this loop enables.
        scope = getattr(registry, "skill_scope", None)
        if scope is not None:
            scope.loaded = lambda: conversation.snapshot.skills()
            scope.tool_tags = self._enabled_tags
        self.cb = callbacks
        self._total_tokens = 0
        # Set when run() stops with an error (stream failure, empty response,
        # reasoning-only limit, max_iterations). The CLI exits 1 on it.
        self.error: str | None = None
        # How the last turn ended; None until a turn ends, and while one runs.
        self.outcome: TurnOutcome | None = None
        # The stage the tool batch is in (R7c), read by the turn's boundary when a
        # failure crosses the batch; run() clears it on entry and after a batch.
        self._batch_stage: str | None = None
        # The running turn offers no tools (until it has run one after all).
        self._no_tools = False
        self._unsent = False
        # The conversation when the reply came whose calls wait for their results.
        self._asked = conversation.snapshot
        # The request that loads a skill, until it is known whether the skill stays.
        self._loading: int | None = None

        # The model's limits and the last reply. It looks nothing up until its owner starts it.
        self.facts = FactsSession(llm, config.model)
        self.context = ContextRuntime(
            conversation, self.facts, self._target,
            tell=lambda line: self._display(self.cb.on_system_message, line),
            stopped=self._is_cancelled,
            session_id=config.session_id, run_id=config.run_id,
        )
        # For the context tool.
        registry.read_facts = self.context.reading
        registry.read_conversation = lambda: conversation.snapshot

        # Parallel worker tasks of every batch, held until they finish. A
        # cancelled batch does not await them (no shield), so Ctrl+C never
        # waits for a long command; _reap_task drops them when they end.
        self._inflight_tasks: set[asyncio.Task] = set()

        # The repetition guard: the last call's signature and how many times
        # in a row it has occurred in this run(), in history order.
        self._last_call_sig: tuple[str, str] | None = None
        self._repeat_count = 0

        # The UI keys every tool item of this chat has used (R9c).
        self._ui_keys = _UiKeys()
        # The tool items of the current turn; run() starts it afresh.
        self._items = _ToolItems()

    def start_facts(self, active: Any) -> None:
        """Look up the limits of the model this loop talks to, on the running event loop.

        ``active`` is the config of the profile in use. Whoever starts the lookups ends them with
        ``await loop.facts.aclose()``; ``session_facts`` does both.
        """
        self.switch_facts(active)
        self.facts.start()

    def switch_facts(self, active: Any) -> None:
        """The loop's provider or model was replaced: drop what is known of the earlier one, and
        look the new one up if the lookups have been started."""
        with self.context.changing:
            self.conversation.retarget((active.provider, self.config.model))
            self.facts.switch(
                self.llm, self.config.model,
                driver=active.driver, timeout=active.request_timeout_seconds,
            )
            self.context.sync()
        self.context.changed()

    @contextlib.asynccontextmanager
    async def session_facts(self, active: Any) -> AsyncIterator[None]:
        """The whole of a session that ends with the block, see ``start_facts``. A block that
        ends by itself leaves no lookup unasked; a cancelled one ends at once."""
        try:
            self.start_facts(active)
            yield
            await self.facts.asked()
        finally:
            await self.facts.aclose()

    def _enabled_tags(self) -> frozenset | None:
        """The tool tags this loop enables now (read by the skill scope)."""
        return self.config.tool_tags

    def _reap_task(self, task: asyncio.Task) -> None:
        """Done-callback for a retained worker task.

        Retrieves the task's outcome so a late failure is never reported as
        "exception was never retrieved". It writes no history and calls no
        UI callback: a late completion belongs to its own, settled batch.
        """
        self._inflight_tasks.discard(task)
        if not task.cancelled():
            # asyncio's Task.exception(), which marks the outcome retrieved.
            # Bound first: the logging gate reads any `.exception(...)` call
            # as a possible logger call and cannot type `task`.
            retrieve_outcome = task.exception
            retrieve_outcome()

    # -- public API ----------------------------------------------------------

    @property
    def total_tokens(self) -> int:
        return self._total_tokens

    # -- events --------------------------------------------------------------

    def _request_options(self) -> dict[str, Any]:
        """The profile's caps and stop sequences for one request; an unset one is left out."""
        named = {
            "max_context_tokens": self.config.max_context_tokens,
            "max_output_tokens": self.config.max_output_tokens,
            "stop_sequences": list(self.config.stop_sequences or ()),
        }
        return {name: value for name, value in named.items() if value}

    def _target(self) -> Target:
        """The model in use, with the tools and options of a request sent now."""
        tools = [] if self._no_tools else self.registry.get_schemas(tags=self.config.tool_tags)
        return Target(self.llm, self.config.model, tools, self._request_options())

    def _correlation(self) -> dict[str, Any]:
        """The correlation envelope every event from this loop carries.

        `run_id` is present only inside an agent run: a parent CLI/TUI loop
        omits the key entirely rather than recording a null run (C11).
        """
        envelope: dict[str, Any] = {"session_id": self.config.session_id}
        if self.config.run_id is not None:
            envelope["run_id"] = self.config.run_id
        return envelope

    def _emit_tool_call(self, name, args, started, exec_result) -> None:
        """One `tool_call` event per execution that reached ExecutionPolicy.

        Called from both execution paths with the real ExecutionResult, before
        it is unwrapped — `success` is gone once it becomes a string. Metadata
        only: the argument count, never the arguments themselves.
        """
        ok = bool(exec_result.success)
        emit_event(
            "tool", "tool_call",
            name=name,
            args_len=len(str(args or "")),
            ms=int((time.perf_counter() - started) * 1000),
            ok=ok,
            err_type=None if ok else type(exec_result.error).__name__,
            **self._correlation(),
        )

    def _emit_tool_call_received(self, name, call_id, arg_chars) -> None:
        """One event per tool call as ASSEMBLED, before it is validated.

        `_emit_tool_call` fires only for calls that reached ExecutionPolicy, so
        a call rejected by the required-argument gate leaves no trace of its
        shape. Recording name, id and argument SIZE here makes a mismatched
        call obvious — three calls all named read_file with 91/781/1507
        argument chars stands out, where an aggregate count hides it.

        Metadata only: argument values and keys are caller-controlled and may
        carry secrets, so they are never recorded.
        """
        emit_event(
            "llm", "tool_call_received",
            name=name,
            call_id=call_id,
            arg_chars=arg_chars,
            **self._correlation(),
        )

    def _fail(self, end: "_TurnEnd", text: str, stage: str) -> None:
        """Decide that the turn failed with ``text``; the CLI exits 1.

        Only the decision is stored. The turn's end reports it once, and the
        outer ``finally`` publishes it (R1).
        """
        end.decided = TurnOutcome("failed", stage, text)

    def _failure_stage(self, stage: str) -> str:
        """The stage a failure belongs to: the batch's marker when set, else ``stage``."""
        return self._batch_stage if self._batch_stage is not None else stage

    def _failed_by(self, stage: str, exc: BaseException) -> TurnOutcome:
        """The ``failed`` outcome for ``exc`` raised at ``stage`` (R7a).

        Building the text is guarded: if it raises, a fixed text is used.
        """
        message = self._guarded(
            "failure message", _failure_message, stage, exc, default=_UNDESCRIBABLE_TEXT
        )
        return TurnOutcome("failed", stage, message)

    def _report_once(self, end: "_TurnEnd") -> None:
        """Report a failed turn through ``on_system_message``, once.

        Guarded with a sentinel default, because a receiver that returns gives
        None too: ``end.reported`` is True only when the call returned.
        """
        decided = end.decided
        if decided is not None and decided.status == "failed" and end.reported is None:
            delivered = self._guarded(
                "failure report", self.cb.on_system_message, decided.message, default=_UNREPORTED
            )
            end.reported = delivered is not _UNREPORTED

    def _end_turn(self, end: "_TurnEnd", thinking_open: bool, partial_reply_lost: bool) -> None:
        """The turn's end, run once from the boundary's ``finally``; it never publishes.

        It closes a thinking phase that a failure or a cancellation left open,
        through the guard so the stop cannot replace the primary failure (R7d),
        gives the appended reply's unrun calls their tool messages, finishes the
        tool items that are still open and attempts the cleanup once (R4b), announces
        a partial reply that was shown and not saved (D2), then reports a failed
        turn. Each receiver call is guarded.

        The guard does not catch an interrupt (``KeyboardInterrupt``, ``SystemExit``), and one that
        a receiver raises must not skip the steps after it (R2, R3b, R4b, R5b, D2). The steps are
        run through an ``ExitStack``: it runs every one, in order, and then raises the interrupt
        of the latest step that raised one, so with several interrupts the later one propagates
        (Codex #8, round 2). The notice runs before the report because it rewrites a failed
        decision's message, which the report delivers.
        """
        with contextlib.ExitStack() as steps:
            # An ExitStack runs its callbacks last in, first out, so they are registered in
            # reverse: the closing stop runs first and the report last.
            steps.callback(self._report_once, end)
            if partial_reply_lost:
                steps.callback(self._announce_lost_partial_reply, end)
            steps.callback(self._finish_open_items, end)
            steps.callback(self._settle_unrun_calls, end)
            if thinking_open:
                steps.callback(self._guarded, "closing thinking stop", self.cb.on_thinking_stop)

    def _announce_lost_partial_reply(self, end: "_TurnEnd") -> None:
        """Tell the user the partial reply they saw was not saved (D2), once.

        A failure's message gets the notice as its second line, or on its one line where the
        request was too long, and the turn's end reports it. A cancellation sends it as its own
        system message, guarded.
        """
        decided = end.decided
        if decided is None:
            return
        if decided.status == "failed":
            gap = " " if decided.stage == CONTEXT_OVERFLOW else "\n"
            end.decided = TurnOutcome(
                "failed", decided.stage, f"{decided.message}{gap}{_PARTIAL_REPLY_NOTICE}"
            )
        elif decided.status == "cancelled":
            self._guarded("partial reply notice", self.cb.on_system_message, _PARTIAL_REPLY_NOTICE)

    def _settle_unrun_calls(self, end: "_TurnEnd") -> None:
        """Give each call of the appended reply that never reached the batch its tool message.

        The text is the cancel text on a cancellation and the failure text on a
        failure (R3b), without the repeat note or the repaired prefix. Every
        call is a ``_ToolCall`` the loop built, so nothing here can raise.
        """
        if not end.unsettled:
            return
        cancelled = end.decided is not None and end.decided.status == "cancelled"
        text = _CANCELLED_BEFORE_RUN if cancelled else _NOT_RUN_TURN_FAILED
        self._settle([_record(tc, text, "not_run") for tc in end.unsettled])
        end.unsettled = []

    def _item_started(self, key: str, name: str, arguments: dict) -> None:
        """Open (or update) the item ``key`` for the receiver, noting it first (R4b).

        Opening a key clears its finished mark; an item opened since the last cleanup makes the
        turn's end attempt one.
        """
        items = self._items
        items.opened[key] = None
        items.attempted.discard(key)
        items.fresh = True
        self.cb.on_tool_start(key, name, arguments)

    def _item_finished(self, key: str, result: str) -> None:
        """Finish the item ``key`` for the receiver. The attempt is noted before the call, so a
        receiver that raises is not called again for the item."""
        self._items.attempted.add(key)
        self.cb.on_tool_complete(key, result)

    def _cleanup(self) -> None:
        """The activity bar's cleanup. The attempt counts whatever the receiver does."""
        self._items.fresh = False
        self.cb.on_tools_cleanup()

    def _finish_open_items(self, end: "_TurnEnd") -> None:
        """Finish every item the normal path left open, then attempt the cleanup (R4b, R5b).

        Each item gets what settlement published for its call: its recorded result with that
        result's status, ``interrupted``, or ``not_run`` with the cancel text. A call that never
        reached a batch gets ``not_run`` with the text of its tool message (the cancel text on a
        cancellation, the failure text otherwise). Nothing here awaits, and each receiver call is
        guarded, so the primary outcome stays the turn's. A turn that goes on with another request
        in place of a refused one closes the items of that one here.

        The guard does not catch an interrupt (``KeyboardInterrupt``, ``SystemExit``). One that a
        receiver raises must not strand the other items or the cleanup (R2, R4b, R5b), so the
        attempts are run through an ``ExitStack``: it runs every one, in order, and then raises the
        interrupt of the latest attempt that raised one. With several interrupts the later one
        propagates, with the earlier as its context; the turn ends ``cancelled`` either way
        (Codex #8, round 2).
        """
        items = self._items
        if end.decided is None:
            why = _NOT_RUN_REFUSED
        else:
            cancelled = end.decided.status == "cancelled"
            why = _CANCELLED_BEFORE_RUN if cancelled else _NOT_RUN_TURN_FAILED
        unrun = (why, "not_run")
        with contextlib.ExitStack() as attempts:
            # An ExitStack runs its callbacks last in, first out: the cleanup is registered first
            # so it runs last, and the items in reverse so they run in opening order.
            if items.fresh:
                attempts.callback(self._guarded, "tools cleanup", self._cleanup)
            for key in reversed(list(items.opened)):
                if key in items.attempted:
                    continue
                text, status = items.published.get(key, unrun)
                attempts.callback(
                    self._guarded, "tool item finish", self._item_finished, key,
                    _completion(text, status),
                )

    def _display(self, fn: Callable[..., None], *args: Any) -> None:
        """Call a display callback inside the tool batch.

        The marker says ``ui`` while it runs, so a raise reaches the boundary
        attributed to the UI (R7c); the marker is not restored on a raise.
        """
        resting = self._batch_stage
        self._batch_stage = "ui"
        fn(*args)
        self._batch_stage = resting

    def _guarded(
        self,
        what: str,
        fn: Callable[..., Any],
        *args: Any,
        default: Any = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> Any:
        """Return ``fn(*args)``; if it raises, log one warning and return ``default``.

        The loop's one generic guard for a collaborator whose failure the turn
        can survive. It catches ``Exception`` and a stray ``CancelledError``:
        ``fn`` is synchronous, so a task cancellation can never arrive inside
        it. ``on_error`` receives the exception, for a caller that must keep it.
        """
        try:
            return fn(*args)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - the guard: a failing collaborator is logged and replaced by its default
            llm_log.opt(exception=True).warning("{} raised; continuing without it", what)
            if on_error is not None:
                on_error(exc)
            return default

    @property
    def unsent(self) -> bool:
        """Whether a turn runs that has sent the model nothing so far. While it waits for the
        limits it can go on with another model."""
        return self._unsent and not self.context.summarizing

    def _is_cancelled(self) -> bool:
        """What the receiver says. As in ``_display``, a raise belongs to the UI wherever it is
        asked, and is never taken for a refusal of the server's."""
        resting = self._batch_stage
        self._batch_stage = "ui"
        try:
            cancelled = self.cb.is_cancelled()
        except ContextOverflow as raised:
            raise RuntimeError(str(raised)) from raised
        self._batch_stage = resting
        return cancelled

    @staticmethod
    def _outdated(wanted: Callable[[], bool], cancels: int) -> bool:
        """Whether a request is not ``wanted`` any more, or the turn's task was cancelled since.

        ``cancels`` is the task's count of then. A count alone proves nothing, since a recovered
        ``TaskGroup`` leaves one behind. During a request nothing of that kind runs in this task:
        the driver has its own.
        """
        return _cancel_count() > cancels or not wanted()

    def request_chars(self) -> int | None:
        """How long a request with the conversation as it is now is. None if the driver fails to
        count it."""
        return self._guarded(
            "Request size", lambda: self.context.target().chars(self.conversation.snapshot.view())
        )

    async def compact(self) -> Compaction:
        """Fold the conversation, between two turns. Provider retries are announced as in one."""
        notice_token = retry_notice.set(self.cb.on_system_message)
        try:
            return await self.context.compact()
        finally:
            retry_notice.reset(notice_token)

    async def run(self, *, no_tools: bool = False) -> None:
        """Main loop: call LLM, handle tools, repeat until text-only or cancel.

        Provider retries during the turn are announced as system messages.
        """
        notice_token = retry_notice.set(self.cb.on_system_message)
        self.error = None  # the TUI reuses one loop across turns
        self.outcome = None
        self._batch_stage = None
        self._no_tools = no_tools
        asked = self.conversation.snapshot
        self._loading = asked.pending if asked.pending in asked.loads else None
        self._items = _ToolItems()
        end = _TurnEnd(cancels_at_entry=_cancel_count())
        stage = "internal"  # the collaborator now active (R7c); see _failure_stage
        thinking_open = False  # a thinking phase is open until its one stop (R5a)
        propagating = False  # an exception is leaving the boundary: nothing more to deliver
        # This iteration showed content, and its reply was appended (D2): content shown whose
        # reply was not saved is announced at the turn's end.
        content_delivered = False
        reply_saved = False
        self.context.allowance = Allowance(self.config.max_iterations)
        self._unsent = True
        # What becomes of a request the server refused; it goes round again with that.
        verdict: Verdict | None = None
        try:
            try:
                iteration_n = 0
                reasoning_only = 0
                self._last_call_sig, self._repeat_count = None, 0
                while True:
                    stage = "ui"
                    if self.cb.is_cancelled():
                        end.decided = TurnOutcome("cancelled")
                        return
                    if verdict is None:
                        stage = "internal"
                        self.context.allowance.check()
                        stage = "hook"
                        if self.config.pre_iteration_hook is not None:
                            await self.config.pre_iteration_hook(self.conversation)
                        stage = "tools"
                        self.context.sync()  # a registry that fails does so here
                        stage = "ui"
                        if not thinking_open:
                            thinking_open = True  # noted first: a start that raises still gets its one stop
                            self.cb.on_thinking_start()
                        # The model may write a summary now, to make room for the request.
                        stage = "llm"
                        verdict = await self.context.requests.prepare()
                    elif verdict.next is Next.SEND:
                        # What came of the refused request is no part of what comes now.
                        if content_delivered:
                            self.cb.on_system_message(_PARTIAL_REPLY_NOTICE)
                        self._finish_open_items(end)
                        if not thinking_open:
                            thinking_open = True
                            self.cb.on_thinking_start()
                    stage = "internal"
                    if verdict.next is Next.CANCELLED:
                        end.decided = TurnOutcome("cancelled")
                        return
                    if verdict.next is Next.STOP:
                        # An expected end, and the server's text stays out of the log.
                        llm_log.warning("Chat turn refused: the request is too long for the model")
                        reason = verdict.reason
                        reason += "" if reason.endswith((".", "!", "?")) else "."
                        self._fail(
                            end, _STAGE_PREFIX[CONTEXT_OVERFLOW] + reason, CONTEXT_OVERFLOW
                        )
                        return
                    verdict = None

                    # Every field the event reads is bound BEFORE the try, so the
                    # finally can still describe an iteration that returned early.
                    iteration_n += 1
                    iter_started = time.perf_counter()
                    final_content = ""
                    final_reasoning = ""
                    normalized_tool_calls = []
                    content_delivered = False
                    reply_saved = False
                    switched = False
                    try:
                        # 1. The request: what the model is sent, and what goes with it
                        target = self.context.target()
                        llm_messages: list[Any] = self.conversation.snapshot.view()
                        revision = self.conversation.revision

                        # Log history preview
                        history_summary = []
                        for m in llm_messages:
                            # A file may hold anything as content.
                            content = str(m.get("content") or "")
                            history_summary.append(f"{m.get('role')}({len(content)})")
                        llm_log.debug("Calling LLM with history: {}", " -> ".join(history_summary))
                        if self.config.verbose:
                            for i, m in enumerate(llm_messages):
                                content = m.get("content")
                                llm_log.trace(
                                    "  Message {} [{}] content_type={} content_len={}",
                                    i,
                                    m.get("role"),
                                    type(content).__name__,
                                    len(content) if hasattr(content, "__len__") else 0,
                                )

                        # 2. Call LLM (Streaming)
                        usage_obj = None
                        # final_content / final_reasoning / normalized_tool_calls are
                        # bound above the outer try — one assignment point each.
                        # (Raw is kept for appending to history exactly as it arrived)
                        raw_tool_calls_for_history: list[dict] = []
                        assembler = _ToolCallAssembler(self._ui_keys)

                        stage = "llm"
                        admitted, reply_facts = self.facts.snapshot, None
                        wanted = self.context.wanted()
                        outdated = functools.partial(self._outdated, wanted, _cancel_count())

                        try:
                            # Bound in this coroutine: the driver may wait for the session's lookup.
                            with self.facts.bound():
                                target = await target.ready()
                                sent_chars = target.chars(llm_messages)
                                if outdated():
                                    end.decided = TurnOutcome("cancelled")
                                    return
                                async_stream = target.stream(
                                    llm_messages, wanted=wanted, sent=self.context.sent,
                                    verbose=self.config.verbose,
                                )
                                async with closing(async_stream):
                                    async for chunk in async_stream:
                                        if outdated():
                                            break
                                        if chunk.usage is not None:
                                            usage_obj = chunk.usage
                                        # A plugin's own chunk type may be older than the facts.
                                        reply_facts = getattr(chunk, "facts", None) or reply_facts

                                        if chunk.reasoning:
                                            final_reasoning += chunk.reasoning
                                            thinking_open = True  # opens a phase after a stop
                                            stage = "ui"
                                            self.cb.on_thinking_content(chunk.reasoning)

                                        if chunk.content:
                                            final_content += chunk.content
                                            stage = "ui"
                                            if thinking_open:
                                                thinking_open = False
                                                self.cb.on_thinking_stop()
                                                if outdated():  # a receiver may have ended it
                                                    break
                                            self.cb.on_assistant_content(chunk.content)
                                            content_delivered = True

                                        if chunk.tool_calls:
                                            if thinking_open:
                                                thinking_open = False
                                                stage = "ui"
                                                self.cb.on_thinking_stop()
                                            stage = "internal"
                                            for tc in chunk.tool_calls:
                                                started = assembler.add(tc)
                                                if started is not None:
                                                    if outdated():
                                                        break
                                                    stage = "ui"
                                                    self._item_started(started[0], started[1], {})
                                                    stage = "internal"

                                        if outdated():  # by a receiver: read no further
                                            break
                                        stage = "llm"  # the next chunk comes from the provider
                        except ModelSwitched:
                            # The request was not sent. It is made anew, for the other model.
                            switched = True
                            iteration_n -= 1
                            continue
                        except ContextOverflow as refusal:
                            if stage == "ui":  # a receiver raised it
                                raise
                            self._unsent = False
                            self.facts.request_ended(admitted.epoch)
                            stage = "llm"
                            verdict = await self.context.requests.refused(refusal, revision)
                            self.context.changed()
                            continue

                        self._unsent = False
                        if outdated():
                            # A server may answer after all. Nothing keeps what came.
                            end.decided = TurnOutcome("cancelled")
                            return
                        stage = "internal"

                        # Some models pack multiple parallel tool calls into one entry
                        # with concatenated JSON args (e.g. '{...}{...}{...}'). Expand
                        # these into individual tool calls before normalizing.
                        raw_tool_calls_for_history = _expand_concatenated_tool_calls(
                            assembler.calls()
                        )
                        if final_content or final_reasoning or raw_tool_calls_for_history:
                            # The stream is closed and its request slot free.
                            self.facts.request_ended(admitted.epoch)
                            self.conversation.accept_request()
                            self._skill_stays()
                        # Identity is settled after the split and before anything is
                        # recorded or run (R9a).
                        assembler.settle_ids(raw_tool_calls_for_history)
                        unattributed = assembler.refusals(raw_tool_calls_for_history)
                        ui_keys = assembler.ui_keys(raw_tool_calls_for_history)

                        # Now that streaming is done, build the normalized objects for execution
                        # Each call's arguments are parsed once, here (R10).
                        parsed_calls: dict[str, _ParsedCall] = {}
                        # What each call's event records, taken before history sanitization
                        # rewrites the arguments; the events themselves come after the reply
                        # is recorded.
                        received: list[tuple[str, str, int]] = []
                        for raw_tc in raw_tool_calls_for_history:
                            received.append((
                                raw_tc["function"]["name"],
                                raw_tc["id"],
                                len(raw_tc["function"]["arguments"]),
                            ))
                            tool_call_obj = _ToolCall(
                                id=raw_tc["id"],
                                type="function",
                                function=_FunctionCall(
                                    name=raw_tc["function"]["name"],
                                    arguments=raw_tc["function"]["arguments"]
                                ),
                            )
                            normalized_tool_calls.append(tool_call_obj)
                            parsed_calls[raw_tc["id"]] = _ParsedCall.of(raw_tc["function"]["arguments"])

                        msg_dict: dict | None = None
                        if final_content or normalized_tool_calls:
                            # A complete reply is recorded before anything that can fail
                            # (R3b): the stop, the cancel check and accounting come after.
                            # Build the assistant message dict for the conversation history.
                            # Sanitize tool call arguments: some models emit malformed JSON which
                            # gets stored in history. On the next API call, providers (e.g. Ollama)
                            # validate the history and reject requests with invalid arguments.
                            if raw_tool_calls_for_history:
                                for tc_entry in raw_tool_calls_for_history:
                                    raw_args = tc_entry["function"].get("arguments", "")
                                    if isinstance(raw_args, str):
                                        parsed_call = parsed_calls[tc_entry["id"]]
                                        if parsed_call.status == "invalid":
                                            # e.g. "null": never send it back to the
                                            # provider; the call is refused anyway.
                                            tc_entry["function"]["arguments"] = "{}"
                                        elif not parsed_call.strict:
                                            llm_log.warning(
                                                "Malformed tool arguments for '{}': "
                                                "{} chars — repairing before storing in history",
                                                tc_entry["function"].get("name", "?"),
                                                len(raw_args),
                                            )
                                            tc_entry["function"]["arguments"] = json.dumps(parsed_call.args)

                            reasoning_only = 0
                            msg_dict = {"role": "assistant", "content": final_content}
                            if raw_tool_calls_for_history:
                                msg_dict["tool_calls"] = raw_tool_calls_for_history
                            if final_reasoning:
                                msg_dict["reasoning_content"] = final_reasoning

                        if final_content or normalized_tool_calls or final_reasoning:
                            # Published with the history, before the callbacks and the tools, which
                            # may read it or fail. The record is replaced whole: nothing of an
                            # earlier reply stays in it.
                            counted = reply_facts or Usage(None, None, None, None, None)
                            with self.context.changing:
                                if msg_dict is not None:
                                    self.conversation.append(msg_dict)
                                    self._asked = self.conversation.snapshot
                                    # Hold its calls until the batch takes them: the turn's end
                                    # settles any that are left (R3b).
                                    end.unsettled = list(normalized_tool_calls)
                                    reply_saved = True
                                self.facts.record_reply(
                                    admitted.epoch, counted, admitted.reply_revision
                                )
                                self.conversation.measure(counted, sent_chars, revision)

                        # The loop's own telemetry is fallible (a sink can raise), so it comes after
                        # the complete reply is in history and its calls are held for settlement
                        # (R3b): a failing event then fails the turn, not the reply.
                        for name, call_id, arg_chars in received:
                            self._emit_tool_call_received(name, call_id, arg_chars)

                        if thinking_open:
                            # The stream ended with a phase open: close it. A raising
                            # stop is a UI failure.
                            thinking_open = False
                            stage = "ui"
                            self.cb.on_thinking_stop()
                        stage = "ui"
                        if self.cb.is_cancelled():
                            end.decided = TurnOutcome("cancelled")
                            return
                        stage = "internal"

                        # Detect empty/dropped responses (server closed cleanly but sent nothing)
                        if not final_content and not normalized_tool_calls and not final_reasoning:
                            llm_log.error(
                                "LLM returned empty response (possible connection drop). "
                                "model={}, provider={}",
                                self.config.model,
                                self.config.provider,
                            )
                            self._fail(
                                end,
                                "Error: LLM returned an empty response. Check model compatibility "
                                "or try switching chat_protocol in config.",
                                "llm",
                            )
                            return

                        # 3. Count the tokens the provider reported (D4)
                        if usage_obj is not None and _usage_is_usable(usage_obj):
                            self._total_tokens += usage_obj.get("total_tokens", 0)
                        elif usage_obj is not None:
                            llm_log.warning(
                                "Provider usage is malformed ({})", type(usage_obj).__name__
                            )
                        stage = "ui"
                        self.cb.on_token_usage(self._total_tokens)
                        stage = "internal"

                        # Content / reasoning / tool-call counts are now the `iteration`
                        # event's content_len, reasoning_len and tool_calls fields.

                        # If model thought but forgot to output content/tools, prompt it
                        if not final_content and not normalized_tool_calls and final_reasoning:
                            llm_log.debug(
                                "Model thought but provided no content or tools. Prompting for final response."
                            )
                            self.conversation.append(
                                {"role": "assistant", "content": f"<think>\n{final_reasoning}\n</think>"}
                            )
                            reasoning_only += 1
                            if reasoning_only > _MAX_REASONING_RETRIES:
                                llm_log.error(
                                    "Turn stopped: the model returned only reasoning {} times in a row",
                                    reasoning_only,
                                )
                                self._fail(
                                    end,
                                    f"Error: the model returned only reasoning {reasoning_only} "
                                    "times in a row; stopped.",
                                    "llm",
                                )
                                return
                            self.conversation.note(
                                "Please provide your final response or tool call based on your reasoning above."
                            )
                            continue

                        # 4. Handle tool execution
                        if normalized_tool_calls:
                            # The batch settles every call it takes, however it ends.
                            end.unsettled = []
                            # We use the existing unified execution path
                            escalated = await self._execute_tool_calls(
                                normalized_tool_calls, unattributed, ui_keys, parsed_calls
                            )
                            self._batch_stage = None
                            if self.conversation.revision != revision:
                                # Cleared since: what goes on belongs to nothing.
                                end.decided = TurnOutcome("cancelled")
                                return
                            if escalated:
                                stage = "ui"
                                self.cb.on_system_message(
                                    "⚠ Escalation requested. Activity stopped; waiting for user prompt."
                                )
                                end.decided = TurnOutcome("escalated")
                                return
                            self._no_tools = False
                            continue

                        # Text-only response — loop finished
                        end.decided = TurnOutcome("completed")
                        return
                    finally:
                        # The lambda closes over fresh names, never over final_content:
                        # a closure cell would defeat CPython's in-place `+=` on the
                        # stream's hot path and make a long reply quadratic.
                        content_len, reasoning_len = len(final_content), len(final_reasoning)
                        tool_call_count = len(normalized_tool_calls)
                        elapsed_ms = int((time.perf_counter() - iter_started) * 1000)
                        # Guarded: a failing event must not replace the turn's outcome.
                        if not switched:
                            self._guarded(
                                "iteration event",
                                lambda: emit_event(
                                    "llm", "iteration",
                                    n=iteration_n,
                                    model=self.config.model,
                                    content_len=content_len,
                                    reasoning_len=reasoning_len,
                                    tool_calls=tool_call_count,
                                    hist_tokens=self._total_tokens,
                                    ms=elapsed_ms,
                                    **self._correlation(),
                                ),
                            )
            except asyncio.CancelledError as exc:
                failed_stage = self._failure_stage(stage)
                if _cancel_requested():
                    # A task cancellation: the turn did not finish, and it propagates.
                    llm_log.info("Chat turn cancelled (stage={})", failed_stage)
                    end.decided = TurnOutcome("cancelled")
                    propagating = True
                    raise
                # Nothing cancelled the task: a tool or library raised it, and the
                # turn fails like any other.
                llm_log.opt(exception=True).error(
                    "Chat turn raised a stray cancellation (stage={})", failed_stage
                )
                end.decided = self._failed_by(failed_stage, exc)
            except OutOfCalls:
                cap = self.context.allowance.limit
                if self.config.run_id is None:
                    remedy = (
                        "Send a message to continue, or raise [app] max_iterations "
                        "(0 = unlimited)."
                    )
                else:
                    remedy = (
                        "Raise max_iterations in .ayder/agents/<name>.md "
                        "(0 = unlimited) to allow more."
                    )
                llm_log.error("Turn stopped after {} LLM calls (max_iterations)", cap)
                self._fail(
                    end,
                    f"Error: stopped after {cap} LLM calls (max_iterations = {cap}). {remedy}",
                    "limit",
                )
            except Exception as exc:  # noqa: BLE001 - the turn's boundary: any failure becomes the turn's failed outcome, never an escape
                failed_stage = self._failure_stage(stage)
                llm_log.opt(exception=True).error("Chat turn raised (stage={})", failed_stage)
                end.decided = self._failed_by(failed_stage, exc)
            except BaseException:
                # KeyboardInterrupt, SystemExit and GeneratorExit end the turn cancelled
                # and propagate.
                end.decided = TurnOutcome("cancelled")
                propagating = True
                raise
            finally:
                if end.decided is None:
                    end.decided = TurnOutcome(
                        "failed", "internal", _NO_OUTCOME_TEXT
                    )
                self._end_turn(end, thinking_open, content_delivered and not reply_saved)
                end.finished = True
                if not propagating and _cancel_count() > end.cancels_at_entry:
                    # A cancellation may have been requested while the turn ended (a
                    # receiver that cancels the task, or the first SIGINT under
                    # asyncio.run), including one that came with the cooperative flag and
                    # decided `cancelled` (Codex #5). The turn's end awaits nothing, so it
                    # is delivered here, inside run(): the outer finally then publishes
                    # `cancelled`. When nothing is pending the await returns and the
                    # decision stands. An exception already propagating needs none.
                    end.finished = False
                    await asyncio.sleep(0)
                    end.finished = True
        finally:
            # Publish once, whatever happened; nothing assigns the outcome earlier.
            self.outcome = end.final()
            self.error = self.outcome.message
            if self.conversation.snapshot.follows(asked):  # else the request is another turn's
                self.conversation.close_request()
                self._skill_stays()
            self._no_tools = self._unsent = False
            retry_notice.reset(notice_token)

    # -- Tool execution ------------------------------------------------------

    async def _execute_tool_calls(
        self,
        tool_calls: List[_ToolCall],
        unattributed: frozenset[str] | set[str] = frozenset(),
        ui_keys: dict[str, str] | None = None,
        parsed: dict[str, _ParsedCall] | None = None,
    ) -> bool:
        """Run a batch in emission order; parallelize safe auto-approved runs.

        A call in ``unattributed`` lost part of its arguments to fragments the stream could not
        attribute (R9b): it is refused, not run. ``ui_keys`` maps each call's id to the key its
        item is shown under (R9c); called without it, the batch uses the call ids. ``parsed`` maps
        each call's id to its arguments, parsed once (R10); called without it, the batch parses
        each call itself.

        Every call gets exactly one tool message, however the batch ends. The
        ``finally`` settles them all at once: also when Ctrl+C cancelled the
        turn task or a callback raised, with what the batch recorded so far,
        and then the exception propagates unchanged.
        """
        batch = _ToolBatch()
        # What the harness says before and after the result of a call.
        remarks: dict[int, tuple[str, str]] = {}
        custom_instructions = None
        escalated = False
        revision = self.conversation.revision
        supplied: SuppliedSummary | None = None
        tool_results_map: dict[str, Any] = {}

        def _key(call_id: str) -> str:
            """The key a call's item is shown under (R9c)."""
            return ui_keys.get(call_id, call_id) if ui_keys else call_id

        self._batch_stage = "tools"  # preparing the calls
        try:
            runnable: list[_ToolCall] = []
            confirm_ids: set[str] = set()
            safe_ids: set[str] = set()
            repaired_ids: set[str] = set()
            # Keyed by the call object, so calls that share an id (a direct caller's) keep their own.
            parsed_by_call: dict[int, _ParsedCall] = {}
            for tc in tool_calls:
                known = parsed.get(tc.id) if parsed else None
                parsed_by_call[id(tc)] = known if known is not None else _ParsedCall.of(tc.function.arguments)

            for tc in tool_calls:
                if not tc.function.name or tc.function.name == "unknown":
                    rd = _record(
                        tc,
                        "Error: tool name is empty or unknown. You must specify a valid function name.",
                        "error",
                    )
                    rd["name"] = "unknown"
                    tool_results_map[tc.id] = rd
                    self._display(self._item_started, _key(tc.id), "unknown", {})
                    self._display(self._item_finished, _key(tc.id), _completion(rd["result"], "error"))
                    continue

                if tc.id in unattributed:
                    tool_results_map[tc.id] = _record(tc, _UNATTRIBUTED_CALL, "error")
                    self._display(self._item_started, _key(tc.id), tc.function.name, {})
                    self._display(self._item_finished, _key(tc.id), _completion(_UNATTRIBUTED_CALL, "error"))
                    continue

                # Validate that arguments parsed correctly — some providers
                # (e.g. DeepSeek) send empty/malformed arguments in the native
                # tool call while putting the real content in reasoning.
                parsed_call = parsed_by_call[id(tc)]
                args, arg_status = parsed_call.args, parsed_call.status
                from ayder_cli.tools.registry import ungiven_tool_error

                refusal = _argument_refusal(tc.function.name, arg_status, args)
                if refusal is None:
                    refusal = ungiven_tool_error(self.registry, tc.function.name)
                if refusal is not None:
                    tool_results_map[tc.id] = _record(tc, refusal, "error")
                    self._display(
                        self._item_started, _key(tc.id), tc.function.name, parsed_call.arguments()
                    )
                    self._display(self._item_finished, _key(tc.id), _completion(refusal, "error"))
                    continue
                if arg_status == "repaired":
                    repaired_ids.add(tc.id)
                missing = _check_required_args(tc.function.name, args)
                if missing:
                    err_msg = (
                        f"Error: tool call '{tc.function.name}' has missing required "
                        f"arguments: {', '.join(missing)}. "
                        f"{_allowed_values(tc.function.name, missing)}"
                        f"Raw arguments received: {_bounded_echo(tc.function.arguments)}. "
                        f"You must provide all required arguments in the function call."
                    )
                    tool_results_map[tc.id] = _record(tc, err_msg, "error")
                    self._display(
                        self._item_started, _key(tc.id), tc.function.name, parsed_call.arguments()
                    )
                    self._display(self._item_finished, _key(tc.id), _completion(err_msg, "error"))
                    tool_log.warning(
                        "Tool '{}' called with missing args {} ({} chars raw, keys={})",
                        tc.function.name,
                        missing,
                        len(tc.function.arguments),
                        [k[:40] for k in sorted(args)][:20],
                    )
                    continue

                runnable.append(tc)
                if self._tool_needs_confirmation(tc.function.name, parsed_call.arguments()):
                    confirm_ids.add(tc.id)
                if self._guarded(
                    "parallel_safe predicate", is_parallel_safe, tc.function.name,
                    parsed_call.arguments(), default=False,
                ):
                    safe_ids.add(tc.id)

            # Show non-empty tools as running
            for tc in tool_calls:
                if tc.id in tool_results_map:
                    continue
                self._display(
                    self._item_started, _key(tc.id), tc.function.name,
                    parsed_by_call[id(tc)].arguments(),
                )

            self._batch_stage = "internal"

            async def _worker(tc_obj):
                return tc_obj, await self._run_call(
                    tc_obj, batch, own_task=True, parsed=parsed_by_call[id(tc_obj)]
                )

            # Calls take effect in emission order: a run of parallel-safe,
            # auto-approved calls runs concurrently; every other call runs
            # alone, after confirmation if it needs one.
            for kind, segment in _plan_tool_segments(runnable, confirm_ids, safe_ids):
                if kind == "parallel":
                    async with self._around(segment):
                        tasks = [asyncio.create_task(_worker(tc)) for tc in segment]
                        for worker_task in tasks:
                            self._inflight_tasks.add(worker_task)
                            worker_task.add_done_callback(self._reap_task)

                        for completed_task in asyncio.as_completed(tasks):
                            tc, rd = await completed_task
                            tool_results_map[tc.id] = rd

                            # The worker already truncated rd["result"] (the single source
                            # of truth), so the UI notification, the batch record and the
                            # later history append read the same bounded form. See
                            # opus47.md finding #1.
                            if isinstance(rd, dict):
                                tid = rd["tool_call_id"]
                                result = str(rd["result"])
                                self._display(
                                    self._item_finished, _key(tid), _completion(result, rd.get("status"))
                                )
                            else:
                                self._display(
                                    self._item_finished, _key(tc.id), _completion(f"Error: {rd}", "error")
                                )
                    continue

                tc = segment[0]
                name = tc.function.name
                args = parsed_by_call[id(tc)].arguments()

                self._batch_stage = "confirmation"
                confirm = await self.cb.request_confirmation(name, args)
                self._batch_stage = "internal"

                if confirm is not None and getattr(confirm, "action", None) == "approve":
                    # The same cancel-gated worker as the parallel path.
                    async with self._around(segment):
                        rd = await self._run_call(
                            tc, batch, own_task=False, parsed=parsed_by_call[id(tc)]
                        )
                    result = str(rd["result"])
                    tool_results_map[tc.id] = rd

                    # Notify UI
                    self._display(
                        self._item_finished, _key(tc.id), _completion(result, rd.get("status"))
                    )

                elif confirm is not None and getattr(confirm, "action", None) == "instruct":
                    # User provided instructions instead of approval
                    custom_instructions = getattr(confirm, "instructions", None)
                    denied_msg = "Tool call skipped by user instruction."
                    tool_results_map[tc.id] = _record(tc, denied_msg, "denied")
                    self._display(self._item_finished, _key(tc.id), _completion(denied_msg, "denied"))
                    break  # No later call runs once the user redirects the turn
                else:
                    # User denied tool — still must add a result so the LLM sees
                    # a valid tool_call → tool_result sequence (required by API)
                    denied_msg = "Tool call denied by user."
                    tool_results_map[tc.id] = _record(tc, denied_msg, "denied")
                    self._display(self._item_finished, _key(tc.id), _completion(denied_msg, "denied"))

            # Ensure every tool_call has a result (API requires it)
            for tc in tool_calls:
                if tc.id not in tool_results_map:
                    skipped_msg = "Tool call skipped."
                    tool_results_map[tc.id] = _record(tc, skipped_msg, "skipped")
                    self._display(self._item_finished, _key(tc.id), _completion(skipped_msg, "skipped"))

            # Look at the results in the order of the calls
            for tc in tool_calls:
                rd_result: dict[str, Any] | None = tool_results_map.get(tc.id)
                if rd_result is None:
                    continue

                note = self._repeat_note(tc, parsed_by_call[id(tc)])
                remarks[id(tc)] = (_REPAIRED_PREFIX if tc.id in repaired_ids else "", note)
                if isinstance(rd_result, dict):
                    name = rd_result["name"]
                    result = str(rd_result["result"])

                    # Length only: `result` is tool-result content and may itself
                    # echo caller-supplied arguments (e.g. a missing-required-arg
                    # error message), so it must never reach a log verbatim --
                    # not even truncated ("truncation is not redaction").
                    tool_log.trace("Appending Tool Result [{}] to history: {} chars", name, len(result))

                    escalated = escalated or _is_escalation_result(result)
                    supplied = rd_result.get("supplied") or supplied
                else:
                    # rd_result is BaseException (includes Exception)
                    err_name = tc.function.name
                    error_msg = f"Error: {rd_result}"
                    tool_log.trace(
                        "Appending Tool Error [{}] to history: {} chars", err_name, len(error_msg)
                    )
                    tool_results_map[tc.id] = _record(tc, error_msg, "error", Outcome.UNKNOWN)
        finally:
            self._settle_tool_batch(tool_calls, batch, tool_results_map, _key, remarks)

        if self.conversation.revision == revision:
            if supplied is not None and not self.cb.is_cancelled():
                self._supply(supplied)
            if custom_instructions:
                # The turn goes on for the same request.
                self.conversation.note(custom_instructions)
        self._display(self._cleanup)
        return escalated

    async def _run_call(
        self, tc, batch: "_ToolBatch", *, own_task: bool, parsed: _ParsedCall | None = None
    ) -> dict:
        """Run one call and return its result dict, however it ends.

        A call that raises becomes its result. The worker records its own
        failure, bounded, under the batch lock; this publishes one only when
        the worker did not, so the collector, the confirmed path and
        settlement all read the same dict. ``own_task`` is True for a worker
        task of a parallel segment: it converts every ``CancelledError``. On
        the confirmed path the caller's own task runs this, so a task
        cancellation re-raises and only a stray ``CancelledError`` (a tool or
        library raised it) is converted.
        """
        failure: BaseException
        try:
            return await self._exec_tool_async(tc, batch, parsed)
        except asyncio.CancelledError as cancelled:
            if not own_task and _cancel_requested():
                raise
            tool_log.warning("Tool execution cancelled: {}", tc.function.name)
            failure = cancelled
        except Exception as e:  # noqa: BLE001 - tool boundary: a raising tool becomes that call's result so the batch still completes
            tool_log.opt(exception=True).warning(
                "Tool execution failed for '{}'", tc.function.name
            )
            failure = e
        name = tc.function.name
        with batch.lock:
            recorded = batch.results.get(tc.id)
            if recorded is None:
                recorded = _record(tc, _failure_text(name, failure), "error", Outcome.UNKNOWN)
                batch.results[tc.id] = recorded
        return recorded

    async def _exec_tool_async(
        self, tc, batch: "_ToolBatch | None" = None, parsed: _ParsedCall | None = None
    ) -> dict:
        """Execute a single tool call through the shared execution policy path.

        The worker thread owns the call's lifecycle, so it survives the
        cancellation of the coroutine awaiting it:

        1. Under ``batch.lock`` it refuses to start once the batch is cancelled
           (its own latch, or the callbacks' flag at that moment), else it
           records the call as started. The latch belongs to the batch, so a
           later turn's fresh cancel event cannot revive a cancelled batch.
        2. It runs ``ExecutionPolicy.execute_with_registry`` outside the lock.
        3. It records the result in the batch, as a whole and as the UI shows it,
           then emits the ``tool_call`` event. A late completion therefore never
           writes history or reaches the UI; the batch's settlement reads the record.
        """
        name = tc.function.name
        # The executor's own deep copy of the validated arguments; called directly, it parses them.
        args = (parsed if parsed is not None else _ParsedCall.of(tc.function.arguments)).arguments()
        state = batch if batch is not None else _ToolBatch()

        def run() -> dict:
            finish_tool = None
            settled = False  # True once no exception can leave the worker any more
            reached = False  # True once the call is handed to the policy
            started = 0.0
            try:
                with state.lock:
                    if state.cancelled.is_set() or self.cb.is_cancelled() is True:
                        settled = True
                        return _record(tc, _CANCELLED_BEFORE_RUN, "not_run")
                    state.started.add(tc.id)
                    if self.config.track_tool is not None:
                        finish_tool = self.config.track_tool()
                reached = True
                started = time.perf_counter()
                read_grants = self.config.agent_permissions
                if read_grants is None:
                    policy = ExecutionPolicy(self.config.permissions)
                else:
                    policy = ExecutionPolicy(set(read_grants()), agent=True)
                exec_result = policy.execute_with_registry(
                    ToolRequest(name, args),
                    self.registry,
                    pre_approved=read_grants is None,
                )
                if read_grants is not None and self.config.record_denial is not None:
                    error = exec_result.error
                    if isinstance(error, PermissionDeniedError):
                        self.config.record_denial(name, error.required_permission)
                settled = True
            finally:
                if finish_tool is not None:
                    finish_tool()
                if not settled:
                    # The start check or the policy call raised (e.g. a
                    # middleware's PermissionError). Record the terminal
                    # outcome here, in the worker, so it is not lost if the
                    # waiter is cancelled; the exception still propagates
                    # unchanged to the waiter. Only a call that reached the
                    # policy emits its completion event.
                    raised = sys.exc_info()[1]
                    outcome = _outcome(raised, Outcome.UNKNOWN) if reached else Outcome.SKIPPED
                    failure = _record(tc, _failure_text(name, raised), "error", outcome)
                    with state.lock:
                        state.results[tc.id] = failure
                    if reached:
                        failed = ExecutionResult(success=False, error=raised)
                        self._emit_tool_call(name, args, started, failed)
            full = _unwrap_exec_result(exec_result)
            rd = _record(
                tc, _truncate_for_tool(name, full), _result_status(exec_result),
                _outcome(getattr(exec_result, "error", None), Outcome.RAN),
            )
            rd["full"] = full
            if isinstance(given := getattr(exec_result, "result", None), SuppliedSummary):
                rd["supplied"] = given
            with state.lock:
                state.results[tc.id] = rd
            self._emit_tool_call(name, args, started, exec_result)
            return rd

        return await asyncio.to_thread(run)

    def _around(self, calls: List[_ToolCall]) -> contextlib.AbstractAsyncContextManager[None]:
        """What the registry wants around the first of these calls. The turn's own task enters it:
        a cancelled turn leaves the worker of a call behind, but never this."""
        around = getattr(self.registry, "around", {}).get(calls[0].function.name)
        return around(self.context.wanted()) if around else contextlib.nullcontext()

    def _settle_tool_batch(
        self,
        tool_calls: List[_ToolCall],
        batch: "_ToolBatch",
        tool_results_map: dict[str, Any],
        key_of: Callable[[str], str],
        remarks: Mapping[int, tuple[str, str]],
    ) -> None:
        """Settle every call of the batch, once it is over.

        Runs in ``_execute_tool_calls``'s ``finally``. It first latches the
        batch as cancelled, so no queued worker starts afterwards, and takes
        its snapshot of started calls and recorded results under the lock.
        Each call then gets, in call order: its collected or recorded result;
        the interrupted notice if a worker had started it; or the cancelled
        notice. No item is finished here: each call's text and status are
        published to the turn's item tracker, and the turn's end finishes
        the items that are still open (R4b).
        """
        with batch.lock:
            batch.cancelled.set()
            started = set(batch.started)
            recorded = dict(batch.results)
        records = []
        for tc in tool_calls:
            rd = tool_results_map.get(tc.id, recorded.get(tc.id))
            if rd is None and tc.id in started:
                rd = _record(tc, _INTERRUPTED_WHILE_RUNNING, "interrupted", Outcome.UNKNOWN)
            elif rd is None:
                rd = _record(tc, _CANCELLED_BEFORE_RUN, "not_run")
            records.append(rd)
            self._items.published[key_of(tc.id)] = (str(rd["result"]), rd["status"])
        self._settle(records, [remarks.get(id(tc), ("", "")) for tc in tool_calls])

    def _settle(
        self, records: list[dict[str, Any]], remarks: list[tuple[str, str]] | None = None
    ) -> None:
        """Give every call of the last reply its tool message, in the order of the calls. The
        budget says which results fit; without figures each goes in as the UI shows it. Nothing
        is stored when the conversation was cleared since."""
        if not self.conversation.snapshot.follows(self._asked):
            return
        batch: list[ToolResult] = []
        bounded: dict[ToolResult, str] = {}
        for rd, (before, after) in zip(records, remarks or [("", "")] * len(records)):
            result, name = str(rd.get("full", rd["result"])), rd["name"]
            load = loaded_text(result) if name == "skill" else None
            if load is not None:
                load = replace(load, start=len(before), end=len(before) + load.end)
            call = ToolResult(
                rd["tool_call_id"], name, before + result + after, rd["outcome"], load,
                tuple(unloaded_names(result)) if name == "skill" else (),
            )
            batch.append(call)
            bounded[call] = before + str(rd["result"]) + after
        self.context.sync()
        revision = self.conversation.revision
        settled = settle(self.context.budget, batch, bounded.__getitem__)
        if self.conversation.revision == revision and any(s.loaded or s.unloaded for s in settled):
            self.config.skills_changed()
        for call, outcome in zip(batch, settled):
            if outcome.withheld:
                what = "" if call.load else f"The model did not get the result of {call.name}. "
                self._guarded(
                    "withheld result notice", self.cb.on_system_message, what + outcome.content
                )

    def _skill_stays(self) -> None:
        """Tell once that the skill in the turn's request stays: the server accepted the request,
        or the turn is over and the skill is still active."""
        index, self._loading = self._loading, None
        if index is not None and any(s.index == index for s in self.conversation.snapshot.skills()):
            self.config.skills_changed()

    def _supply(self, given: SuppliedSummary) -> None:
        """Put the summary the model handed in in place, now that every call of its batch has its
        result."""
        snapshot_conversation_for_clear(
            self.registry.project_ctx, self.conversation.snapshot.messages()
        )
        self.context.sync()
        self.context.compactor.supply(given.summary, given.keep)

    # -- Helpers -------------------------------------------------------------

    def _repeat_note(self, tc: _ToolCall, parsed: _ParsedCall | None = None) -> str:
        """Count ``tc`` in the run's call sequence; the note from its 3rd repeat on.

        Polling a status legitimately repeats a call, so the note never blocks
        it and only asks the model to check whether the result changed.
        """
        name = tc.function.name
        args = parsed.args if parsed is not None else _parse_arguments(tc.function.arguments)
        canonical = canonicalize_arguments(name, args)
        sig = (name, json.dumps(canonical, sort_keys=True, default=str))
        if sig == self._last_call_sig:
            self._repeat_count += 1
        else:
            self._last_call_sig, self._repeat_count = sig, 1
        if self._repeat_count < _REPEAT_NOTE_AT:
            return ""
        return (
            f"\n[harness] identical call repeated {self._repeat_count} times in a row; "
            "if the result did not change, change approach or ask the user."
        )

    def _tool_needs_confirmation(
        self, tool_name: str, arguments: dict | None = None
    ) -> bool:
        """Delegate to shared ExecutionPolicy — same check for CLI and TUI."""
        if self.config.agent_permissions is not None:
            return False
        policy = ExecutionPolicy(self.config.permissions)
        return policy.get_confirmation_requirement(
            tool_name, arguments=arguments
        ).requires_confirmation


def _plan_tool_segments(
    calls: List[_ToolCall], confirm_ids: set[str], safe_ids: set[str]
) -> list[tuple[str, List[_ToolCall]]]:
    """Cut a batch into ordered segments.

    A run of consecutive calls that are parallel-safe and auto-approved is one
    "parallel" segment. Every other call is a segment of its own: "confirm"
    if it needs confirmation, else a one-call "parallel" segment.
    """
    segments: list[tuple[str, List[_ToolCall]]] = []
    for tc in calls:
        if tc.id in confirm_ids:
            segments.append(("confirm", [tc]))
        elif (
            tc.id in safe_ids
            and segments
            and segments[-1][0] == "parallel"
            and segments[-1][1][-1].id in safe_ids
        ):
            segments[-1][1].append(tc)
        else:
            segments.append(("parallel", [tc]))
    return segments


def _argument_refusal(tool_name: str, status: str, args: dict) -> str | None:
    """The tool result for a call that must not run, or None if it may run.

    Non-object arguments never run (F11). Arguments repaired after being cut
    off run only for a tool registered explicitly as read-only (``"r"``):
    unknown, MCP and plugin tools are not assumed safe (F2).
    """
    if status == "invalid":
        return (
            f"Error: arguments for '{tool_name}' must be a JSON object. "
            "Nothing was executed."
        )
    if status == "repaired":
        from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

        definition = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
        refuse = definition.refuse_repaired if definition else None
        if TOOL_PERMISSIONS.get(tool_name) == "r" and not (refuse and refuse(args)):
            return None
        return (
            f"Error: the arguments for '{tool_name}' were cut off (likely the "
            "output token limit), so nothing was executed. Resend the call, "
            "splitting large content across several smaller calls."
        )
    return None


def _bounded_echo(arguments) -> str:
    """The repr of a refused call's arguments, cut to ``_ECHO_MAX_CHARS``."""
    echo = repr(arguments)
    if len(echo) <= _ECHO_MAX_CHARS:
        return echo
    return f"{echo[:_ECHO_MAX_CHARS]}… ({len(echo)} chars)"


def _allowed_values(tool_name: str, missing: list[str]) -> str:
    """'Allowed values for <arg>: ...' for each missing argument whose schema has an enum.

    Generic over every registered definition, MCP schemas included, so the list
    is cut to ``_ECHO_MAX_CHARS`` like the argument echo. Returns "" or text
    ending in a space.
    """
    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

    tool_def = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    props = (tool_def.parameters or {}).get("properties") if tool_def else None
    if not isinstance(props, dict):
        return ""
    hints = []
    for name in missing:
        spec = props.get(name)
        enum = spec.get("enum") if isinstance(spec, dict) else None
        if not isinstance(enum, list) or not enum:
            continue
        values = ", ".join(json.dumps(v) for v in enum)
        if len(values) > _ECHO_MAX_CHARS:
            values = f"{values[:_ECHO_MAX_CHARS]}… ({len(enum)} values)"
        hints.append(f"Allowed values for {name}: {values}. ")
    return "".join(hints)


def _truncate_for_tool(tool_name: str, content: str) -> str:
    """Truncate a tool result, honoring the per-tool ``max_result_chars`` override.

    Tools that paginate internally (e.g. ``read_file``) declare
    ``max_result_chars=0`` to opt out of the loop's generic head+tail
    truncation, which would otherwise silently corrupt their bounded
    output. ``None`` means "use the loop's default".
    """
    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

    tool_def = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    override = tool_def.max_result_chars if tool_def else None
    if override is None:
        return truncate_tool_result(content)
    return truncate_tool_result(content, max_chars=override)


def _usage_is_usable(usage: object) -> bool:
    """Whether provider usage can be counted: a mapping whose ``total_tokens``, when present, is a
    non-negative ``int`` (a ``bool`` does not count). A mapping without it counts as 0."""
    if not isinstance(usage, Mapping):
        return False
    total = usage.get("total_tokens", 0)
    return isinstance(total, int) and not isinstance(total, bool) and total >= 0


def _cancel_count() -> int:
    """How many times the current task has been asked to cancel (``Task.cancel()``)."""
    task = asyncio.current_task()
    return 0 if task is None else task.cancelling()


def _cancel_requested() -> bool:
    """Whether the current task has been asked to cancel (``Task.cancel()``).

    A ``CancelledError`` that arrives while this is False was raised by a tool
    or a library, not by a cancellation of the task: it is that call's failure.
    """
    return _cancel_count() > 0


def _completion(text: str, status: str | None) -> str:
    """What ``on_tool_complete`` receives: the text with its status when the loop knows one (R4a).

    History keeps the plain text. A result with no known status stays a plain ``str``, so a
    receiver's own text rule still applies to it.
    """
    return ToolResultText(text, status) if status else text


_NOT_EXECUTED = {"denied": Outcome.DENIED, "error": Outcome.INVALID}


def _record(
    tc: _ToolCall, result: str, status: str | None, outcome: Outcome | None = None
) -> dict[str, Any]:
    """What became of a call. Without an ``outcome`` it did not run, and ``status`` says why."""
    return {
        "tool_call_id": tc.id,
        "name": tc.function.name,
        "result": result,
        "status": status,
        "outcome": outcome or _NOT_EXECUTED.get(status or "", Outcome.SKIPPED),
    }


def _outcome(error: Any, otherwise: Outcome) -> Outcome:
    """What is known of a call that came back with this error, if any."""
    if isinstance(error, (PermissionDeniedError, PermissionError)):
        return Outcome.DENIED
    if isinstance(error, ValidationError) or getattr(error, "category", None) == "validation":
        return Outcome.INVALID
    return otherwise


def _result_status(exec_result: Any) -> str | None:
    """The status of an executed call: ``error`` for a failed execution, ``ok`` for a
    ``ToolSuccess``, and None for a plain string (the agent tool's handler, some plugins)."""
    if not hasattr(exec_result, "success"):  # a test double may return a bare string
        return None
    if not exec_result.success:
        return "error"
    return "ok" if isinstance(exec_result.result, ToolSuccess) else None


def _failure_text(tool_name: str, exc: BaseException | None) -> str:
    """The bounded result text of a call that raised instead of returning.

    A ``CancelledError`` reads ``Error: Tool execution cancelled`` (its own
    text is empty); any other exception reads ``Error: <exception>``.
    """
    if isinstance(exc, asyncio.CancelledError):
        return _truncate_for_tool(tool_name, "Error: Tool execution cancelled")
    return _truncate_for_tool(tool_name, f"Error: {exc}")


def _parse_arguments(
    arguments, status: list[str] | None = None, strict: list[bool] | None = None
) -> dict:
    """Safely parse tool call arguments (str or dict) to a dict.

    When the LLM hits its output token limit, the streamed JSON may be
    truncated (e.g. ``{"file_path": "foo", "content": "abc...``).
    We attempt ``json.loads`` first; on failure we try to repair the
    truncated JSON by closing open strings/braces before giving up.

    When ``status`` is given, the parse status is appended to it:

    - ``"ok"``: a dict; empty or whitespace text (providers send ``""`` for a
      call with no arguments); JSON text that decodes to an object; a complete
      leading object recovered with ``raw_decode`` (``'{...}{...}'``); or
      unrecoverable text, which yields ``{}``.
    - ``"repaired"``: the text was cut off, typically at the output token
      limit, and ``_repair_truncated_json`` closed it. The values may be
      partial, so only explicitly read-only tools may run on them.
    - ``"invalid"``: any value that is not an object, whether a raw non-text
      value (``None``, a list, a number) or JSON text that decodes to one
      (``"null"``, ``"[]"``, ``"1"``). The call must not run.

    When ``strict`` is given, True is appended if the text was JSON that decodes
    to an object as it stands. Non-object values yield ``{}``.
    """
    def _done(args: dict, outcome: str) -> dict:
        if status is not None:
            status.append(outcome)
        return args

    if isinstance(arguments, dict):
        return _done(arguments, "ok")
    if not isinstance(arguments, str):
        return _done({}, "invalid")
    if not arguments.strip():
        return _done({}, "ok")
    try:
        decoded = json.loads(arguments)
    except (json.JSONDecodeError, ValueError):
        tool_log.warning("Tool arguments JSON parse failed ({} chars)", len(arguments))
        # Try extracting just the first JSON object (handles concatenated
        # JSON like '{...}{...}' that slipped past expansion).
        try:
            obj, _ = json.JSONDecoder().raw_decode(arguments.strip())
            if isinstance(obj, dict):
                tool_log.warning("Recovered tool arguments via raw_decode")
                return _done(obj, "ok")
        except (json.JSONDecodeError, ValueError):
            pass
        repaired = _repair_truncated_json(arguments)
        if repaired is not None:
            tool_log.warning("Recovered tool arguments via truncated JSON repair")
            return _done(repaired, "repaired")
        tool_log.warning("Could not recover tool arguments — using empty dict")
        return _done({}, "ok")
    if isinstance(decoded, dict):
        if strict is not None:
            strict.append(True)
        return _done(decoded, "ok")
    return _done({}, "invalid")


def _repair_truncated_json(raw: str) -> dict | None:
    """Best-effort repair of a truncated JSON object.

    Handles the common case where the model's output was cut off mid-value,
    e.g. ``{"file_path": "x.py", "operation": "write", "content": "hel``
    We try progressively trimming from the end and closing brackets.
    """
    if not raw or not raw.lstrip().startswith("{"):
        return None

    # Try closing increasingly shorter prefixes
    for trim in range(0, min(len(raw), 200), 1):
        candidate = raw if trim == 0 else raw[:-trim]
        # Try closing with various suffixes
        for suffix in ['"}', '"}]}', '"}}', '}', ']}', '"]:}', '"}']:
            try:
                result = json.loads(candidate + suffix)
                if isinstance(result, dict):
                    return result
            except (json.JSONDecodeError, ValueError):
                continue  # Expected: trying multiple repair suffixes
    return None


def _check_required_args(tool_name: str, parsed_args: dict) -> list[str]:
    """Return list of missing or empty required arguments for a tool.

    A declared parameter alias satisfies its canonical argument. Aliases are
    resolved by ``normalize_arguments`` during execution, so a gate that read
    only the raw schema would reject a call the tool handles correctly - e.g.
    ``read_file {"path": "."}``, which declares ``("path", "file_path")``.

    Precedence mirrors ``normalize_arguments``: when the canonical key is
    present it wins, and aliases are consulted in declaration order.
    """
    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME
    from ayder_cli.tools.normalization import canonicalize_arguments

    tool_def = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    if not tool_def or not tool_def.parameters:
        return []
    required = tool_def.parameters.get("required", [])
    if not isinstance(parsed_args, dict):
        return list(required)
    # The same canonicalizer the execution policy runs, so aliases and
    # coercions resolve identically in this gate and in the policy.
    canonical = canonicalize_arguments(tool_name, parsed_args)

    # Check both missing keys and empty-string values
    missing = []
    for r in required:
        val = canonical.get(r)
        if val is None or (isinstance(val, str) and not val.strip()):
            missing.append(r)
    return missing


def _unwrap_exec_result(exec_result) -> str:
    """Unwrap ExecutionResult or raw string (test mocks may return str)."""
    if hasattr(exec_result, "success"):
        return exec_result.result if exec_result.success else str(exec_result.error)
    return str(exec_result)


_ERROR_BODY_CHARS = 2000


def _describe_llm_error(exc: BaseException) -> str:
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


class _UiKeys:
    """The keys a chat's tool items are shown under, unique in the session (R9c).

    The chat view keeps one item per key for the whole chat, so a provider id that a later
    response repeats (native Ollama restarts its ids on every request), or a placeholder
    (``idx_N``, ``dummy_N``), must not become a key twice. A provider id that is non-empty, not a
    placeholder and not used before is its own key; any other call gets ``<id or "call">#<n>``,
    where ``n`` counts up on this object and skips every key already used, literal or generated.
    """

    _PLACEHOLDERS = ("idx_", "dummy_")

    def __init__(self) -> None:
        self._used: set[str] = set()
        self._counter = 0

    def take(self, provider_id: str) -> str:
        """The key for a call that arrives with ``provider_id``; it is never handed out again."""
        key = provider_id
        if not key or key.startswith(self._PLACEHOLDERS) or key in self._used:
            base = provider_id or "call"
            while True:
                self._counter += 1
                key = f"{base}#{self._counter}"
                if key not in self._used:
                    break
        self._used.add(key)
        return key


class _ToolCallAssembler:
    """Builds one response's tool calls from the provider's streamed deltas (seam A, R9).

    A delta carries an optional stream index, an id, a name and an argument fragment. With an
    index it addresses that slot; without one it continues the most recent call with the same id,
    unless it names a different tool, which opens a new call. A name that arrives after the id
    still names the call, a placeholder ``idx_`` id gives way to the real one, and a slot that was
    padded to reach a later index takes the id and name of the first delta that fills it. A slot no
    delta fills is absent. Arguments accumulate in a parts list, joined once per call.

    A fragment with no key at all (no index, id or name; GLM and Qwen drop the index) continues the
    most recent call only while every earlier call is sealed, that is, its arguments are non-empty
    text that decodes to a JSON object. A call is judged once, when the next call opens, so a long
    argument stream is never decoded per fragment. Any other fragment is refused (R9b, D6): it joins
    one shared nameless call, which is refused for its missing name, and every call that is not
    sealed at that point is marked, so that it does not run.

    Each call also gets its UI key when it opens (R9c), from the chat's ``_UiKeys``. The key stays
    with the call when a real id replaces a placeholder one; a split call's first child inherits its
    parent's key (R9d), and the other children take keys of their own.
    """

    def __init__(self, keys: _UiKeys) -> None:
        self._keys = keys
        # Each slot: {"id", "name", "parts", "signature", "filled", "sealed", "unattributed", "key"}.
        self._slots: list[dict] = []
        self._latest: dict | None = None  # the call opened last
        self._earlier_unsealed = False  # a call was judged unsealed when the next one opened
        # The nameless call that collects refused fragments. It is not a slot: the provider's indices
        # address ``_slots`` only, so an indexed delta can neither name nor extend it. It sits in
        # the call order after the first ``_refused_at`` slots.
        self._refused: dict | None = None
        self._refused_at = 0
        self._refused_count = 0
        self._refused_chars = 0

    def add(self, tc: Any) -> tuple[str, str] | None:
        """Apply one delta. Returns ``(key, name)`` when the call is now announced by name."""
        slots = self._slots
        index = getattr(tc, "_stream_index", None)
        if index is None and not tc.id and not tc.name:
            self._keyless(tc)
            return None
        call = None
        if index is not None:
            if index < len(slots):
                call = slots[index]
        else:
            for candidate in reversed(slots):
                if candidate["filled"] and candidate["id"] == tc.id:
                    call = candidate
                    break
            # An id reused by a different tool is a new call, not a continuation.
            if call is not None and tc.name and call["name"] and tc.name != call["name"]:
                call = None

        if call is None or not call["filled"]:
            signature = getattr(tc, "thought_signature", None)
            fields = {
                "id": tc.id,
                "name": tc.name,
                "parts": [tc.arguments] if tc.arguments else [],
                "signature": signature or None,
                "filled": True,
                "sealed": None,
                "unattributed": False,
                "key": self._keys.take(tc.id),
            }
            self._supersede_latest()
            if call is not None:  # a padded slot that this delta fills
                call.update(fields)
            else:
                call = fields
                while index is not None and len(slots) < index:
                    slots.append(
                        {"id": None, "name": "", "parts": [], "signature": None, "filled": False,
                         "key": None}
                    )
                slots.append(call)
            self._latest = call
            return (call["key"], tc.name) if tc.name else None

        # A placeholder id gives way to the real one.
        if tc.id and not tc.id.startswith("idx_") and call["id"].startswith("idx_"):
            call["id"] = tc.id
        started = None
        # Some providers send the name only on a later delta.
        if tc.name and not call["name"]:
            call["name"] = tc.name
            started = (call["key"], tc.name)
        if tc.arguments:
            call["parts"].append(tc.arguments)
        return started

    @staticmethod
    def _judge(slot: dict) -> bool:
        """Whether the call is sealed: non-empty arguments that decode to a JSON object. Cached."""
        if slot["sealed"] is None:
            try:
                slot["sealed"] = isinstance(json.loads("".join(slot["parts"])), dict)
            except ValueError:  # includes the empty string and every truncated text
                slot["sealed"] = False
        return slot["sealed"]

    def _supersede_latest(self) -> None:
        """A call opens: the one before it is judged, once."""
        if self._latest is not None and not self._judge(self._latest):
            self._earlier_unsealed = True

    def _keyless(self, tc: Any) -> None:
        """A fragment with no key: it continues the latest call, or it is refused."""
        latest = self._latest
        if self._refused is None and latest is not None and not self._earlier_unsealed:
            if tc.arguments:
                latest["parts"].append(tc.arguments)
            return
        if self._refused is None:
            self._refused = {
                "id": "", "name": "", "parts": [], "signature": None, "filled": True,
                "sealed": False, "unattributed": False, "key": self._keys.take(""),
            }
            self._refused_at = len(self._slots)
        self._refused_count += 1
        self._refused_chars += len(tc.arguments)
        if tc.arguments:
            self._refused["parts"].append(tc.arguments)
        # The calls that are not sealed at this point do not run. Each call is judged once, and
        # one that was sealed here stays sealed.
        for slot in self._slots:
            if slot["filled"] and not self._judge(slot):
                slot["unattributed"] = True

    def calls(self) -> list[dict]:
        """The assembled calls in the history's own shape; unfilled slots are absent.

        Each call carries its UI key as ``_key``, and a call that must not run carries
        ``_unattributed``; ``ui_keys`` and ``refusals`` take those marks off. The one call that
        collects refused fragments carries ``_refused`` and is never split (R9b).
        """
        calls = []
        for position, slot in enumerate(self._slots):
            if self._refused is not None and position == self._refused_at:
                calls.append(self._as_call(self._refused))
            if slot["filled"]:
                calls.append(self._as_call(slot))
        if self._refused is not None and self._refused_at >= len(self._slots):
            calls.append(self._as_call(self._refused))
        return calls

    def _as_call(self, slot: dict) -> dict:
        call = {
            "id": slot["id"],
            "type": "function",
            "function": {"name": slot["name"], "arguments": "".join(slot["parts"])},
        }
        # Gemini needs its thought_signature replayed with the call.
        if slot["signature"]:
            call["thought_signature"] = slot["signature"]
        if slot["unattributed"]:
            call["_unattributed"] = True
        if slot is self._refused:
            call["_refused"] = True
        call["_key"] = slot["key"]
        return call

    def ui_keys(self, calls: list[dict]) -> dict[str, str]:
        """Take the keys off the settled calls; returns ``{call id: UI key}``.

        A call the split produced after the first child has no key yet and takes one now.
        """
        keys = {}
        for call in calls:
            key = call.pop("_key", None)
            keys[call["id"]] = key if key is not None else self._keys.take(call["id"])
        return keys

    def refusals(self, calls: list[dict]) -> set[str]:
        """Take the marks off the settled calls; returns the ids of those that must not run.

        Logs the refused fragments once for the response, as counts only.
        """
        if self._refused_count:
            tool_log.warning(
                "Refused {} unattributable tool-call fragment(s) ({} chars)",
                self._refused_count,
                self._refused_chars,
            )
        ids = set()
        for call in calls:
            call.pop("_refused", None)
            if call.pop("_unattributed", False):
                ids.add(call["id"])
        return ids

    @staticmethod
    def settle_ids(calls: list[dict]) -> None:
        """Give every call a non-empty id that no other call of the response uses (R9a).

        First occurrences keep their ids. A missing id becomes ``call_<position>``, and the k-th
        occurrence (k >= 2) of an id ``X`` becomes ``X_<k>``; both skip ids the response already
        uses. Each id generated is logged once, with metadata only.
        """
        used = {call["id"] for call in calls if call["id"]}
        occurrences: dict[str, int] = {}
        for position, call in enumerate(calls):
            current = call["id"]
            if not current:
                reason, base, k = "missing", f"call_{position}", 1
            else:
                k = occurrences.get(current, 0) + 1
                occurrences[current] = k
                if k == 1:
                    continue
                reason, base = "repeated", current
            candidate = base if reason == "missing" else f"{base}_{k}"
            while candidate in used:
                k += 1
                candidate = f"{base}_{k}"
            used.add(candidate)
            call["id"] = candidate
            name = call["function"]["name"]
            tool_log.warning("Tool call id {} in one response; generated a new id for '{}'", reason, name)


def _expand_concatenated_tool_calls(raw_tool_calls: list[dict]) -> list[dict]:
    """Split tool calls whose arguments contain multiple concatenated JSON objects.

    Some models emit all parallel tool calls as a single native tool call with
    arguments like '{...}{...}{...}' instead of separate tool call entries.
    Uses json.JSONDecoder.raw_decode to extract each object without loading the
    whole string at once. A child's id is ``<parent id>_split_<i>``, and never an id
    another call of the response already has: every literal provider id is reserved
    before the first child is named, so a provider's own ``p_split_0`` keeps it.
    """
    result = []
    decoder = json.JSONDecoder()
    used = {call["id"] for call in raw_tool_calls if call["id"]}
    for raw_tc in raw_tool_calls:
        args_str = raw_tc["function"].get("arguments", "")
        if not isinstance(args_str, str) or raw_tc.get("_unattributed") or raw_tc.get("_refused"):
            result.append(raw_tc)  # a call that must not run, and the refusal, are never split
            continue
        objects: list[str] = []
        pos = 0
        stripped = args_str.strip()
        while pos < len(stripped):
            try:
                obj, end_pos = decoder.raw_decode(stripped, pos)
                objects.append(json.dumps(obj))
                pos = end_pos
                while pos < len(stripped) and stripped[pos] in " \t\n\r":
                    pos += 1
            except json.JSONDecodeError:
                if pos > 0:
                    tool_log.warning(
                        "Concatenated tool call JSON parse stopped at pos {}/{}",
                        pos,
                        len(stripped),
                    )
                break
        if len(objects) > 1:
            tool_log.debug(
                "Expanding concatenated tool call '{}' into {} separate calls",
                raw_tc["function"]["name"],
                len(objects),
            )
            for i, args in enumerate(objects):
                child_id = f"{raw_tc['id']}_split_{i}"
                attempt = 1
                while child_id in used:
                    attempt += 1
                    child_id = f"{raw_tc['id']}_split_{i}_{attempt}"
                used.add(child_id)
                result.append({
                    "id": child_id,
                    "type": "function",
                    "function": {"name": raw_tc["function"]["name"], "arguments": args},
                    # The parent's item becomes the first child's (R9d); the rest open their own.
                    "_key": raw_tc.get("_key") if i == 0 else None,
                })
        else:
            result.append(raw_tc)
    return result


def _is_escalation_result(result_text: str) -> bool:
    """Detect escalation directive in tool result payload.

    Never raises: a directive must contain "escalate", so other results are not
    parsed at all, and deeply nested JSON (RecursionError) is not a directive.
    """
    if not isinstance(result_text, str) or "escalate" not in result_text:
        return False
    try:
        payload = json.loads(result_text)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return False  # Not JSON — normal for most tool results, not an error
    if not isinstance(payload, dict):
        return False

    action = payload.get("action")
    action_control = payload.get("action_control")
    return action == "escalate" or action_control == "escalate"

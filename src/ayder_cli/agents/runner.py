"""AgentRunner — wraps one ChatLoop execution per agent dispatch.

Disposable: one instance per dispatch. Creates an isolated runtime,
runs a ChatLoop, and produces an AgentRunOutcome.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

from ayder_cli.agents.callbacks import AgentCallbacks
from ayder_cli.agents.contexts import LiveContext
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.application.runtime_factory import (
    RuntimeComponents,
    SessionTags,
    create_agent_runtime,
)
from ayder_cli.context.compaction import Compaction
from ayder_cli.log import get_logger
from ayder_cli.providers import ProviderUnavailableError
from ayder_cli.loops.chat_loop import CONTEXT_OVERFLOW, ChatLoop, ChatLoopConfig

if TYPE_CHECKING:
    from ayder_cli.agents.tool import OutcomeRecorder

logger = get_logger("agent")

# Only the mandatory task echoes can be ignored. A verdict is a deliverable.
_ECHO_LINE = re.compile(r"^\s*(task_id|task_preview)\s*:", re.IGNORECASE)


@dataclass
class AgentRunOutcome:
    """What an AgentRunner produces; the registry applies it to its AgentRun."""
    status: str          # "done" | "error" | "refused" | "cancelled"
    content: str
    error: str | None
    note_path: str | None
    error_kind: str | None = None

    def __post_init__(self) -> None:
        if self.error_kind is None and self.status in ("error", "timeout", "refused"):
            self.error_kind = "run"


class AgentRunner:
    """Executes a single agent task via ChatLoop."""

    def __init__(
        self,
        agent_config: AgentDefinition,
        parent_config: Any,
        project_ctx: Any,
        process_manager: Any,
        permissions: set[str],
        timeout: int = 600,
        run_id: int = 0,
        generation: int = 0,
        on_progress: Callable[[int, str, str, Any], None] | None = None,
        notes_ctx: Any = None,
        session_id: str | None = None,
        session_tags: SessionTags = "profile",
        read_permissions: Callable[[], set[str]] | None = None,
        record_denial: Callable[[str, str], None] | None = None,
        context: LiveContext | None = None,
        track_tool: Callable[[], Callable[[], None]] | None = None,
        worktree: bool = False,
    ) -> None:
        self._context = context
        self._worktree = worktree
        self._track_tool = track_tool
        self._agent_config = agent_config
        self._parent_config = parent_config
        self._project_ctx = project_ctx
        self._notes_ctx = notes_ctx if notes_ctx is not None else project_ctx
        self._process_manager = process_manager
        self._permissions = permissions
        self._session_tags = session_tags
        self._read_permissions = read_permissions or (lambda: self._permissions)
        self._record_denial = record_denial
        self._timeout = timeout
        self.run_id = run_id
        # Inherited from the parent session, never generated here: an agent's
        # events must tie back to the turn that spawned them (C11b).
        self._session_id = session_id
        self._generation = generation
        self._on_progress = on_progress
        self._cancel_event = asyncio.Event()
        self.status: str = "idle"
        self._cancelled = False  # cancel() was called
        # The task running the turn: a child of the task that awaits it (the registry's run task),
        # so waking the turn never cancels the awaiting task. Set only while the turn runs.
        self._turn_task: asyncio.Task | None = None
        self._wake_requested = False  # task.cancel() was called for this run, at most once

    @property
    def agent_name(self) -> str:
        return self._agent_config.name

    def cancel(self) -> bool:
        """Cancel the running agent.

        Besides setting the flag the loop polls between steps, this wakes the turn: it cancels the
        task running it, so a stream or a tool that is awaiting stops now instead of when it yields
        or the deadline fires. That task is the turn's own, never the one awaiting it, so a cancel
        count the turn left behind (a recovered ``TaskGroup`` failure) cannot be mistaken for the
        awaiting task's own cancellation. The request is made once per run, so a repeated
        ``cancel()`` adds no second one (R8).
        """
        logger.debug("cancel requested: agent='{}' run_id={}", self.agent_name, self.run_id)
        self._cancelled = True
        self._cancel_event.set()
        self.status = "cancelled"
        task = self._turn_task
        if task is not None and not self._wake_requested:
            self._wake_requested = True
            task.cancel()
        return True

    @staticmethod
    def _final_message(messages: list[dict]) -> str:
        """Last assistant message with real text — the deliverable.

        Skips pure <think> blocks and tool-only (empty-content) messages.
        """
        for msg in reversed(messages):
            if msg.get("role") != "assistant":
                continue
            content = (msg.get("content") or "").strip()
            if not content:
                continue
            if content.startswith("<think>") and content.endswith("</think>"):
                continue
            return msg.get("content") or ""
        return ""

    @staticmethod
    def _is_vacuous(content: str) -> bool:
        """True when only whitespace and mandatory task echoes remain."""
        body = "\n".join(
            ln for ln in (content or "").splitlines()
            if not _ECHO_LINE.match(ln)
        ).strip()
        return not body

    def _persist_note(self, task: str, status: str, content: str, error: str | None) -> str | None:
        from ayder_cli.tools.builtins.notes import write_agent_note
        return write_agent_note(
            self._notes_ctx, agent_name=self.agent_name, run_id=self.run_id,
            generation=self._generation, status=status, task=task, content=content,
            timestamp=datetime.now().strftime("%Y%m%d-%H%M%S"), error=error,
        )

    def _prepared(
        self, callbacks: AgentCallbacks, report: OutcomeRecorder | None = None
    ) -> tuple[RuntimeComponents, ChatLoop]:
        """The agent as its file and its profile describe it now, on its conversation: its model,
        prompt, tools, options and limits."""
        rt = create_agent_runtime(
            outcome_recorder=report,
            context=self._context,
            worktree=self._worktree,
            agent_config=self._agent_config,
            parent_config=self._parent_config,
            project_ctx=self._project_ctx,
            process_manager=self._process_manager,
            permissions=self._permissions,
            session_tags=self._session_tags,
        )
        loop = ChatLoop(
            llm=rt.llm_provider,
            registry=rt.tool_registry,
            conversation=rt.conversation,
            config=ChatLoopConfig(
                model=rt.config.model,
                provider=rt.config.provider,
                max_context_tokens=rt.config.max_context_tokens,
                max_output_tokens=rt.config.max_output_tokens,
                stop_sequences=list(rt.config.stop_sequences) if rt.config.stop_sequences else [],
                permissions=self._permissions,
                tool_tags=rt.tool_tags,
                agent_permissions=self._read_permissions,
                record_denial=self._record_denial,
                track_tool=self._track_tool,
                max_iterations=self._agent_config.max_iterations or 0,
                session_id=self._session_id,
                run_id=self.run_id,
            ),
            callbacks=callbacks,
        )
        # Asked as the work starts, and after each compaction.
        loop.context.changed = lambda: self._count(loop)
        return rt, loop

    def _count(self, loop: ChatLoop) -> None:
        """Have the driver say how long the kept conversation is, while there is one."""
        if self._context:
            view = loop.conversation.snapshot.view()
            self._context.history.count(view, loop.request_chars(view))

    def compact(
        self, stopped: Callable[[], bool], recheck: Callable[[], Awaitable[None]]
    ) -> Awaitable[Compaction]:
        """Fold the kept conversation as this agent's next run would find it. The conversation is
        made ready for the agent right here; the rest is done by what this returns. ``stopped``
        says that it is not wanted any more, and ``recheck`` comes before that after each wait. It
        is no run: there is no task, and the conversation keeps its last author."""
        rt, loop = self._prepared(
            AgentCallbacks(self.agent_name, self.run_id, self._cancel_event, stopped=stopped)
        )
        loop.context.run_id = None  # in the log, too
        loop.context.recheck = recheck

        async def compacting() -> Compaction:
            try:
                async with loop.session_facts(rt.config):
                    return await loop.compact()
            finally:
                self._count(loop)

        return compacting()

    async def run(self, task: str) -> AgentRunOutcome:
        """Execute the agent task and return an AgentRunOutcome."""
        self.status = "running"
        logger.info(
            "run started: agent='{}' run_id={} model='{}' timeout={}s task_chars={}",
            self.agent_name, self.run_id,
            self._agent_config.model or "(default)",
            self._timeout, len(task),
        )

        try:
            from ayder_cli.agents.tool import OutcomeRecorder

            report = OutcomeRecorder()
            callbacks = AgentCallbacks(
                agent_name=self.agent_name,
                run_id=self.run_id,
                cancel_event=self._cancel_event,
                on_progress=self._on_progress,
            )
            rt, chat_loop = self._prepared(callbacks, report)
            conversation = rt.conversation
            turn_start = len(conversation.snapshot)
            author = ""
            if self._context:
                previous = self._context.history.last_agent
                if previous and previous != self.agent_name:
                    author = (
                        f"You are {self.agent_name}. The preceding assistant turns "
                        f"were written by {previous}.\n"
                    )
                self._context.history.last_agent = self.agent_name
            conversation.append(
                {"role": "user", "content": author + task},
                request=(len(author), len(author) + len(task)),
            )

            def answers(start: int = turn_start) -> str:
                """The deliverable among the messages from ``start`` on."""
                return self._final_message([m for _, m in conversation.snapshot.read(start)])

            def last_answer() -> str:
                return answers(len(conversation.snapshot) - 1)

            woken = False  # the turn was cancelled by cancel(), or cancel() beat the deadline
            # The turn runs in a task of its own. cancel() wakes that task, not this one, and a
            # cancel count the turn leaves behind lives on it. This task's own cancellation, the
            # parent's, is then the only thing that raises its count above what it was at entry.
            awaiting = asyncio.current_task()
            cancels_at_entry = awaiting.cancelling() if awaiting is not None else 0
            try:
                async with chat_loop.session_facts(rt.config):
                    turn = asyncio.ensure_future(chat_loop.run())
                    self._turn_task = turn
                    await asyncio.wait_for(turn, timeout=self._timeout)
            except asyncio.TimeoutError:
                if not self._cancelled:
                    self._cancel_event.set()
                    self.status = "timeout"
                    content = answers() or "Agent timed out before producing output."
                    err = (
                        f"Agent FAILED because it exceeded its {self._timeout}s timeout before "
                        f"finishing (not an error in the work, and any partial output above is "
                        f"incomplete). The task needs MORE TIME, not a smaller scope — re-dispatch "
                        f"the same agent with a larger timeout, e.g. "
                        f'agent(action="call", name=..., timeout_s={self._timeout * 2}).'
                    )
                    logger.debug(
                        "run timeout: agent='{}' run_id={} after {}s",
                        self.agent_name, self.run_id, self._timeout,
                    )
                    return AgentRunOutcome("error", content, err, self._persist_note(task, "error", content, err))
                woken = True  # cancel() was called first: the run is cancelled, not timed out
            except asyncio.CancelledError:
                if awaiting is not None and awaiting.cancelling() > cancels_at_entry:
                    raise  # this task was asked to cancel: the parent's request propagates
                if not self._wake_requested:
                    raise  # the turn ended cancelled, and not at this runner's request
                woken = True
            finally:
                self._turn_task = None
                self._count(chat_loop)

            outcome: Any = getattr(chat_loop, "outcome", None)
            turn_status = getattr(outcome, "status", None)

            # Cancelled by cancel(): not an error, and not nudged (R8).
            if self._cancelled and (woken or turn_status == "cancelled"):
                self.status = "cancelled"
                logger.info(
                    "run cancelled: agent='{}' run_id={}", self.agent_name, self.run_id,
                )
                content = answers() or "Agent cancelled before finishing."
                err = "Agent cancelled by request."
                return AgentRunOutcome(
                    "cancelled", content, err, self._persist_note(task, "cancelled", content, err)
                )

            if report.status is not None:
                self.status = report.status
                err = report.reason
                if turn_status == "failed" and outcome.message:
                    err += "\n" + outcome.message
                content = "" if turn_status == "failed" else last_answer()
                return AgentRunOutcome(
                    report.status, content, err,
                    self._persist_note(task, report.status, content, err),
                )

            # The loop reports how its turn ended; read it rather than the text of a message.
            if turn_status == "failed":
                self.status = "error"
                err = outcome.message or ""
                if outcome.stage != CONTEXT_OVERFLOW:  # the loop has logged that one
                    logger.error(
                        "run failed (turn outcome): agent='{}' run_id={} error_chars={}",
                        self.agent_name, self.run_id, len(err),
                    )
                content = answers()
                return AgentRunOutcome(
                    "error", content, err, self._persist_note(task, "error", content, err),
                    "provider" if outcome.stage == "llm" else "run",
                )

            # A blank final must not resurrect prose from an earlier tool call.
            content = last_answer()
            if self._is_vacuous(content):
                self.status = "error"
                err = "Agent produced no deliverable (empty or echo-only response)."
                logger.error(
                    "run vacuous: agent='{}' run_id={}", self.agent_name, self.run_id,
                )
                body = content or err
                return AgentRunOutcome(
                    "error", body, err, self._persist_note(task, "error", body, err)
                )

            # Completed successfully
            self.status = "completed"
            logger.info(
                "run completed: agent='{}' run_id={}",
                self.agent_name, self.run_id,
            )
            return AgentRunOutcome("done", content, None, self._persist_note(task, "done", content, None))

        except Exception as e:
            self.status = "error"
            logger.exception("Agent '{}' failed", self.agent_name)
            content = "Agent encountered an error."
            return AgentRunOutcome(
                "error", content, str(e), self._persist_note(task, "error", content, str(e)),
                "provider" if isinstance(e, ProviderUnavailableError) else "run",
            )

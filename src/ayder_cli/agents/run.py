"""AgentRun — the per-dispatch state record the main LLM polls and drains."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import Lock

from ayder_cli.agents.worktree import Measurement


@dataclass
class AgentRun:
    run_id: int
    generation: int
    agent_name: str
    started_at: float                       # monotonic() at dispatch
    status: str = "working"                 # "queued" | "working" | "done" | "error" | "refused" | "cancelled"
    result: str = ""                        # final message; "" until finished
    error: str | None = None
    note_path: str | None = None
    task_id: str | None = None              # canonical "TASK-NNN" this run implements, if any
    branch_name: str | None = None          # git branch the agent was told to work/commit on
    planned_worktree_path: str | None = None
    worktree_state: str | None = None
    worktree_error: str | None = None
    start_commit: str | None = None
    measurement: Measurement | None = None
    finalized: asyncio.Event = field(default_factory=asyncio.Event)
    worktree_path: str | None = None        # project-relative worktree dir, when isolated
    timeout: int | None = None              # effective run timeout (s); None -> registry default
    task_preview: str | None = None         # short preview of the orchestrator's free-text task
    finished_at: float | None = None
    drained: bool = False
    nudged: bool = False
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    error_kind: str | None = None
    warnings: list[str] = field(default_factory=list)
    permission_flags: list[str] = field(default_factory=list)

    branch_notice: str = ""
    context_id: str | None = None
    stop_requested: bool = False

    _denied: list[str] = field(default_factory=list, init=False, repr=False)
    _worker_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    _inflight: set[Future[None]] = field(
        default_factory=set, init=False, repr=False, compare=False
    )

    def track_tool(self) -> Callable[[], None]:
        """Called by the worker under the batch's start/cancel lock."""
        done: Future[None] = Future()
        with self._worker_lock:
            self._inflight.add(done)

        def finish() -> None:
            with self._worker_lock:
                self._inflight.remove(done)
            done.set_result(None)

        return finish

    def tools_pending(self) -> bool:
        with self._worker_lock:
            return bool(self._inflight)

    async def wait_for_tools(self) -> None:
        """After settlement no new call can cross the batch cancellation latch."""
        with self._worker_lock:
            pending = list(self._inflight)
        if pending:
            await asyncio.gather(*(
                asyncio.shield(asyncio.wrap_future(future)) for future in pending
            ))

    def record_denial(self, name: str, permission: str) -> None:
        """Workers may finish concurrently or while the loop reads status."""
        with self._worker_lock:
            self._denied.append(f"{name} ({permission})")

    def permission_denied(self) -> list[str]:
        with self._worker_lock:
            return self._denied.copy()

    def working_time(self, *, now: float) -> int:
        return int((self.finished_at if self.finished_at is not None else now) - self.started_at)

    def panel_label(self) -> str | None:
        """Short '<prompt> · <task_id>' label for the agent panel status line.

        Returns the free-text preview and/or the task id (whichever the dispatch
        carried), or None when neither is set."""
        bits = [b for b in (self.task_preview, self.task_id) if b]
        return " · ".join(bits) if bits else None

    @property
    def has_unread_result(self) -> bool:
        return self.status in ("done", "error", "refused") and not self.drained

    def worktree_fields(self) -> dict:
        """Keep a planned destination private until the run enters it."""
        fields: dict = {}
        if self.worktree_path:
            fields["worktree_path"] = self.worktree_path
        if self.worktree_state:
            fields["worktree_state"] = self.worktree_state
        if self.worktree_error:
            fields["worktree_error"] = self.worktree_error
        if self.measurement is not None:
            fields["commits"] = self.measurement.commits
            files = self.measurement.files
            fields["uncommitted"] = list(files) if files is not None else None
        return fields

    def to_status_dict(self, *, now: float) -> dict:
        d = {
            "run_id": self.run_id, "name": self.agent_name, "status": self.status,
            "working_time_s": self.working_time(now=now),
            "has_unread_result": self.has_unread_result, "note_path": self.note_path,
        }
        # Assignment metadata only when the dispatch carried it — keeps the common
        # (no task_id / no branch) status output unchanged. task_preview lets the
        # orchestrator correlate a run with what it dispatched even for free-text
        # tasks (no task_id), so a wandering agent's result is obvious at a glance.
        if self.context_id:
            d["context_id"] = self.context_id
        if self.task_id:
            d["task_id"] = self.task_id
        if self.task_preview:
            d["task_preview"] = self.task_preview
        if self.branch_name:
            d["branch_name"] = self.branch_name
        d.update(self.worktree_fields())
        if denied := self.permission_denied():
            d["permission_denied"] = denied
        if self.error_kind:
            d["error_kind"] = self.error_kind
        return d

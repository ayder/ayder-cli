"""AgentRegistry — lifecycle management for agents.

All registry result state (the AgentRun records) is owned by the event loop.
create_run() schedules agent runs via asyncio.create_task and MUST run on the
loop; worker threads marshal through _on_loop(). The main LLM polls/drains
results via the pull API (snapshot/read_result/await_run); completions nudge
the idle LLM rather than pushing summaries into its context.
"""

from __future__ import annotations

import asyncio
import atexit
import copy
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.contexts import AgentContext, LiveContext, new_context
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.run import AgentRun
from ayder_cli.agents.runner import AgentRunner, AgentRunOutcome
from ayder_cli.agents.worktree import (
    BranchBinding,
    BranchCheck,
    add_worktree,
    branch_head,
    Checkout,
    Removal,
    measure,
    slugify_branch,
    worktree_root,
)
from ayder_cli.application.execution_policy import permission_flags
from ayder_cli.context.compaction import Compaction, Status
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.log import emit_event, get_logger
from ayder_cli.tools.builtins.tasks import list_task_ids, read_task

logger = get_logger("agent")

_PREVIEW_MAX = 48
# Hard fail-fast backstop on total in-flight (queued + working) runs per
# generation. Must stay ABOVE the max_concurrent_agents validator bound (20,
# core/config.py) so the soft cap queues overflow rather than the ceiling
# rejecting it at the configured maximum.
_RUNAWAY_CEILING = 50
# Bounds for a per-call timeout override (agent(action="call", timeout_s=...)).
# A single agent run never legitimately needs more than an hour; the floor keeps
# a fat-fingered 0/negative from making every run time out instantly.
_MIN_AGENT_TIMEOUT = 1
_MAX_AGENT_TIMEOUT = 3600


def _preview(task: str) -> str | None:
    """First line of the orchestrator's free-text task, truncated for the panel."""
    if not task or not task.strip():
        return None
    first = task.strip().splitlines()[0].strip()
    return first if len(first) <= _PREVIEW_MAX else first[: _PREVIEW_MAX - 1] + "…"


def _compose_agent_prompt(
    task: str,
    task_meta: tuple[str, str, str] | None,
    branch_name: str | None,
) -> str:
    """Build the agent's user turn from the orchestrator's inputs.

    Each run appends this turn to its conversation. When the orchestrator passed a task_id we
    embed the resolved task file verbatim (the agent "receives the task file
    itself" instead of relying on the orchestrator to paste it); a branch_name
    becomes a commit directive; the free-text `task` is folded in as the
    orchestrator's own instructions. With neither task_id nor branch_name the
    result is just `task` — byte-identical to the pre-feature behaviour.
    """
    directive = (task or "").strip()
    if task_meta is None and not branch_name:
        return directive

    parts: list[str] = []
    if task_meta is not None:
        canonical_id, rel_path, content = task_meta
        parts.append(
            f"You are assigned {canonical_id}. Implement it per your role and its "
            f"Acceptance Criteria — do not wander outside it."
        )
        parts.append(
            f"## {canonical_id}\n"
            f"_Authoritative spec (source: `{rel_path}`), reproduced in full below._\n\n"
            f"{content.strip()}"
        )
    if branch_name:
        parts.append(
            f"## Branch\nDo ALL of your work on `{branch_name}` and COMMIT it to that "
            f"branch before you finish. Do not switch to or touch any other branch."
        )
    if directive:
        parts.append(
            f"## Orchestrator instructions\n{directive}" if task_meta is not None else directive
        )
    return "\n\n".join(parts)


# Time for the event loop to answer a worker thread's registry read, beyond any
# wait the caller asked for. A transport margin, not a limit on agent work.
_LOOP_ANSWER_MARGIN_S = 5


class RegistryLoopTimeout(RuntimeError):
    """The registry's event loop did not answer a worker thread in time."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"the agent registry did not answer within {seconds} s")
        self.seconds = seconds


async def _off_loop[T](fn: Callable[..., T], *args: Any) -> T:
    """Finish an in-flight filesystem operation before propagating cancellation.

    Reschedule cancellation after returning the result so the caller can record
    the completed change on the loop, before its next suspension point.
    """
    loop = asyncio.get_running_loop()
    job = loop.run_in_executor(None, fn, *args)
    cancelled = False
    try:
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                cancelled = True
        return job.result()
    finally:
        if cancelled and (task := asyncio.current_task()):
            task.cancel()


async def _end(tasks: Iterable[asyncio.Task[Any]]) -> None:
    """Cancel these tasks and return when they have ended, also for a caller that is cancelled
    meanwhile. Each is cancelled once: a second time would cut its clean-up short."""
    tasks, asked = set(tasks), None
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    while running := {task for task in tasks if not task.done()}:
        try:
            await asyncio.wait(running)
        except asyncio.CancelledError as cancelled:
            asked = cancelled
    if asked:
        raise asked


@dataclass(eq=False)
class AgentCall:
    """One call of the ``agent`` tool, and how things stood when the main model made it. It goes
    with the call to the worker thread, out of the model's reach."""

    wanted: Callable[[], bool]  # whether the turn still waits for the result
    epoch: int  # of the registry
    revisions: dict[object, int]  # of the kept contexts, by identity
    turn: asyncio.Task[Any] | None  # which waits for the result
    cancels: int  # how often that had been cancelled by then
    over: bool = False  # it has ended, or its worker gave up on the event loop
    task: asyncio.Task[str] | None = None  # what it started


agent_call: ContextVar[AgentCall] = ContextVar("ayder_agent_call")


class AgentRegistry:
    """Manages agent lifecycle: create_run, cancel, status, discovery.

    Registry result state (the AgentRun records) is loop-owned. create_run()
    runs on the event loop and schedules runs with asyncio.create_task; worker
    threads must route mutations through _on_loop() (single-loop invariant).
    """

    def __init__(
        self,
        catalog: AgentCatalog,
        parent_config: Any,
        project_ctx: Any,
        process_manager: Any,
        permissions: set[str],
        agent_timeout: int = 600,
        max_concurrent_agents: int = 5,
        on_progress: Callable[[int, str, str, Any], None] | None = None,
        on_complete: Callable[[int, AgentRun], None] | None = None,
        session_id: str | None = None,
        read_config: Callable[[], Any] | None = None,
        read_permissions: Callable[[], set[str]] | None = None,
        read_tags: Callable[[], frozenset[str] | None] | None = None,
        read_inventory: Callable[[frozenset[str] | None], set[str]] | None = None,
    ) -> None:
        self.catalog = catalog
        self._parent_config = parent_config
        # The PARENT session's id, passed in explicitly: parent_config is the
        # application Config and never carries one (C11b).
        self._session_id = session_id
        self._project_ctx = project_ctx
        self._process_manager = process_manager
        self._read_config = read_config or (lambda: self._parent_config)
        self._read_permissions = read_permissions or (lambda: permissions)
        self._read_tags = read_tags or self._profile_tags
        self._read_inventory = read_inventory
        self._agent_timeout = agent_timeout
        self._max_concurrent = max_concurrent_agents
        self._semaphore = asyncio.Semaphore(max_concurrent_agents)
        self._on_progress = on_progress
        self._on_complete = on_complete
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._active: dict[int, AgentRunner] = {}  # run_id -> runner
        self._contexts: dict[str, LiveContext] = {}
        self._branch_revision = 0
        self._branches: dict[str, LiveContext | AgentRun] = {}
        self._closing = False
        self._destroy_waiters: set[asyncio.Task] = set()
        self._destroying: set[tuple[str, str | None]] = set()
        self._destroy_idle = asyncio.Event()
        self._destroy_idle.set()
        # The contexts that are taken by a compaction, by identity, until its task has ended.
        self._compacting: dict[object, asyncio.Task[str]] = {}
        self.draining = False
        self.clear_epoch = 0
        self._run_counter: int = 0
        self._runs: dict[int, AgentRun] = {}
        self._current_generation: int = 0
        self._settled: dict[str, str] = {}
        self._provider_failures: dict[str, str] = {}
        self._session_worktrees: dict[str, Checkout] = {}
        self._retained: dict[str, Checkout] = {}
        self._exit_failures: dict[str, str] = {}
        atexit.register(self._prune_session_worktrees)

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set the event loop for scheduling agent runs.

        Must be called after the event loop is running (e.g., in on_mount).
        """
        self._loop = loop

    @property
    def active_count(self) -> int:
        """Number of currently running (working) agents."""
        return sum(1 for r in self._runs.values() if r.status == "working")

    @property
    def current_generation(self) -> int:
        return self._current_generation

    def _profile_tags(self) -> frozenset[str] | None:
        tags = getattr(self._read_config(), "tool_tags", None)
        return frozenset(tags) if tags else None

    def set_parent_config(self, config: Any) -> None:
        """Update defaults for future runs without mutating active agents."""
        self._parent_config = config

    def new_generation(self) -> int:
        """Bump the conversation generation and reset display status.
        Does NOT drop _runs: active agents keep running and are simply filtered
        out of delivery (snapshot/read/nudge) for the new conversation."""
        self._current_generation += 1
        self._settled = {}
        logger.debug("agent generation -> {} (settled reset; {} run(s) retained)",
                     self._current_generation, len(self._runs))
        return self._current_generation

    async def _on_loop_coro(self, fn):
        return fn()

    def _on_loop(self, fn):
        """Run fn() on the owning event loop from a worker thread; return its result.

        Fails explicitly if the loop is unset — registry state is loop-owned, so a
        worker thread must never read/mutate it directly (single-loop invariant, §4).

        Raises:
            RegistryLoopTimeout: the loop did not answer within
                _LOOP_ANSWER_MARGIN_S (busy or shutting down). The hand-off is
                cancelled; fn() does not run unless the loop had already started it.
        """
        if self._loop is None:
            raise RuntimeError("AgentRegistry loop not set (call set_loop first)")
        future = asyncio.run_coroutine_threadsafe(self._on_loop_coro(fn), self._loop)
        try:
            return future.result(timeout=_LOOP_ANSWER_MARGIN_S)
        except TimeoutError:
            future.cancel()
            raise RegistryLoopTimeout(_LOOP_ANSWER_MARGIN_S) from None

    def _owner_names(self) -> set[str]:
        return {name for live in self._contexts.values() for name in live.history.names}

    def get_status(self, name: str) -> str | None:
        """Get agent status: aggregate across all instances."""
        snapshot = self.catalog.scan(self._owner_names())
        if name not in snapshot.definitions and name not in snapshot.problems:
            return None
        return self._status(name)

    def _status(self, name: str) -> str:
        # Check for any running instance
        if self.get_running_count(name):
            return "running"
        # Check settled status
        if name in self._settled:
            return self._settled[name]
        return "idle"

    def get_running_count(self, name: str) -> int:
        """Count of currently active instances of the named agent."""
        return sum(
            r.agent_name == name and r.status == "working" for r in self._runs.values()
        )

    def _inventory(self) -> set[str]:
        if self._read_inventory is not None:
            return self._read_inventory(self._read_tags())
        # Standalone registries have no main loop or project plugin inventory.
        from ayder_cli.tools.definition import TOOL_DEFINITIONS

        tags = self._read_tags()
        return {td.name for td in TOOL_DEFINITIONS if tags is None or tags.intersection(td.tags)}

    def list_payload(self) -> dict[str, Any]:
        """Combine a single snapshot with loop-owned run state."""
        snapshot = self.catalog.scan(self._owner_names())
        rows = snapshot.rows(self._read_config())
        inventory = self._inventory()
        working = {
            run.context_id: run.run_id
            for run in self._runs.values()
            if run.context_id and run.status == "working"
        }
        by_name: dict[str, list[dict]] = {}
        for live in self._contexts.values():
            history = live.history
            summary = {**history.summary(working.get(history.id)), "tokens": live.tokens}
            if live.checkout:
                summary["worktree_path"] = live.checkout.relative
            for owner in history.names:
                by_name.setdefault(owner, []).append(
                    {**summary, "other_agents": sorted(history.names - {owner})}
                )
        for row in rows:
            name = row["name"]
            if definition := snapshot.definitions.get(name):
                if warnings := definition.tool_warnings(inventory):
                    row["warnings"] = warnings
            row["contexts"] = by_name.get(name, [])
            row["status"] = self._status(name)
            row["running_count"] = self.get_running_count(name)
        payload: dict[str, Any] = {"agents": rows, "profiles": sorted(snapshot.profiles)}
        if flags := permission_flags(self._read_permissions()):
            payload["permission_flags"] = flags
        if snapshot.problem:
            payload["problem"] = snapshot.problem
        return payload

    def list_agents(self) -> list[dict[str, Any]]:
        return self.list_payload()["agents"]

    def create_definition(
        self, item: AgentDefinition, *, replace: bool, save: bool
    ) -> None:
        if self.draining:
            raise ValueError("Agent session is closing or clearing")
        if replace and any(name == item.name for name, _ in self._destroying):
            raise ValueError(f"Agent {item.name!r} has a destroy in progress")
        self.catalog.create(
            item, replace=replace, save=save, owners=self._owner_names()
        )

    def _releasing(self, name: str, key: str | None) -> bool:
        return (name, None) in self._destroying or (name, key) in self._destroying

    def branch_binding(
        self, context_id: str | None, branch: str | None,
    ) -> BranchBinding | ToolError:
        """Resolve inherited locations before probing Git and again at admission."""
        identity = None
        if context_id is not None:
            if not isinstance(context_id, str):
                return ToolError("Invalid context_id", "validation")
            live = self._contexts.get(context_id)
            if live is None:
                return ToolError(f"Unknown context {context_id}", "validation")
            kept = live.history
            if all(self._releasing(owner, context_id) for owner in kept.names):
                return ToolError(
                    f"Context {context_id} has a destroy in progress", "execution"
                )
            if live.identity in self._compacting:
                return ToolError(
                    f"Context {context_id} has a compact in progress", "execution"
                )
            if branch is not None and kept.branch != branch:
                location = f"branch {kept.branch}" if kept.branch else "the project directory"
                return ToolError(
                    f"Context {context_id} belongs to {location}", "validation"
                )
            branch = kept.branch
            identity = live.identity
        return BranchBinding(
            str(self._project_ctx.root), self.clear_epoch, identity, branch,
            self._branch_revision,
        )

    def _branch_conflict(self, branch: str, owner: LiveContext | AgentRun) -> ToolError:
        if isinstance(owner, AgentRun):
            detail = f"temp agent {owner.agent_name}, run #{owner.run_id}"
        else:
            history = owner.history
            detail = f"context {history.id} ({', '.join(sorted(history.names))})"
            active = next((
                run for state in ("working", "queued") for run in self._runs.values()
                if run.context_id == history.id and run.status == state
            ), None)
            if active:
                detail += f", {active.status} run #{active.run_id}"
            detail += f". Join with context_id={history.id}"
        return ToolError(f"Branch {branch} is held by {detail}", "execution")

    def _definition(self, name: str, action: str) -> AgentDefinition | ToolError:
        """The agent's role as it is now, or why ``action`` is not possible with the agent."""
        snapshot = self.catalog.scan(self._owner_names())
        if error := snapshot.folder_errors.get("project"):
            return ToolError(error, "validation")
        if name in snapshot.problems:
            return ToolError(snapshot.problems[name], "validation")
        definition = snapshot.definitions.get(name)
        if definition is None:
            available = ", ".join(sorted(snapshot.definitions.keys() | snapshot.problems.keys()))
            return ToolError(
                f"Error: Agent '{name}' not found. Available: {available}. "
                'Use agent(action="list").'
                if available else
                "Error: Agent '{name}' not found. No agents configured.".format(name=name),
                "validation",
            )
        if name in self._provider_failures:
            return ToolError(
                f"Error: Cannot {action} '{name}' until the user responds. "
                f"{self._provider_failures[name]}",
                "execution",
            )
        return definition

    def branch_details(self, run_id: int) -> tuple[str | None, str]:
        run = self._runs[run_id]
        return run.planned_worktree_path, run.branch_notice

    def create_run(
        self,
        name: str,
        task: str,
        task_id: str | None = None,
        branch_name: str | None = None,
        base_branch: str | None = None,
        checked: BranchCheck | None = None,
        timeout: int | None = None,
        context_id: str | None = None,
        context: str | None = None,
    ) -> int | str | BranchBinding:
        """Create an AgentRun and schedule it. MUST run on the event loop.

        Returns run_id (int) or an error string. When task_id is given it is
        resolved against .ayder/tasks/ and the dispatch FAILS FAST if no such
        task exists; when it resolves, the task file is embedded in the agent's
        prompt. An effective branch requires a worker's Git check for the
        same context and session. timeout (s) overrides the configured agent_timeout for THIS run only
        (clamped to [_MIN_AGENT_TIMEOUT, _MAX_AGENT_TIMEOUT]); None uses the
        default. Returns run_id (int) or a ToolError: `validation` for a bad
        request, `execution` when the registry cannot dispatch now."""
        if self.draining:
            return ToolError("Agent session is closing or clearing", "execution")
        if context_id is not None and not isinstance(context_id, str):
            return ToolError("Invalid context_id", "validation")
        if self._releasing(name, context_id):
            return ToolError(f"Agent {name!r} has a destroy in progress", "execution")
        definition = self._definition(name, "dispatch")
        if isinstance(definition, ToolError):
            return definition

        # Resolve task_id against .ayder/tasks/. Fail fast (no dispatch) if it
        # doesn't exist — the orchestrator referenced a task that isn't there.
        task_meta: tuple[str, str, str] | None = None
        resolved_task_id: str | None = None
        if task_id and task_id.strip():
            task_meta = read_task(self._project_ctx, task_id.strip())
            if task_meta is None:
                known = ", ".join(list_task_ids(self._project_ctx)) or "(none)"
                return ToolError(
                    f"Error: task_id '{task_id}' not found in .ayder/tasks/ — '{name}' was "
                    f"NOT dispatched. Existing tasks: {known}. Create the task file first "
                    f"(or fix the id), then re-dispatch.",
                    "validation",
                )
            resolved_task_id = task_meta[0]

        # Each new turn needs an instruction, even if the run has prior
        # context. Require SOME concrete instruction: a non-empty task or a
        # resolved task_id. A blank dispatch makes the agent reply "I don't have a
        # task assigned yet" after burning a full run, so reject it here.
        if task_meta is None and (not task or not task.strip()):
            return ToolError(
                f"Error: empty task — '{name}' was NOT dispatched. Pass a concrete `task` "
                "(what to do, which files/branch, the acceptance criteria) and/or a `task_id` "
                "that resolves to a file in .ayder/tasks/.",
                "validation",
            )

        in_flight = sum(
            1 for r in self._runs.values()
            if r.generation == self._current_generation and r.status in ("queued", "working")
        )
        if in_flight >= _RUNAWAY_CEILING:
            return ToolError(
                f"Error: agent runaway ceiling ({_RUNAWAY_CEILING}) reached — {in_flight} "
                "runs already queued/working. Collect results before dispatching more.",
                "execution",
            )

        if self._loop is None:
            return ToolError("Error: Agent registry not initialized (event loop not set)",
                             "execution")

        task_preview = _preview(task)

        effective_timeout = self._agent_timeout
        if timeout is not None:
            effective_timeout = max(_MIN_AGENT_TIMEOUT, min(int(timeout), _MAX_AGENT_TIMEOUT))

        mode = definition.context if context is None else context
        if mode not in ("preserved", "temp"):
            return ToolError("context must be preserved or temp", "validation")
        if context_id is not None and context == "temp":
            return ToolError("temp cannot use context_id", "validation")
        binding = self.branch_binding(context_id, branch_name)
        if isinstance(binding, ToolError):
            return binding
        if checked and checked.binding != binding:
            return ToolError("Session or context changed during branch check", "execution")
        if checked and binding.branch and checked.binding.revision != binding.revision:
            # Retry the read-only probes outside the loop, before any mutation.
            return binding
        branch = binding.branch
        start = None
        notice = ""
        directory = None
        if branch:
            if not checked:
                return ToolError("Branch requires a Git check", "validation")
            # No await from this ownership check through registration and enqueue.
            owner = self._branches.get(branch)
            if owner is not None and (
                isinstance(owner, AgentRun) or owner.history.id != context_id
            ):
                return self._branch_conflict(branch, owner)
            joining = owner if isinstance(owner, LiveContext) else None
            if joining:
                start = joining.creation_commit
                if not start and not checked.existing:
                    return ToolError(f"branch not found: {branch}", "validation")
            else:
                start = checked.start
                if not checked.existing and not start:
                    return ToolError(f"branch not found: {checked.base}", "validation")
            for path in checked.checkouts:
                if joining and path == joining.setting_up:
                    continue
                if path not in self._session_worktrees:
                    return ToolError(f"Branch {branch} is checked out at {path}", "validation")
            if (joining or checked.existing) and base_branch:
                notice = f" base_branch '{base_branch}' was not applied."

            if joining and joining.restored_branch:
                notice += " The previous worktree's uncommitted files are gone."

            try:
                directory = worktree_root(self._project_ctx)
            except ValueError as exc:
                return ToolError(str(exc), "validation")

        kept = None
        if context_id is not None:
            kept = self._contexts[context_id].history
            kept.names.add(name)
        elif mode == "preserved":
            kept = new_context(self._contexts, name, branch, self._project_ctx.scratch_dir)
            self._contexts[kept.id] = LiveContext(
                kept, creation_commit=start,
                checkout=self._retained.pop(branch, None) if branch else None,
            )
        prompt = _compose_agent_prompt(task, task_meta, branch)

        self._run_counter += 1
        run_id = self._run_counter
        run = AgentRun(run_id=run_id, generation=self._current_generation,
                       agent_name=name, started_at=time.monotonic(), status="queued",
                       task_id=resolved_task_id, branch_name=branch, task_preview=task_preview,
                       timeout=effective_timeout, context_id=kept.id if kept else None,
                       permission_flags=permission_flags(self._read_permissions()),
                       warnings=definition.tool_warnings(self._inventory()))
        run.branch_notice = notice
        if branch and directory is not None:
            token = kept.id if kept else uuid.uuid4().hex
            destination = directory / f"{slugify_branch(branch)}-{token}"
            retained = (
                self._contexts[kept.id].checkout if kept else self._retained.get(branch)
            )
            run.planned_worktree_path = (
                retained.relative if retained else self._project_ctx.to_relative(destination)
            )
            self._branches[branch] = self._contexts[kept.id] if kept else run
            self._branch_revision += 1
        self._runs[run_id] = run
        logger.debug("agent dispatch: run #{} agent='{}' gen={} task_id={} branch={}",
                     run_id, name, self._current_generation, resolved_task_id or "-", branch or "-")
        if self._on_progress:
            self._on_progress(run_id, name, "dispatch", None)
        self._tasks[run_id] = asyncio.create_task(
            self._run_and_queue(run, definition, prompt, start)
        )
        return run_id

    def _inside(self, checkout: Checkout) -> ProjectContext:
        return ProjectContext(
            checkout.path,
            scratch_dir=self._project_ctx.scratch_dir,
            added_directories=self._project_ctx.added_directories,
        )

    def _runner(
        self, definition: AgentDefinition, live: LiveContext | None, project_ctx: Any,
        worktree: bool, **run: Any,
    ) -> AgentRunner:
        """What works for the agent, with the session's settings of this moment. ``run`` is what
        only a run has."""
        return AgentRunner(
            context=live, worktree=worktree,
            agent_config=definition, parent_config=self._read_config(),
            project_ctx=project_ctx,
            process_manager=self._process_manager,
            permissions=set(self._read_permissions()),
            session_tags=self._read_tags(),
            read_permissions=self._read_permissions,
            session_id=self._session_id,
            **run,
        )

    async def _run_and_queue(
        self, run: AgentRun, definition: AgentDefinition, task: str,
        base_branch: str | None = None,
    ) -> None:
        outcome: AgentRunOutcome | None = None
        worktree_path: str | None = None
        borrowed: Checkout | None = None
        live = self._contexts[run.context_id] if run.context_id else None
        acquired = False
        try:
            # asyncio.Lock serves waiters in arrival order. A waiter consumes no slot.
            if live:
                await live.lock.acquire()
                acquired = True
            async with self._semaphore:
                run.status = "working"
                if self._on_progress:
                    self._on_progress(run.run_id, run.agent_name, "working", None)
                project_ctx = self._project_ctx
                notes_ctx = self._project_ctx
                if run.branch_name:
                    repo_root = str(self._project_ctx.root)
                    assert run.planned_worktree_path
                    wt_dir = str(self._project_ctx.root / run.planned_worktree_path)
                    if live:
                        # Read after the lock. An earlier turn may have created it.
                        base_branch = live.creation_commit
                        live.setting_up = wt_dir
                        self._branch_revision += 1
                    borrowed = live.checkout if live else self._retained.get(run.branch_name)
                    try:
                        if borrowed:
                            await _off_loop(borrowed.verify)
                            checkout = borrowed
                        else:
                            checkout = await _off_loop(
                                add_worktree, repo_root, wt_dir, run.branch_name, base_branch
                            )
                    except Exception as e:
                        logger.exception("worktree add failed: run_id={}", run.run_id)
                        outcome = AgentRunOutcome(
                            "error", f"Worktree setup failed for {run.branch_name} at "
                            f"{run.planned_worktree_path}: {e}",
                            "worktree add failed", None,
                        )
                    else:
                        if live:
                            live.checkout = checkout
                            live.creation_commit = None
                            live.restored_branch = False
                        worktree_path = wt_dir
                        self._session_worktrees[wt_dir] = checkout
                        self._branch_revision += 1
                        project_ctx = self._inside(checkout)
                        run.start_commit = await asyncio.to_thread(
                            branch_head, repo_root, run.branch_name
                        )
                        # notes_ctx stays the parent so the note survives removal
                    finally:
                        if live:
                            live.setting_up = None
                            self._branch_revision += 1
                if run.stop_requested:
                    outcome = AgentRunOutcome("cancelled", "Stopped during setup.", "cancelled", None)
                if outcome is None:
                    runner = self._runner(
                        definition, live, project_ctx, worktree_path is not None,
                        track_tool=run.track_tool if live or worktree_path else None,
                        notes_ctx=notes_ctx,
                        record_denial=run.record_denial,
                        timeout=run.timeout if run.timeout is not None else self._agent_timeout,
                        run_id=run.run_id, generation=run.generation,
                        on_progress=self._on_progress,
                    )
                    run.worktree_path = run.planned_worktree_path
                    self._active[run.run_id] = runner
                    outcome = await runner.run(task)
        except asyncio.CancelledError:
            # The parent cancelled this task: `except Exception` below does not
            # catch that, so settle the run here or it stays `working` forever.
            if outcome is None:
                outcome = AgentRunOutcome(
                    "cancelled",
                    "Run cancelled: the parent task was cancelled before the agent finished.",
                    "cancelled", None,
                )
            raise
        except Exception:
            logger.exception("agent run crashed: run_id={}", run.run_id)
            if outcome is None:
                outcome = AgentRunOutcome(
                    "error", "Agent encountered an error.", "internal error", None
                )
        finally:
            self._active.pop(run.run_id, None)
            if run.stop_requested and (outcome is None or outcome.status != "cancelled"):
                outcome = AgentRunOutcome("cancelled", "Run stopped.", "cancelled", None)
            try:
                if worktree_path is not None:
                    owned = self._session_worktrees[worktree_path]
                    if run.worktree_path:
                        if run.tools_pending():
                            run.worktree_state = "pending"
                            self._settle(run, outcome)
                            await run.wait_for_tools()
                        outcome = await self._finalize_worktree(run, owned, outcome)
                    elif not borrowed and not live:
                        run.worktree_error = (await self._discard(owned)).error
                        if run.worktree_error:
                            self._retain(owned)
                if run.stop_requested and (outcome is None or outcome.status != "cancelled"):
                    outcome = AgentRunOutcome("cancelled", "Run stopped.", "cancelled", None)
                self._settle(run, outcome)
                if live:
                    await run.wait_for_tools()
            finally:
                if acquired and live:
                    live.lock.release()
                if run.worktree_state != "pending":
                    self._finalized(run)

    def _retain(self, checkout: Checkout) -> None:
        # Keep this mapping even while a temp run borrows the folder. The
        # separate branch claim prevents competing users until finalization.
        self._retained[checkout.branch] = checkout
        self._branch_revision += 1

    async def _finalize_worktree(
        self, run: AgentRun, checkout: Checkout, outcome: AgentRunOutcome | None,
    ) -> AgentRunOutcome | None:
        result = await _off_loop(measure, checkout, run.start_commit)
        self._branch_revision += 1
        run.measurement = result
        run.worktree_state = "unknown" if result.error else None
        run.worktree_error = result.error
        if not run.context_id and not result.error and not result.files:
            run.worktree_error = (await self._discard(checkout)).error
        if not run.context_id and (result.files or run.worktree_error):
            self._retain(checkout)
        if run.context_id or outcome is None or outcome.status != "done":
            return outcome
        if result.error:
            return AgentRunOutcome(
                "error", f"{outcome.content}\n{result.error}", result.error,
                outcome.note_path,
            )
        if result.commits == 0:
            detail = f"Agent made no commit on '{run.branch_name}'."
            if self._retained.get(checkout.branch) is checkout:
                detail += f" Worktree kept at {checkout.relative}."
            return AgentRunOutcome(
                "error", f"{outcome.content}\n{detail}",
                "no commit on branch", outcome.note_path,
            )
        return outcome

    def _finalized(self, run: AgentRun) -> None:
        """Release a temp claim only after its last tool and cleanup."""
        self._tasks.pop(run.run_id, None)
        if run.branch_name and self._branches.get(run.branch_name) is run:
            del self._branches[run.branch_name]
            self._branch_revision += 1
        run.finalized.set()

    def _settle(self, run: AgentRun, outcome: AgentRunOutcome | None) -> None:
        """Publish exactly once, including for tasks stopped before first entry."""
        if run.done_event.is_set():
            return
        if run.status == "queued":
            self._finalized(run)
        if outcome is not None:
            run.status = outcome.status
            run.result = outcome.content
            run.error = outcome.error
            run.note_path = outcome.note_path
            run.error_kind = outcome.error_kind
            if run.error_kind == "provider":
                run.result = (
                    f"Provider failed: {run.error}\nBring this problem to the user."
                    + (f"\n\n{run.result}" if run.result else "")
                )
                self._provider_failures[run.agent_name] = run.result
        if run.branch_name and not run.worktree_path:
            run.worktree_state = "not_started"
        run.finished_at = time.monotonic()
        emit_event(
            "agent", "agent_run",
            agent=run.agent_name,
            run_id=run.run_id,
            status=run.status,
            secs=run.working_time(now=run.finished_at),
            session_id=self._session_id,
        )
        run.done_event.set()
        logger.debug("agent done: run #{} agent='{}' status='{}' {}s",
                     run.run_id, run.agent_name, run.status,
                     run.working_time(now=run.finished_at))
        if run.generation == self._current_generation and outcome is not None:
            self._settled[run.agent_name] = outcome.status
        if self._on_complete is not None:
            try:
                self._on_complete(run.run_id, run)
            except Exception:
                logger.exception("on_complete callback failed")

    def run_label(self, run_id: int) -> str | None:
        """The '<prompt> · <task_id>' panel label for a run, or None. Loop-owned read."""
        run = self._runs.get(run_id)
        return run.panel_label() if run is not None else None

    def dispatch_details(
        self, run_id: int
    ) -> tuple[list[str], list[str], str | None]:
        """Use the preview from dispatch even if the queued run starts later."""
        run = self._runs[run_id]
        return run.warnings.copy(), run.permission_flags.copy(), run.context_id

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        runs = [r for r in self._runs.values() if r.generation == self._current_generation]
        runs.sort(key=lambda r: r.run_id, reverse=True)
        return [r.to_status_dict(now=now) for r in runs]

    def _result_payload(self, run: AgentRun) -> dict:
        """Full payload for a TERMINAL run; marks it drained. Never call on a working run."""
        if not run.drained:
            logger.debug("agent result drained: run #{} agent='{}' status='{}'",
                         run.run_id, run.agent_name, run.status)
        run.drained = True
        payload = {"run_id": run.run_id, "name": run.agent_name, "status": run.status,
                   "result": run.result, "note_path": run.note_path,
                   "working_time_s": run.working_time(now=time.monotonic()), "error": run.error}
        if denied := run.permission_denied():
            payload["permission_denied"] = denied
        if run.error_kind:
            payload["error_kind"] = run.error_kind
        if run.context_id:
            payload["context_id"] = run.context_id
        if run.task_id:
            payload["task_id"] = run.task_id
        if run.task_preview:
            payload["task_preview"] = run.task_preview
        if run.branch_name:
            payload["branch_name"] = run.branch_name
        payload.update(run.worktree_fields())
        return payload

    def read_result(self, run_id: int) -> dict | None:
        run = self._runs.get(run_id)
        if run is None or run.generation != self._current_generation:
            return None
        if run.status in ("queued", "working"):
            return run.to_status_dict(now=time.monotonic())   # NOT drained (finding 1)
        return self._result_payload(run)                       # terminal -> drains

    async def await_run(self, run_id: int, timeout_s: float) -> dict | None:
        run = self._runs.get(run_id)
        if run is None or run.generation != self._current_generation:
            return None
        if run.status in ("queued", "working"):
            capped = max(0.0, min(float(timeout_s), float(self._agent_timeout)))
            try:
                await asyncio.wait_for(run.done_event.wait(), timeout=capped)
            except asyncio.TimeoutError:
                return run.to_status_dict(now=time.monotonic())  # still pending, NOT drained
        if run.status in ("queued", "working"):
            return run.to_status_dict(now=time.monotonic())      # spurious wake; NOT drained
        return self._result_payload(run)                          # terminal -> drains

    def pending_nudge(self) -> list[AgentRun]:
        return [r for r in self._runs.values()
                if r.generation == self._current_generation
                and r.has_unread_result and not r.nudged]

    def mark_nudged(self, runs: list[AgentRun]) -> None:
        for r in runs:
            r.nudged = True

    def _stop_runs(self, runs: list[AgentRun]) -> tuple[list[int], list[int]]:
        cancelled, stopping = [], []
        for run in runs:
            rid = run.run_id
            if run.status == "queued":
                self._tasks[rid].cancel()
                self._settle(run, AgentRunOutcome(
                    "cancelled", "Run cancelled before it started.", "cancelled", None
                ))
                cancelled.append(rid)
            elif run.status == "working":
                run.stop_requested = True
                if runner := self._active.get(rid):
                    runner.cancel()
                stopping.append(rid)
        return cancelled, stopping

    def stop(self, name: str | None, run_id: int | None) -> dict | ToolError:
        """Stop by name across generations, or by one visible run number."""
        if (name is None) == (run_id is None):
            return ToolError("stop requires either name or run_id", "validation")
        if run_id is not None:
            run = self._runs.get(run_id)
            if run is None or (
                run.generation != self._current_generation
                and not (run.status == "working" and run.context_id in self._contexts)
            ):
                return ToolError(f"Unknown run #{run_id}", "validation")
            runs = [run]
        else:
            assert name is not None
            runs = [r for r in self._runs.values() if r.agent_name == name]
            if self.get_status(name) is None and not any(
                r.status in ("queued", "working") for r in runs
            ):
                return ToolError(f"Unknown agent {name!r}", "validation")
        cancelled, stopping = self._stop_runs(runs)
        payload: dict = {"cancelled": cancelled, "stopping": stopping}
        if not cancelled and not stopping:
            payload["message"] = "Nothing to stop."
        return payload

    @asynccontextmanager
    async def calling(self, wanted: Callable[[], bool]) -> AsyncIterator[None]:
        """Around one call of the agent tool, on the event loop. A compaction it started ends
        with it, however it ends."""
        turn = asyncio.current_task()
        call = AgentCall(wanted, self.clear_epoch, {
            live.identity: live.history.conversation.revision for live in self._contexts.values()
        }, turn, turn.cancelling() if turn else 0)
        token = agent_call.set(call)
        try:
            yield
        finally:
            agent_call.reset(token)
            call.over = True
            if call.task:
                await _end([call.task])

    def _wanted(self, call: AgentCall) -> bool:
        """Whether what this call asked for may still be done."""
        # A turn that was cancelled can only say so once it runs again.
        cancelled = call.turn is not None and call.turn.cancelling() > call.cancels
        return not (
            call.over or cancelled or self.draining or call.epoch != self.clear_epoch
        ) and call.wanted()

    def _in_use(self, live: LiveContext) -> str | None:
        """What works on this context or is about to let go of it."""
        history = live.history
        if any(self._releasing(owner, history.id) for owner in history.names):
            return "It has a destroy in progress."
        for run in self._runs.values():
            if run.context_id == history.id and not run.finalized.is_set():
                return f"It is in use by run #{run.run_id} of {run.agent_name} ({run.status})."
        return None

    def compact(
        self, name: str, context_id: str | None, call: AgentCall
    ) -> Callable[[], str] | ToolError:
        """Start to compact the kept contexts that ``destroy`` would let go of. MUST run on the
        event loop. The worker thread waits for the end in what this returns."""
        if self.draining:
            return ToolError("Agent session is closing or clearing", "execution")
        if not self._wanted(call):
            return ToolError("The compaction is not wanted any more", "execution")
        definition = self._definition(name, "compact")
        if isinstance(definition, ToolError):
            return definition
        selected = [
            live for key, live in self._contexts.items()
            if context_id in (None, key) and name in live.history.names
        ]
        if not selected:
            return ToolError(
                f"Agent {name!r} has no kept context" if context_id is None
                else f"Agent {name!r} does not own context {context_id}",
                "validation",
            )
        free, failures = [], {}
        for live in selected:
            why = self._in_use(live)
            if live.identity in self._compacting:
                why = "It has a compact in progress."
            elif why is None and live.lock.locked():
                why = "Its last run has not let go of it yet."
            elif call.revisions.get(live.identity) != live.history.conversation.revision:
                why = why or "It has changed since the call."
            if why:
                failures[live.history.id] = why
            else:
                free.append(live)
        # No await between these checks and the reservation.
        task = call.task = asyncio.create_task(self._compact(definition, free, failures, call))
        self._compacting |= dict.fromkeys((live.identity for live in free), task)
        ended = threading.Event()

        def release(_: asyncio.Task[str]) -> None:
            # Not in the task: one that is cancelled before its first step never gets there.
            for live in free:
                del self._compacting[live.identity]
            ended.set()

        def reply() -> str:
            ended.wait()
            if task.cancelled():
                return ToolError("The compaction was interrupted", "execution")
            return task.result()

        task.add_done_callback(release)
        return reply

    async def _compact(
        self, definition: AgentDefinition, contexts: list[LiveContext],
        failures: dict[str, str], call: AgentCall,
    ) -> str:
        """Compact them one after the other: a local server has room for one conversation."""
        done: dict[str, str] = {}
        for live in contexts:
            key, conversation = live.history.id, live.history.conversation
            covered = conversation.snapshot.covered
            try:
                outcome = await self._fold(definition, live, call)
            except Exception as exc:  # noqa: BLE001 - provider boundary of one context: whatever a driver, perhaps a plugin's, raises is that context's answer, and the next one goes on
                logger.opt(exception=True).warning("Agent context compaction failed")
                outcome = str(exc)
            if isinstance(outcome, Compaction):
                ended = done if outcome.status in (Status.DONE, Status.NOTHING) else failures
                ended[key] = outcome.line
                continue
            now, said = conversation.snapshot, "The context was not compacted."
            if now.covered > covered:  # a piece that was in place by then stays
                said = (
                    f"The compaction stopped part way, with the first {now.covered} of {len(now)} "
                    "messages compacted."
                )
            failures[key] = f"{said} {outcome}"
        text = json.dumps(
            {"contexts": done, **({"failures": failures} if failures else {})}, ensure_ascii=False
        )
        return ToolError(text, "execution") if failures else text

    async def _fold(
        self, definition: AgentDefinition, live: LiveContext, call: AgentCall
    ) -> Compaction | str:
        """Compact one context as the agent's next run would find it. A string says why not."""
        history, checkout, conversation = live.history, live.checkout, live.history.conversation
        revision = call.revisions[live.identity]
        lost: str | None = None

        def stopped() -> bool:
            """Asked before each request and each change: the call, and that the context, its
            conversation, its branch and its checkout are still what was taken."""
            return not (
                self._wanted(call)
                and lost is None
                and conversation.revision == revision
                and self._contexts.get(history.id) is live
                and live.identity in self._compacting
                and live.lock.locked()
                and live.checkout is checkout
                and (history.branch is None or self._branches.get(history.branch) is live)
                and self._in_use(live) is None
            )

        async def recheck() -> None:
            """Asked after each wait: the folder can go, and git let go of it, without a word to
            the registry."""
            nonlocal lost
            if checkout and not stopped():
                lost = await _off_loop(checkout.problem)

        async with live.lock:
            if history.branch and checkout is None:
                return (
                    f"Its branch {history.branch} has no checkout in this session. "
                    "The next run makes one."
                )
            await recheck()
            if not stopped():
                project_ctx = self._inside(checkout) if checkout else self._project_ctx
                runner = self._runner(definition, live, project_ctx, checkout is not None)
                target = conversation.snapshot.target
                compacting = runner.compact(stopped, recheck)
                # Only the agent's own change to another model is expected (R10).
                revision += conversation.snapshot.target != target
                outcome = await compacting
                if outcome.status is not Status.INTERRUPTED:
                    return outcome
            if lost:
                return f"Its checkout cannot be used: {lost}"
            return "The compaction was interrupted."

    async def _drop_context(
        self, history: AgentContext, counts: dict[str, int] | None = None,
    ) -> str | None:
        """Only give up ownership once both checkout and scratch are released."""
        live = self._contexts[history.id]
        if live.checkout:
            removed = await self._discard(live.checkout, inspect=True)
            if removed.error:
                return f"Context {history.id}: {removed.error}"
            if counts is not None and removed.uncommitted is not None:
                counts[history.id] = removed.uncommitted
            live.checkout = None
        try:
            await _off_loop(history.remove_scratch, self._project_ctx.scratch_dir)
        except OSError as exc:
            return f"Cannot remove scratch for {history.id}: {exc}"
        if history.branch:
            self._branches.pop(history.branch, None)
            self._branch_revision += 1
        del self._contexts[history.id]
        return None

    async def destroy(self, name: str, context_id: str | None = None) -> dict | ToolError:
        """Drain the selected runs before releasing this agent's references."""
        if self.draining:
            return ToolError("Agent session is closing or clearing", "execution")
        if any(
            owner == name and (context_id is None or key in (None, context_id))
            for owner, key in self._destroying
        ):
            return ToolError(f"Agent {name!r} has a destroy in progress", "execution")
        histories = [
            live.history for key, live in self._contexts.items()
            if (context_id is None or key == context_id) and name in live.history.names
        ]
        if context_id is not None and not histories:
            return ToolError(
                f"Agent {name!r} does not own context {context_id}", "validation"
            )
        for history in histories:
            if self._contexts[history.id].identity in self._compacting:
                return ToolError(
                    f"Context {history.id} has a compact in progress", "execution"
                )
        runs = [
            run for run in self._runs.values()
            if run.agent_name == name and (context_id is None or run.context_id == context_id)
        ]
        if not histories and self.get_status(name) is None and not any(
            run.status in ("queued", "working") for run in runs
        ):
            return ToolError(f"Unknown agent {name!r}", "validation")

        scope = (name, context_id)
        self._destroying.add(scope)
        self._destroy_idle.clear()
        try:
            self._stop_runs(runs)
            waiter = asyncio.current_task()
            assert waiter is not None
            self._destroy_waiters.add(waiter)
            try:
                for run in runs:
                    await run.done_event.wait()
                    await run.wait_for_tools()
                    await run.finalized.wait()
            finally:
                self._destroy_waiters.discard(waiter)

            # No await between the shutdown check and committing to removal.
            # Once filesystem cleanup starts it cannot safely be cancelled.
            if self._closing:
                return ToolError("Agent session is closing", "execution")
            dropped = []
            shared = []
            counts: dict[str, int] = {}
            failures = {}
            for history in histories:
                # Another owner may have left while we drained. The last
                # release guards the id through the entire filesystem operation.
                if history.names == {name}:
                    failure = await self._drop_context(history, counts)
                    if failure:
                        failures[history.id] = failure
                        continue
                    dropped.append(history.id)
                history.names.remove(name)
                if history.names:
                    shared.append({"id": history.id, "agents": sorted(history.names)})
            if context_id is None and not failures:
                self.catalog.remove_session(name)
            reply: dict = {"dropped": dropped}
            if shared:
                reply["shared"] = shared
            if counts:
                reply["uncommitted"] = counts
            if failures:
                reply["failures"] = failures
                return ToolError(json.dumps(reply), "execution")
            if not histories:
                reply["message"] = f"Agent {name!r} had no context references."
            return reply
        finally:
            self._destroying.remove(scope)
            if not self._destroying:
                self._destroy_idle.set()

    def restore_session(
        self, contexts: list[AgentContext], agents: list[AgentDefinition]
    ) -> None:
        """Initialize a fresh registry before tools and prompts are selected."""
        self.catalog.restore_session(agents)
        for history in contexts:
            history.restore_scratch(self._project_ctx.scratch_dir)
            live = LiveContext(history, restored_branch=history.branch is not None)
            self._contexts[history.id] = live
            if history.branch:
                self._branches[history.branch] = live
                self._branch_revision += 1

    async def finish_session(self) -> tuple[list[AgentContext], list[AgentDefinition]]:
        """Settle turns while the loop is alive. Quit leaves scratch in place."""
        self._closing = True
        for waiter in self._destroy_waiters:
            waiter.cancel()
        await self.stop_and_settle()
        # Cancelled waiters release their scopes in finally. A destroy already
        # removing scratch must finish its bookkeeping before the snapshot.
        await self._destroy_idle.wait()
        busy = {
            run.worktree_path for run in self._runs.values()
            if not run.finalized.is_set()
        }
        for checkout in list(self._session_worktrees.values()):
            if checkout.relative not in busy:
                removal = await self._discard(checkout)
                if removal.error:
                    self._exit_failures[checkout.path] = removal.error
        return (
            [live.history.copy() for live in self._contexts.values()],
            copy.deepcopy(self.catalog.session_definitions()),
        )

    async def stop_and_settle(self) -> None:
        """Close admission, end the compactions and settle every generation without waiting on
        tools."""
        self.draining = True
        runs = list(self._runs.values())
        self._stop_runs(runs)
        await _end(self._compacting.values())
        for run in runs:
            await run.done_event.wait()

    async def clear_session(self) -> ToolError | None:
        """Reset session-owned state after all users of its scratch have left."""
        self.clear_epoch += 1
        try:
            await self.stop_and_settle()
            await self._destroy_idle.wait()
            for run in self._runs.values():
                await run.wait_for_tools()
                await run.finalized.wait()
            failures = []
            for live in list(self._contexts.values()):
                if failure := await self._drop_context(live.history):
                    failures.append(failure)
            if not failures:
                self.catalog.clear_session()
            self.clear_provider_blocks()
            if failures:
                return ToolError("\n".join(failures), "execution")
            return None
        finally:
            self.draining = self._closing

    def cancel(self, name: str) -> bool:
        """Compatibility adapter for /agent cancel."""
        queued, working = self._stop_runs(
            [r for r in self._runs.values() if r.agent_name == name]
        )
        cancelled = queued + working
        if cancelled:
            logger.debug("cancel: agent='{}' cancelled {} instance(s): {}",
                         name, len(cancelled), cancelled)
        else:
            logger.debug("cancel: agent='{}' — no running/queued instances", name)
        return len(cancelled) > 0

    def _remove_owned(self, checkout: Checkout, inspect: bool = False) -> Removal:
        """Common guard for run cleanup, context release and exit."""
        worktree_path = checkout.path
        try:
            return checkout.remove(inspect=inspect)
        except Exception:
            logger.exception("worktree cleanup failed: {}", worktree_path)
            return Removal(f"Worktree cleanup failed: {worktree_path}")

    def _forget(self, checkout: Checkout) -> None:
        if self._session_worktrees.get(checkout.path) is checkout:
            del self._session_worktrees[checkout.path]
            if self._retained.get(checkout.branch) is checkout:
                del self._retained[checkout.branch]
            self._branch_revision += 1

    async def _discard(self, checkout: Checkout, *, inspect: bool = False) -> Removal:
        result = await _off_loop(self._remove_owned, checkout, inspect)
        if result.error is None:
            self._forget(checkout)
        return result

    def cleanup_after_loop(self, *, retry: bool = False) -> list[str]:
        """Finish deferred checkouts once the event loop and executor have exited.

        A finalizer cancelled while awaiting a worker still has a pending result.
        Git operations already handed to the executor are joined by _off_loop.
        On exceptional shutdown, leave a busy path for the exit backstop.
        """
        if retry:
            self._exit_failures.clear()
        for checkout in list(self._session_worktrees.values()):
            if checkout.path in self._exit_failures:
                continue
            pending = [
                run for run in self._runs.values()
                if run.planned_worktree_path == checkout.relative
                and not run.finalized.is_set()
            ]
            if any(
                run.tools_pending()
                or (run.run_id in self._tasks and not self._tasks[run.run_id].done())
                for run in pending
            ):
                self._exit_failures[checkout.path] = f"Still in use: {checkout.relative}"
                continue
            for run in pending:
                if run.worktree_state == "pending" and run.measurement is None:
                    run.measurement = measure(checkout, run.start_commit)
                    self._branch_revision += 1
                    run.worktree_error = run.measurement.error
                    run.worktree_state = "unknown" if run.worktree_error else None
                self._finalized(run)
            removal = self._remove_owned(checkout)
            if removal.error:
                self._exit_failures[checkout.path] = removal.error
            else:
                self._forget(checkout)
        return list(self._exit_failures.values())

    def _prune_session_worktrees(self) -> None:
        """One-shot cleanup and last retry of paths reported by the TUI."""
        self.cleanup_after_loop(retry=True)

    def clear_provider_blocks(self) -> None:
        """Only a new user input can lift a provider failure."""
        self._provider_failures.clear()

    def reset_settled(self) -> None:
        """Clear the settled tracker. Call on new user message cycle."""
        self._settled = {}

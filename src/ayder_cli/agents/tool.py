"""Agent tool — discover and delegate to specialized agents.

Provides the dynamic ToolDefinition and sync handler factory for the consolidated
agent(action=...) tool. Handlers are sync because they run inside
asyncio.to_thread() in the tool execution pipeline.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.registry import _LOOP_ANSWER_MARGIN_S, RegistryLoopTimeout
from ayder_cli.agents.worktree import BranchBinding, check_branch
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.tools.definition import ToolDefinition, parallel_safe_when

if TYPE_CHECKING:
    from ayder_cli.agents.registry import AgentRegistry
    from ayder_cli.tools.registry import ToolRegistry

_AGENT_USAGE = "\n".join([
    "\n## Agent Delegation",
    "",
    'Configured specialized agents may be available. Use `agent(action="list")` '
    "to discover exact names before dispatching. Each runs in the background with "
    "its own LLM.",
    "",
    "When the work is a task file under `.ayder/tasks/`, pass its `task_id` (e.g. "
    '`TASK-003`) and a `branch_name` to `agent(action="call", ...)` — the harness '
    "resolves the id, fails fast if it doesn't exist, and hands the agent the task "
    "file itself, so you need not paste the task body into `task`.",
    "",
    "Pass context_id to continue a conversation, even with another agent. "
    "Omit branch_name to use its original location. Calls on the same context queue. "
    "A preserved call without an id starts a new conversation. Its context_id is returned "
    "with the run. A temp call discards its conversation at the end. "
    "Omit context to use the agent's default.",
    "",
    "Use stop with name to stop all runs of an agent or run_id for one run. "
    "Queued runs cancel immediately. Collect working runs after they settle.",
    "Use destroy with name and context_id to release one conversation. Omit "
    "context_id to stop all runs and remove the session agent. Project files "
    "stay intact. The last release deletes the conversation and its scratch.",
    "",
    "**You pull results — they are not delivered automatically.** "
    '`agent(action="call", name=…, task=…)` returns a run id (and echoes the task '
    'it bound the run to). Use `agent(action="status")` to see what is working/done, '
    'and `agent(action="read_result", run_id=…)` to collect a finished one. To wait '
    'for an agent, call `agent(action="read_result", run_id=…, wait=true, '
    'timeout_s=…)` instead of polling in a loop.',
    "",
    "Every run's status and result carry the `task_id` / `task_preview` they were "
    "dispatched with. Check it against what you asked for: if the deliverable discusses "
    "a different task, the agent wandered — discard it and re-dispatch.",
    "",
    "Each finished run has a best-effort `note_path` to its full saved deliverable; "
    "if a result has scrolled out of context, `read_file` that path instead of "
    "re-dispatching. If you end your turn with results unread, you will be nudged "
    "once to collect them.",
    "",
    "**Rules:** dispatch the same agent multiple times if useful; only use an agent "
    "whose specialty matches. Bring provider failures to the user. For other failures, "
    "adjust the task or call and retry when appropriate.",
])

AGENT_TOOL_DEFINITION = ToolDefinition(
    name="agent",
    description=(
        "Discover and delegate to specialized background agents. Single tool, "
        "dispatched on `action`: list (configured agents), call (dispatch one; "
        "returns a run id immediately), status (your runs this turn), read_result "
        "(collect a finished run by run_id; set wait=true to block up to timeout_s). "
        "Use stop to interrupt runs and destroy to release conversations. "
        "You PULL results — they are not pushed. When the work is a task file under "
        ".ayder/tasks/, pass its task_id and the harness hands the agent the file itself."
    ),
    description_template="agent `{action}`",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["call", "list", "status", "read_result", "stop", "destroy"],
                "description": (
                    "list: enumerate configured agents. call: dispatch `name` with "
                    "`task` (+ optional task_id/branch_name/timeout_s). status: list your "
                    "runs. stop: stop by name or run_id. destroy: release by name "
                    "and optional context_id. read_result: collect `run_id` (optionally wait)."
                ),
            },
            "name": {
                "type": "string",
                "description": "[call, stop, destroy] Exact agent name from action=list.",
            },
            "task": {
                "type": "string",
                "description": (
                    "[call] The agent's new user turn. Optional "
                    "ONLY when task_id is given; otherwise concrete and non-empty: what to do, "
                    "the files/branch, the acceptance criteria."
                ),
            },
            "context": {
                "type": "string",
                "enum": ["temp", "preserved"],
                "description": "[call] Override the agent's context default.",
            },
            "context_id": {
                "type": "string",
                "description": (
                    "[call] Continue a kept context (never temp). "
                    "[destroy] Release only this id."
                ),
            },
            "task_id": {
                "type": "string",
                "description": (
                    "[call] Optional task this implements, e.g. 'TASK-003' (or '3'). Resolved "
                    "against .ayder/tasks/ and FAILS FAST if missing; on resolution the file is "
                    "embedded in the agent's prompt."
                ),
            },
            "branch_name": {
                "type": "string",
                "description": (
                    "[call] Local branch for an isolated Git worktree, e.g. "
                    "'agent/add-auth'. The harness creates it if missing."
                ),
            },
            "base_branch": {
                "type": "string",
                "description": (
                    "[call] Starting commit for a new branch only "
                    "(default: the repo's detected default branch)."
                ),
            },
            "run_id": {
                "type": "integer",
                "description": "[read_result, stop] The run id from action=call / action=status.",
            },
            "wait": {
                "type": "boolean",
                "description": "[read_result] Block until the agent finishes (default false).",
            },
            "timeout_s": {
                "type": "integer",
                "description": (
                    "[call] Max seconds the agent may run before it is timed out "
                    "(default: the configured agent_timeout). Raise it for long "
                    "spec / plan / review tasks, and after a timeout failure re-dispatch "
                    "with a larger value. [read_result] Max seconds to block when "
                    "wait=true (default 60)."
                ),
            },
        },
        "required": ["action"],
    },
    permission="r",
    refuse_repaired=lambda args: str(args.get("action", "")).strip().lower()
    in ("stop", "destroy"),
    parallel_safe=parallel_safe_when("action", "list", "status", "read_result"),
    tags=("agents",),
    max_result_chars=0,
    system_prompt=_AGENT_USAGE,
)


def register_agent_tool(
    tools: ToolRegistry,
    registry: AgentRegistry,
    tags: frozenset[str] | None,
    enabled: bool,
) -> frozenset[str] | None:
    """Always register both main-session handlers. Only filtered sessions need a visibility tag."""
    tools.register_dynamic_tool(AGENT_TOOL_DEFINITION, create_agent_handler(registry))
    tools.register_dynamic_tool(
        CREATE_AGENT_TOOL_DEFINITION, make_create_agent_handler(registry)
    )
    if tags is not None and enabled:
        return tags | {"agents"}
    return tags


# Terminal statuses that mean the run failed; collecting one is a ToolError.
_FAILED_STATUSES = ("error", "timeout", "cancelled", "refused")


REPORT_OUTCOME = ToolDefinition(
    name="report_outcome",
    description=(
        "Report refused if the task requires something you cannot do, or error "
        "if you cannot complete it. Follow with your final message."
    ),
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["refused", "error"]},
            "reason": {"type": "string", "description": "Why you cannot finish."},
        },
        "required": ["status", "reason"],
    },
    system_prompt=(
        "\nIf the task requires a tool or permission you lack, call report_outcome "
        "with status refused and a reason, then give your final answer. "
        "Use status error for other failures.\n"
    ),
)


@dataclass
class OutcomeRecorder:
    """One agent run's last valid report, independent of the turn outcome."""

    status: str | None = None
    reason: str = ""

    def record(self, status: str, reason: str) -> ToolSuccess | ToolError:
        if status not in ("refused", "error"):
            return ToolError("Status must be refused or error.", "validation")
        self.status, self.reason = status, reason
        return ToolSuccess("Outcome recorded. End with your final message now.")


def create_agent_handler(registry: AgentRegistry) -> Callable[..., str]:
    """Sync dispatcher for the consolidated `agent` tool.

    Routes `action` to the existing registry entry points. Runs in a worker
    thread: loop-owned reads go through registry._on_loop(); the read_result
    wait path uses run_coroutine_threadsafe so the loop keeps running.
    """

    def handle_agent(
        *,
        action: str,
        name: str | None = None,
        task: str = "",
        task_id: str | None = None,
        context: str | None = None,
        context_id: str | None = None,
        branch_name: str | None = None,
        base_branch: str | None = None,
        run_id: int | None = None,
        wait: bool = False,
        timeout_s: int | None = None,
    ) -> str:
        """Every registry read can time out; say so as a ToolError."""
        try:
            return _handle_agent(
                action=action, name=name, task=task, task_id=task_id,
                context=context, context_id=context_id,
                branch_name=branch_name, base_branch=base_branch,
                run_id=run_id, wait=wait, timeout_s=timeout_s,
            )
        except RegistryLoopTimeout as exc:
            if (action or "").strip().lower() == "call":
                return ToolError(
                    f"Error: {exc}; the dispatch may have gone through. Check "
                    'agent(action="status") before dispatching again.',
                    "execution",
                )
            return ToolError(
                f"Error: {exc}; the event loop may be busy or shutting down. Retry.",
                "execution",
            )

    def _handle_agent(
        *,
        action: str,
        name: str | None = None,
        task: str = "",
        task_id: str | None = None,
        context: str | None = None,
        context_id: str | None = None,
        branch_name: str | None = None,
        base_branch: str | None = None,
        run_id: int | None = None,
        wait: bool = False,
        timeout_s: int | None = None,
    ) -> str:
        act = (action or "").strip().lower()

        if act == "list":
            return json.dumps(
                registry._on_loop(registry.list_payload), indent=2
            )

        if act == "status":
            return json.dumps(
                {"agents": registry._on_loop(lambda: registry.snapshot())}, indent=2
            )

        if act == "call":
            if not name:
                return ToolError(
                    "Error: action=call requires `name` "
                    '(use agent(action="list") to discover names).',
                    "validation",
                )
            branch = (branch_name or "").strip() or None
            base = (base_branch or "").strip() or None
            binding = None
            if branch or context_id is not None:
                binding = registry._on_loop(
                    lambda: registry.branch_binding(context_id, branch)
                )
            while True:
                checked = None
                if isinstance(binding, ToolError):
                    return binding
                if binding is not None:
                    try:
                        checked = check_branch(binding, base)
                    except (ValueError, OSError, subprocess.SubprocessError) as exc:
                        fresh = registry._on_loop(
                            lambda: registry.branch_binding(context_id, branch)
                        )
                        if (isinstance(fresh, BranchBinding) and fresh == binding
                                and fresh.revision != binding.revision):
                            binding = fresh
                            continue
                        return ToolError(f"Branch check failed: {exc}", "validation")
                result = registry._on_loop(
                    lambda: registry.create_run(
                        name, task, task_id=task_id,
                        context=context, context_id=context_id,
                        branch_name=branch, base_branch=base, checked=checked,
                        timeout=timeout_s,
                    )
                )
                if not isinstance(result, BranchBinding):
                    break
                binding = result
            if isinstance(result, int):
                label = registry._on_loop(lambda: registry.run_label(result))
                warnings, flags, key = registry._on_loop(
                    lambda: registry.dispatch_details(result)
                )
                location = notice = ""
                if checked and checked.binding.branch:
                    path, notice = registry._on_loop(lambda: registry.branch_details(result))
                    location = f", worktree {path}"
                permissions = f" Permissions: {', '.join(flags)}." if flags else ""
                details = " ".join(warnings)
                kept = f" on context {key} (kept)" if key else ""
                bound = f" for {label}" if label else ""
                return (
                    f"Dispatched '{name}' as run #{result}{bound}{kept}{location}. "
                    f'Poll with agent(action="status"); collect with '
                    f'agent(action="read_result", run_id={result}).'
                    + notice
                    + permissions
                    + (f" {details}" if details else "")
                )
            return result

        if act == "stop":
            reply = registry._on_loop(lambda: registry.stop(name, run_id))
            return reply if isinstance(reply, ToolError) else json.dumps(reply)

        if act == "destroy":
            if not isinstance(name, str) or not name or run_id is not None:
                return ToolError("destroy requires name and accepts no run_id", "validation")
            # Bound only the handoff. A started tool may need arbitrarily
            # long to finish before its scratch directory can be removed.
            future = registry._on_loop(
                lambda: asyncio.run_coroutine_threadsafe(
                    registry.destroy(name, context_id), asyncio.get_running_loop()
                )
            )
            reply = future.result()
            return reply if isinstance(reply, ToolError) else json.dumps(reply)

        if act == "read_result":
            if run_id is None:
                return ToolError(
                    json.dumps({"error": "action=read_result requires run_id."}), "validation"
                )
            if wait:
                wait_s = timeout_s if timeout_s is not None else 60
                payload = None
                if registry._loop is not None:
                    future = asyncio.run_coroutine_threadsafe(
                        registry.await_run(run_id, wait_s), registry._loop
                    )
                    limit = wait_s + _LOOP_ANSWER_MARGIN_S
                    try:
                        payload = future.result(timeout=limit)
                    except TimeoutError:
                        future.cancel()
                        return ToolError(
                            f"Error: the agent registry did not answer within {limit} s; "
                            "the event loop may be busy or shutting down. Retry read_result.",
                            "execution",
                        )
            else:
                payload = registry._on_loop(lambda: registry.read_result(run_id))
            if payload is None:
                return ToolError(
                    json.dumps({"error": f"No agent run #{run_id} in this conversation."}),
                    "validation",
                )
            text = json.dumps(payload, indent=2)
            if payload.get("status") in _FAILED_STATUSES:
                return ToolError(text, "execution")
            return text

        return ToolError(
            json.dumps(
                {"error": f"Unknown action '{action}'. Valid: call, list, status, read_result, stop, destroy."}
            ),
            "validation",
        )

    return handle_agent


def make_create_agent_handler(registry: AgentRegistry) -> Callable[..., str]:
    """Bind session creation to the same loop-owned catalog as dispatch."""

    dispatch = create_agent_handler(registry)

    def create_agent(
        *,
        name: str,
        description: str,
        system_prompt: str,
        provider: str | None = None,
        model: str | None = None,
        tools: list[str] | None = None,
        deny_tools: list[str] | None = None,
        context: str = "temp",
        replace: bool = False,
        save: bool = False,
        task: str | None = None,
    ) -> str:
        if not description.strip():
            return ToolError("Missing description", "validation")
        if not system_prompt.strip():
            return ToolError("Missing system_prompt", "validation")
        try:
            item = AgentDefinition.from_fields(
                name,
                name=name,
                description=description,
                system_prompt=system_prompt,
                provider=provider,
                model=model,
                tools=tools,
                deny_tools=deny_tools,
                context=context,
            )
            registry._on_loop(
                lambda: registry.create_definition(item, replace=replace, save=save)
            )
        except ValueError as exc:
            return ToolError(str(exc), "validation")
        except RegistryLoopTimeout as exc:
            return ToolError(f"{exc}. Check the agent list before retrying.", "execution")
        except OSError as exc:
            return ToolError(f"Cannot save {name}.md: {exc.strerror}", "execution")
        source = "project" if save else "session"
        created = f"Created {source} agent '{name}'."
        if task is None:
            return ToolSuccess(created)
        result = dispatch(action="call", name=name, task=task)
        reply = f"{created}\n{result}"
        if isinstance(result, ToolError):
            return ToolError(reply, result.category)
        return ToolSuccess(reply)

    return create_agent


CREATE_AGENT_TOOL_DEFINITION = ToolDefinition(
    name="create_agent",
    description="Define a session agent, optionally save it and give it a task.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Letters, digits, _ or -."},
            "description": {"type": "string", "description": "When to use the agent."},
            "system_prompt": {"type": "string", "description": "The agent's role."},
            "provider": {"type": "string", "description": "Configured profile name."},
            "model": {"type": "string", "description": "Override the profile model."},
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Allow these tool names or * patterns.",
            },
            "deny_tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Deny these names or * patterns after allowing tools.",
            },
            "context": {"type": "string", "enum": ["temp", "preserved"]},
            "save": {"type": "boolean", "description": "Write a new project file."},
            "replace": {"type": "boolean", "description": "Replace a session agent."},
            "task": {"type": "string", "description": "Dispatch this task immediately."},
        },
        "required": ["name", "description", "system_prompt"],
    },
    tags=("agents",),
    permission=lambda args: "w" if args.get("save") is True else "r",
    system_prompt=(
        "\n## Creating agents\n"
        "Use create_agent to define a specialist for this session. Check names and "
        "provider profiles with agent(action=\"list\"). Supply the full role in "
        "system_prompt. Omit provider and model to inherit session defaults. "
        "Use replace=true to redefine a session agent. Save a new project file "
        "with save=true only when requested. Existing files cannot be replaced. "
        "Pass a concrete task to dispatch immediately, or call the agent later. "
        "If dispatch is refused after creation, the agent still exists.\n"
    ),
)

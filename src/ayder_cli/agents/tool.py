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
from ayder_cli.agents.registry import _LOOP_ANSWER_MARGIN_S, RegistryLoopTimeout, agent_call
from ayder_cli.agents.worktree import BranchBinding, check_branch
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.tools.definition import ToolDefinition, parallel_safe_when

if TYPE_CHECKING:
    from ayder_cli.agents.registry import AgentRegistry
    from ayder_cli.tools.registry import ToolRegistry

_AGENT_USAGE = """
## Agent runs

Every main session has `agent` and `create_agent`, even with filtered tags.
Both require read access except when saving a new role. Background agents
have their own model, inherit session limits and cannot delegate.

- list returns agents, profiles and any permission flags or folder problems.
- call takes an exact name and a nonempty task, a task_id, or both. The
  harness embeds the matching file from .ayder/tasks/ and rejects unknown
  task IDs. The reply identifies the run and any kept context.
  The role sets the default context. An existing context_id conflicts with
  explicit context="temp" or a different branch_name. The run limit defaults
  to agent_timeout. A timeout_s override is clamped to 1–3600 seconds.
- status lists runs with IDs, assignments, states and unread-result flags.
- read_result takes run_id. It returns the current state or the finished result
  with any error and saved note_path. The default is wait=false. With
  wait=true, timeout_s limits the wait (default 60 seconds).
- stop takes either run_id or name. It returns cancelled and stopping IDs.
- compact takes name and optionally context_id. The agent's own model writes a
  summary that takes the place of the messages in each idle kept context. The
  reply comes when that is done, with the tokens before and after, or why a
  context was left as it is: one that a run, destroy or compact holds, or whose
  branch has no checkout yet. The list shows the tokens, ~ marks an estimate.
- destroy takes name and optionally context_id. It returns dropped contexts,
  any remaining owners, discarded file counts and cleanup failures.
"""

AGENT_TOOL_DEFINITION = ToolDefinition(
    name="agent",
    description="Background agent discovery, dispatch, results and lifecycle.",
    description_template="agent `{action}`",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["call", "list", "status", "read_result", "stop", "compact", "destroy"],
                "description": "Operation on the catalog, runs or kept contexts.",
            },
            "name": {
                "type": "string",
                "description": "[call, stop, compact, destroy] Exact agent name from action=list.",
            },
            "task": {
                "type": "string",
                "description": "[call] New instructions, optional with a task_id.",
            },
            "context": {
                "type": "string",
                "enum": ["temp", "preserved"],
                "description": "[call] Context mode for a new conversation.",
            },
            "context_id": {
                "type": "string",
                "description": "[call, compact, destroy] ID of a preserved conversation.",
            },
            "task_id": {
                "type": "string",
                "description": "[call] Project task identifier, e.g. TASK-003 or 3.",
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
                    "[call] Starting point for a new branch only."
                ),
            },
            "run_id": {
                "type": "integer",
                "description": "[read_result, stop] The run id from action=call / action=status.",
            },
            "wait": {
                "type": "boolean",
                "description": "[read_result] Whether to wait for completion.",
            },
            "timeout_s": {
                "type": "integer",
                "description": "[call] Run limit. [read_result] Wait limit. Both in seconds.",
            },
        },
        "required": ["action"],
    },
    permission="r",
    refuse_repaired=lambda args: str(args.get("action", "")).strip().lower()
    in ("stop", "compact", "destroy"),
    parallel_safe=parallel_safe_when("action", "list", "status", "read_result"),
    tags=("agents",),
    max_result_chars=0,
    system_prompt=_AGENT_USAGE,
)


def register_agent_tool(tools: ToolRegistry, registry: AgentRegistry) -> None:
    """Bind both agent tools to the main session."""
    tools.register_dynamic_tool(
        AGENT_TOOL_DEFINITION, create_agent_handler(registry), around=registry.calling
    )
    tools.register_dynamic_tool(
        CREATE_AGENT_TOOL_DEFINITION, make_create_agent_handler(registry)
    )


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
                registry._on_loop(registry.list_payload), indent=2, ensure_ascii=False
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

        if act == "compact":
            if not isinstance(name, str) or not name or run_id is not None:
                return ToolError("compact requires name and accepts no run_id", "validation")
            asked = agent_call.get()
            try:
                reply = registry._on_loop(lambda: registry.compact(name, context_id, asked))
            except RegistryLoopTimeout:
                asked.over = True  # what is on its way to the loop, or there already, is too late
                raise
            return reply if isinstance(reply, ToolError) else reply()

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
                {"error": f"Unknown action '{action}'. Valid: call, list, status, read_result, stop, compact, destroy."}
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
    description="Creates a session or project role with optional dispatch.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Letters, digits, _ or -."},
            "description": {"type": "string", "description": "When to use the agent."},
            "system_prompt": {"type": "string", "description": "The agent's role."},
            "provider": {"type": "string", "description": "Configured profile name."},
            "model": {"type": "string", "description": "Model override for the profile."},
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Allowed tool names or * patterns.",
            },
            "deny_tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Excluded tool names or * patterns.",
            },
            "context": {"type": "string", "enum": ["temp", "preserved"]},
            "save": {"type": "boolean", "description": "Creates a project file."},
            "replace": {"type": "boolean", "description": "Replaces a session agent."},
            "task": {"type": "string", "description": "Task for immediate dispatch."},
        },
        "required": ["name", "description", "system_prompt"],
    },
    tags=("agents",),
    permission=lambda args: "w" if args.get("save") is True else "r",
    system_prompt="""
## Creating agents

create_agent requires a name, a short description and the full role in
system_prompt. Names contain ASCII letters, digits, _ or - and exclude list,
cancel, stop and destroy. The default is a session role with temp context.
The provider field selects a profile (default current). The model field
overrides its model. The optional tools list accepts names or * patterns.
Omission allows all available tools. The deny_tools list removes matches.

replace=true can redefine a visible session role. save=true requires write
permission and creates a new project file. Neither option overwrites project
or user definitions, even broken ones. A project sharing the user agents
folder cannot save there. The reply identifies the created role and includes
the dispatch response if task was supplied. Dispatch failure leaves the role
in place.
""",
)

"""Tool execution engine — the full execution pipeline.

Extracted from tools/registry.py. Single responsibility: run a tool function
through the complete pipeline (JSON parse → normalize → hooks →
dependency injection → execute → post-hooks).

Schema validation is handled upstream by ValidationAuthority → SchemaValidator.
"""

import inspect
import json
import time
from typing import Any, Callable, Optional

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.result import ToolError, ToolResult
from ayder_cli.log import get_logger
from ayder_cli.tools.hooks import HookManager, ToolExecutionResult, ToolExecutionStatus
from ayder_cli.tools.normalization import normalize_arguments

logger = get_logger("tool")


# ---------------------------------------------------------------------------
# Execution pipeline
# ---------------------------------------------------------------------------


_INJECTED_PARAMS = frozenset(
    {"project_ctx", "process_manager", "app", "skill_scope", "web_state", "read_facts",
     "read_conversation"}
)


def execute_tool(
    tool_name: str,
    arguments: Any,
    tool_func: Optional[Callable],
    hook_manager: HookManager,
    project_ctx: ProjectContext,
    process_manager: Any = None,
    app: Any = None,
    skill_scope: Any = None,
    web_state: Any = None,
    read_facts: Optional[Callable[[], Any]] = None,
    read_conversation: Optional[Callable[[], Any]] = None,
) -> ToolResult:
    """Execute a tool through the full pipeline.

    Pipeline:
    1. Parse JSON arguments (if passed as string).
    2. Normalize arguments (aliases, path resolution, type coercion).
    3. Check tool_func is not None — returns "Unknown tool" error if None.
    4. Run pre-execute callbacks (failures logged, not raised).
    5. Run middlewares (PermissionError re-raised; others logged).
    6. Inject dependencies via signature inspection.
    7. Execute with timing.
    8. Run post-execute callbacks (failures logged, not raised).
    9. Return result.

    Schema validation is handled upstream by ValidationAuthority → SchemaValidator
    before this function is called.

    Args:
        tool_name: Registered tool name.
        arguments: dict or JSON string.
        tool_func: The resolved callable (may be None for unknown tools).
        hook_manager: Manages middleware and callbacks.
        project_ctx: Project context for path sandboxing.
        process_manager: Optional process manager injected for shell tools.
        app: Optional TUI app handle, for a tool that asks for it.
        web_state: Optional per-agent fetch_web state (cookie jar, scratch dir).
        read_facts: Optional reader of the session's model limits and last reply.
        read_conversation: Optional reader of the session's conversation.

    Returns:
        ``ToolSuccess`` or ``ToolError``.
    """
    # Step 1: Parse JSON string arguments
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments)
        except json.JSONDecodeError:
            return ToolError(
                f"Error: Invalid JSON arguments for {tool_name}", "validation"
            )
    else:
        args = dict(arguments)

    # Step 2: Normalize (aliases, paths, type coercion)
    try:
        args = normalize_arguments(tool_name, args, project_ctx)
    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")

    # Step 3: Check tool function exists
    if tool_func is None:
        return ToolError(f"Error: Unknown tool '{tool_name}'", "validation")

    # Step 4: Pre-execute callbacks
    hook_manager.run_pre_callbacks(tool_name, args)

    # Step 5: Middlewares (PermissionError propagates)
    hook_manager.run_middlewares(tool_name, args)

    # Step 6: Dependency injection
    sig = inspect.signature(tool_func)
    call_args = args.copy()
    # Names supplied by the harness, not by the model — excluded from the
    # "valid arguments" hint so the model is not told to pass them.
    if "project_ctx" in sig.parameters:
        call_args["project_ctx"] = project_ctx
    if "process_manager" in sig.parameters and process_manager is not None:
        call_args["process_manager"] = process_manager
    if "app" in sig.parameters and app is not None:
        call_args["app"] = app
    if "skill_scope" in sig.parameters and skill_scope is not None:
        call_args["skill_scope"] = skill_scope
    if "web_state" in sig.parameters and web_state is not None:
        call_args["web_state"] = web_state
    # These two also when there is none: never the model's value.
    if "read_facts" in sig.parameters:
        call_args["read_facts"] = read_facts
    if "read_conversation" in sig.parameters:
        call_args["read_conversation"] = read_conversation

    # Step 6b: Reject arguments the tool cannot accept.
    # Models improvise parameter names. Without this they reach
    # tool_func(**call_args) and surface as a Python TypeError from inside
    # execution, instead of a validation error naming the tool's real
    # arguments. A **kwargs signature accepts anything, so it is exempt.
    takes_var_kwargs = any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )
    if not takes_var_kwargs:
        unexpected = sorted(set(call_args) - set(sig.parameters))
        if unexpected:
            accepted = sorted(
                pname
                for pname, param in sig.parameters.items()
                if pname not in _INJECTED_PARAMS
                and param.kind is not inspect.Parameter.VAR_POSITIONAL
            )
            return ToolError(
                f"Error: tool '{tool_name}' received unexpected argument(s): "
                f"{', '.join(unexpected)}. Valid arguments: "
                f"{', '.join(accepted)}. "
                "Use only arguments defined in the tool's schema.",
                "validation",
            )

    # Step 7: Execute with timing
    # Never log argument values or keys here: keys are caller-controlled and
    # unvalidated, and values may carry secrets (e.g. manage_environment_vars'
    # `value`). Name + count only.
    logger.debug("Tool call: {} ({} args)", tool_name, len(args))
    start_time = time.time()
    try:
        result = tool_func(**call_args)
        status = ToolExecutionStatus.SUCCESS
        error = None
    except Exception as e:  # noqa: BLE001 - tool dispatch boundary: every tool failure must become a ToolError result for the model
        logger.opt(exception=True).error("Tool '{}' raised during execution", tool_name)
        result = ToolError(f"Error executing {tool_name}: {str(e)}", "execution")
        status = ToolExecutionStatus.ERROR
        error = str(e)

    duration_ms = (time.time() - start_time) * 1000

    # Step 8: Post-execute callbacks
    exec_result = ToolExecutionResult(
        tool_name=tool_name,
        arguments=args,
        status=status,
        result=result,
        error=error,
        duration_ms=duration_ms,
    )
    hook_manager.run_post_callbacks(exec_result)

    return result

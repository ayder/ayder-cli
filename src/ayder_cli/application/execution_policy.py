"""Shared Execution Policy Service — Phase 05.

Single policy path for both CLI and TUI tool execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from ayder_cli.application.validation import ToolRequest, ValidationError  # noqa: F401
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.tools.schemas import TOOL_PERMISSIONS

@dataclass
class RuntimeContext:
    """Interface context — accepted by orchestrator but does not alter behavior."""
    interface: str  # "cli" | "tui"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def permission_flags(grants: set[str]) -> list[str]:
    """Return the session's restrictions in display order."""
    flags = (("w", "readOnly"), ("x", "noExecute"), ("http", "noHttp"))
    return [flag for grant, flag in flags if grant not in grants]


def _scratch_paths(
    project: ProjectContext, paths: tuple[str, ...], arguments: dict
) -> bool:
    """Validate every supplied path and pass the resolved targets to execution."""
    if project.scratch_dir is None:
        return False
    resolved = {}
    for key in paths:
        if key not in arguments:
            continue
        value = arguments[key]
        if not isinstance(value, str) or not value.strip():
            return False
        try:
            target = project.validate_path(value)
        except (ValueError, OSError, RuntimeError):
            return False
        if not target.is_relative_to(project.scratch_dir):
            return False
        resolved[key] = str(target)
    arguments.update(resolved)
    return bool(resolved)


class PermissionDeniedError(Exception):
    """Raised when a tool requires a permission that has not been granted."""

    def __init__(
        self, tool_name: str, required_permission: str, flags: list[str] | None = None
    ) -> None:
        self.flags = flags
        self.tool_name = tool_name
        self.required_permission = required_permission
        super().__init__(str(self))

    def __str__(self) -> str:
        if self.flags is not None:
            return (
                f"Permission denied for '{self.tool_name}': "
                f"requires '{self.required_permission}' (session: {', '.join(self.flags)})"
            )
        flag = f"--{self.required_permission}" if len(self.required_permission) > 1 else f"-{self.required_permission}"
        return (
            f"Permission denied for '{self.tool_name}': "
            f"requires '{self.required_permission}'. "
            f"Grant with {flag} flag."
        )


@dataclass
class ToolExecutionError:
    """Structured error from tool execution."""

    tool_name: str
    message: str
    exit_code: int = 1

    def __str__(self) -> str:
        return f"[{self.tool_name}] {self.message} (exit {self.exit_code})"


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class ConfirmationRequirement(Enum):
    NONE = "none"
    REQUIRED = "required"

    @property
    def requires_confirmation(self) -> bool:
        return self is ConfirmationRequirement.REQUIRED


class ConfirmationResult(Enum):
    APPROVED = "approved"
    DECLINED = "declined"
    INSTRUCT = "instruct"

    @property
    def executes_tool(self) -> bool:
        return self is ConfirmationResult.APPROVED

    @property
    def includes_instructions(self) -> bool:
        return self is ConfirmationResult.INSTRUCT


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class ExecutionResult:
    success: bool
    was_confirmed: bool = False
    error: Any = None
    result: Optional[str] = None


def _required_permission(tool_name: str, arguments: dict | None = None) -> str:
    """Return the required permission token for a tool.

    Delegates to the canonical TOOL_PERMISSIONS registry — single source of truth.
    """
    if not tool_name:
        return "restricted"
    permission = TOOL_PERMISSIONS.get(tool_name, "r")
    if isinstance(permission, str):
        return permission
    from ayder_cli.tools.normalization import canonicalize_arguments

    return permission(canonicalize_arguments(tool_name, arguments or {}))


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


class ExecutionPolicy:
    """Shared tool execution policy — identical behavior for CLI and TUI.

    References ValidationAuthority to ensure validation is not bypassed.
    """

    def __init__(
        self, granted_permissions: Optional[set] = None, *, agent: bool = False
    ) -> None:
        self.agent = agent
        self.granted_permissions: set = granted_permissions if granted_permissions is not None else set()

    def check_permission(
        self,
        tool_name: str,
        context: Optional[RuntimeContext] = None,
        *,
        arguments: dict | None = None,
    ) -> Optional[PermissionDeniedError]:
        """Return PermissionDeniedError if permission is missing, else None."""
        required = _required_permission(tool_name, arguments)
        if required not in self.granted_permissions:
            return PermissionDeniedError(tool_name=tool_name, required_permission=required)
        return None

    def get_confirmation_requirement(
        self, tool_name: str, *, arguments: dict | None = None
    ) -> ConfirmationRequirement:
        """Return whether this tool needs user confirmation."""
        required = _required_permission(tool_name, arguments)
        if required not in self.granted_permissions:
            return ConfirmationRequirement.REQUIRED
        return ConfirmationRequirement.NONE

    def execute(
        self,
        request: ToolRequest,
        context: Optional[RuntimeContext] = None,
    ) -> ExecutionResult:
        """Check permissions and return an execution result.

        Validation is centralized through ValidationAuthority (see validation.py).
        """
        error = self.check_permission(request.name, context, arguments=request.arguments)
        if error is not None:
            return ExecutionResult(success=False, was_confirmed=False, error=error)
        return ExecutionResult(success=True, was_confirmed=False)

    def execute_with_registry(
        self,
        request: ToolRequest,
        registry: Any,
        context: Optional[RuntimeContext] = None,
        *,
        pre_approved: bool = False,
    ) -> ExecutionResult:
        """Single shared execution path: canonicalize → validate → permission → execute.

        Both CLI and TUI route through this method so registry.execute is never
        called directly from interface-specific code.

        Order:
        1. Arguments that are not a JSON object are a validation error.
        2. ``canonicalize_arguments``: aliases and type coercion.
        3. ``ValidationAuthority`` on the canonical arguments.
        4. Permission check (unless pre-approved), then ``registry.execute``
           with the canonical arguments.

        Args:
            pre_approved: If True, skip the permission check (user already
                confirmed via the confirmation dialog).
        """
        from ayder_cli.application.validation import ValidationAuthority
        from ayder_cli.tools.normalization import canonicalize_arguments
        from ayder_cli.tools.registry import ungiven_tool_error

        refusal = ungiven_tool_error(registry, request.name)
        if refusal is not None:
            return ExecutionResult(success=False, error=refusal)

        if not isinstance(request.arguments, dict):
            return ExecutionResult(
                success=False,
                error=ValidationError(
                    tool_name=request.name,
                    message=(
                        "arguments must be a JSON object, got "
                        f"{type(request.arguments).__name__}"
                    ),
                ),
            )
        canonical = canonicalize_arguments(request.name, request.arguments)

        authority = ValidationAuthority()
        v_request = ToolRequest(name=request.name, arguments=canonical)
        valid, err = authority.validate(v_request)
        if not valid:
            return ExecutionResult(success=False, error=err)

        if self.agent:
            definition = registry.agent_definition(request.name)
            # The frozen agent inventory contains only static permissions.
            required = (
                definition.permission
                if definition and isinstance(definition.permission, str)
                else _required_permission(request.name, canonical)
            )
            if required not in self.granted_permissions and not (
                required == "w"
                and definition is not None
                and _scratch_paths(
                    registry.project_ctx, definition.path_parameters, v_request.arguments
                )
            ):
                return ExecutionResult(
                    success=False,
                    error=PermissionDeniedError(
                        request.name, required, permission_flags(self.granted_permissions)
                    ),
                )
        elif not pre_approved:
            perm_err = self.check_permission(request.name, context, arguments=canonical)
            if perm_err is not None:
                return ExecutionResult(success=False, error=perm_err)

        raw = registry.execute(request.name, v_request.arguments)
        if isinstance(raw, ToolError):
            # A tool that ran and failed is NOT a successful execution.
            return ExecutionResult(success=False, was_confirmed=pre_approved, error=raw)
        return ExecutionResult(success=True, was_confirmed=pre_approved, result=raw)

    def format_error_for_llm(self, error: ToolExecutionError) -> dict:
        """Format a tool error as an LLM-consumable message."""
        return {
            "role": "tool",
            "content": f"error: {error.tool_name}: {error.message}",
        }

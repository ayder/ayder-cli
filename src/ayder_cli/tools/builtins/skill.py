"""The ``skill`` tool: list, load, read and unload skills.

It only says what is loaded or unloaded. That counts once the loop has put the
result in the conversation.
"""

from __future__ import annotations

from pathlib import Path

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.context_manager import truncate_tool_result
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.core.skills import (
    SkillInfo,
    SkillScope,
    discover_all,
    list_line,
    render_skill_block,
    resolve_resource,
    unload_notice,
)

__all__ = ["SkillInfo", "discover_skills", "skill"]


def discover_skills(project_ctx: ProjectContext) -> list[SkillInfo]:
    """Every discovered skill, unfiltered (the user's ``/skill`` view)."""
    return discover_all(Path(project_ctx.root))


def _marked(line: str, active: bool) -> str:
    return f"{line} [active]" if active else line


def _not_found(scope: SkillScope, name: str) -> ToolError:
    enabled = ", ".join(info.name for info in scope.enabled_skills())
    suffix = f" Enabled: {enabled}" if enabled else " No skills are enabled."
    return ToolError(f"Unknown or disabled skill: '{name}'.{suffix}", "validation")


def skill(
    project_ctx: ProjectContext,
    action: str,
    name: str | None = None,
    path: str | None = None,
    skill_scope: SkillScope | None = None,
) -> ToolSuccess | ToolError:
    """List, load, read or unload skills."""
    scope = skill_scope or SkillScope(project_root=Path(project_ctx.root))
    name = name.strip() if name else None
    active_names = [load.name for load in scope.active()]

    match action:
        case "list":
            skills = scope.enabled_skills()
            if not skills and not active_names:
                return ToolSuccess("No skills are enabled for this session.")
            lines = [_marked(list_line(s), s.name in active_names) for s in skills]
            # Skills the user loaded with /skill, which the filter does not limit.
            listed = {s.name for s in skills}
            on_disk = {s.name: s for s in scope.all_skills()}
            for active in active_names:
                if active not in listed:
                    line = list_line(on_disk[active]) if active in on_disk else f"- {active}"
                    lines.append(_marked(line, True))
            return ToolSuccess("Available skills:\n" + "\n".join(lines))

        case "load":
            if not name:
                return ToolError("Skill name is required for action=load.", "validation")
            if name in active_names:
                return ToolSuccess(f"Skill '{name}' is already active.")
            info = scope.find(name)
            if info is None:
                return _not_found(scope, name)
            block = render_skill_block(info)
            if isinstance(block, ToolError):
                return block
            return ToolSuccess(block)

        case "read":
            if not name or not path:
                return ToolError("action=read needs both name and path.", "validation")
            info = scope.find(name)
            if info is None and name in active_names:
                # Loaded by the user with /skill, which the filter does not limit.
                info = next((s for s in scope.all_skills() if s.name == name), None)
            if info is None:
                return _not_found(scope, name)
            try:
                target = resolve_resource(info, path)
            except PathOutsideSandboxError as exc:
                return ToolError(f"Security Error: {exc}", "security")
            except ValueError as exc:
                return ToolError(f"Error: {exc}", "validation")
            except FileNotFoundError:
                return ToolError(f"Skill '{name}' has no file '{path}'.", "validation")
            try:
                content = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return ToolError(f"Error reading '{path}' of skill '{name}': {exc}", "execution")
            return ToolSuccess(truncate_tool_result(content))

        case "unload":
            if name and name not in active_names:
                return ToolSuccess(f"Skill '{name}' is not active.")
            targets = [name] if name else active_names
            if not targets:
                return ToolSuccess("No active skill to unload.")
            return ToolSuccess(unload_notice(targets))

        case _:
            return ToolError(
                "Unknown skill action. Expected one of: list, load, read, unload.",
                "validation",
            )

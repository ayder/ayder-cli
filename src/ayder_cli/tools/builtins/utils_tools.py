"""
Utility tools for ayder-cli.
"""

import secrets
import time
from pathlib import Path

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.result import ToolSuccess, ToolError

from .search import _SEARCH_TIMEOUT_S, _SearchTimeout, _candidate_files, _git_listed

_CUT_SHORT_NOTE = "[Tree cut short: time budget reached; lower max_depth.]"


def get_project_structure(project_ctx: ProjectContext, max_depth: int = 3) -> str:
    """A tree of the project's files, as search_codebase sees them by default.

    The same excluded directories, no hidden names and no gitignored files; a
    directory is shown when it holds such a file. Entries below max_depth
    levels are left out.
    """
    deadline = time.monotonic() + _SEARCH_TIMEOUT_S
    lines, cut_short = _project_tree(project_ctx.root, max_depth, deadline)
    if cut_short:
        lines.append(_CUT_SHORT_NOTE)
    return ToolSuccess("\n".join(lines))


def _project_tree(root: Path, max_depth: int, deadline: float) -> tuple[list[str], bool]:
    """The tree's lines, and whether the deadline cut the walk short."""
    tree: dict = {}  # directory name -> subtree; file name -> None
    cut_short = False
    try:
        listed = _git_listed(root, deadline)
        for path in _candidate_files(root, False, False, {"hidden": False}):
            if time.monotonic() > deadline:
                raise _SearchTimeout()
            if listed is not None and path not in listed:
                continue
            parts = path.relative_to(root).parts
            node = tree
            for depth, part in enumerate(parts):
                if depth >= max_depth:
                    break
                if depth == len(parts) - 1:
                    node[part] = None
                else:
                    node = node.setdefault(part, {})
    except _SearchTimeout:
        cut_short = True
    lines = ["."]  # the project root, as the `tree` binary printed it
    _render_tree(tree, "", lines)
    return lines, cut_short


def _render_tree(node: dict, prefix: str, lines: list[str]) -> None:
    dirs = sorted(name for name, sub in node.items() if sub is not None)
    files = sorted(name for name, sub in node.items() if sub is None)
    for i, name in enumerate(dirs):
        last = i == len(dirs) - 1 and not files
        lines.append(f"{prefix}{'`-- ' if last else '|-- '}{name}/")
        _render_tree(node[name], prefix + ("    " if last else "|   "), lines)
    for i, name in enumerate(files):
        last = i == len(files) - 1
        lines.append(f"{prefix}{'`-- ' if last else '|-- '}{name}")


def manage_environment_vars(
    project_ctx: ProjectContext, mode: str, variable_name: str | None = None, value: str | None = None
) -> str:
    """
    Manage .env files with four modes:
    - validate: Check if variable_name exists in .env
    - load: Return all variables from .env
    - generate: Generate secure random value for variable_name (16 bytes hex)
    - set: Set variable_name to value in .env

    All write operations (generate/set) require user confirmation via diff preview.
    """
    try:
        # Import python-dotenv here to handle missing dependency gracefully
        try:
            from dotenv import dotenv_values, set_key
        except ImportError:
            return ToolError(
                "Error: python-dotenv library not installed. Run: pip install python-dotenv",
                "validation",
            )

        # Validate mode parameter
        valid_modes = ["validate", "load", "generate", "set"]
        if mode not in valid_modes:
            return ToolError(
                f"Error: Invalid mode '{mode}'. Must be one of: {', '.join(valid_modes)}",
                "validation",
            )

        # Get .env file path (always at project root)
        env_path = project_ctx.validate_path(".env", allow_added=False)

        # Mode-specific validation
        if mode in ["validate", "generate", "set"]:
            if not variable_name or not variable_name.strip():
                return ToolError(
                    f"Error: variable_name is required for mode '{mode}'", "validation"
                )

        if mode == "set":
            if value is None:
                return ToolError(
                    "Error: value is required for mode 'set'", "validation"
                )

        # VALIDATE MODE: Check if variable exists
        if mode == "validate":
            if not env_path.exists():
                return ToolError(
                    f"Error: .env file not found at {project_ctx.to_relative(env_path)}",
                    "validation",
                )

            env_vars = dotenv_values(str(env_path))

            if variable_name in env_vars:
                value = env_vars[variable_name]
                # Handle None value (empty variable like FOO=)
                if value is None:
                    return ToolSuccess(
                        f"✓ Variable '{variable_name}' exists in .env\n"
                        f"Value: (empty)"
                    )
                # Mask sensitive values (don't show full secrets)
                if len(value) > 10:
                    masked_value = f"{value[:4]}...{value[-4:]}"
                else:
                    masked_value = "***"

                return ToolSuccess(
                    f"✓ Variable '{variable_name}' exists in .env\n"
                    f"Value: {masked_value}"
                )
            else:
                available_vars = list(env_vars.keys())
                suggestion = ""
                if available_vars:
                    suggestion = (
                        f"\nAvailable variables: {', '.join(available_vars[:10])}"
                    )
                    if len(available_vars) > 10:
                        suggestion += f" (and {len(available_vars) - 10} more)"

                return ToolError(
                    f"✗ Variable '{variable_name}' not found in .env{suggestion}",
                    "validation",
                )

        # LOAD MODE: Display all environment variables
        elif mode == "load":
            if not env_path.exists():
                return ToolSuccess(
                    f"No .env file found at {project_ctx.to_relative(env_path)}\n"
                    "Use 'generate' or 'set' mode to create variables."
                )

            env_vars = dotenv_values(str(env_path))

            if not env_vars:
                return ToolSuccess(".env file is empty")

            # Format output
            output_lines = [
                "=== ENVIRONMENT VARIABLES ===",
                f"File: {project_ctx.to_relative(env_path)}",
                f"Total variables: {len(env_vars)}",
                "",
            ]

            for key in env_vars:
                # Always mask values to prevent secrets from entering LLM API requests
                # and provider logs. Show keys only.
                output_lines.append(f"{key}=***")

            output_lines.append("\n=== END ENVIRONMENT VARIABLES ===")
            return ToolSuccess("\n".join(output_lines))

        # GENERATE MODE: Create secure random value
        elif mode == "generate":
            # variable_name is validated to be non-None above, but mypy needs help
            assert variable_name is not None

            # Generate 16-byte (128-bit) secure random hex value
            generated_value = secrets.token_hex(16)

            # Check if file exists and if variable already exists
            file_exists = env_path.exists()
            variable_existed = False

            if file_exists:
                old_env_vars = dotenv_values(str(env_path))
                variable_existed = variable_name in old_env_vars

            # Create .env if it doesn't exist
            if not file_exists:
                env_path.touch()

            # Set the key using python-dotenv (handles updates and creates if needed).
            # set_key returns (status, key, value) and raises when the write fails,
            # so a file this call created is removed on either way out.
            written = False
            try:
                written = bool(
                    set_key(str(env_path), variable_name, generated_value, quote_mode="never")[0]
                )
            finally:
                if not written and not file_exists:
                    env_path.unlink(missing_ok=True)

            if not written:
                return ToolError(
                    f"Error: Failed to set variable '{variable_name}' in .env",
                    "execution",
                )

            # Success message
            masked_value = f"{generated_value[:8]}...{generated_value[-8:]}"
            action = "updated" if variable_existed else "created"

            return ToolSuccess(
                f"✓ Generated secure value for '{variable_name}' ({action})\n"
                f"Value: {masked_value} (32 chars)\n"
                f"File: {project_ctx.to_relative(env_path)}"
            )

        # SET MODE: Set variable to specific value
        elif mode == "set":
            # variable_name and value are validated to be non-None above, but mypy needs help
            assert variable_name is not None and value is not None

            # Check if file exists and if variable already exists
            file_exists = env_path.exists()
            variable_existed = False

            if file_exists:
                old_env_vars = dotenv_values(str(env_path))
                variable_existed = variable_name in old_env_vars

            # Create .env if it doesn't exist
            if not file_exists:
                env_path.touch()

            # Set the key using python-dotenv; the same rollback as in generate mode.
            written = False
            try:
                written = bool(
                    set_key(str(env_path), variable_name, value, quote_mode="never")[0]
                )
            finally:
                if not written and not file_exists:
                    env_path.unlink(missing_ok=True)

            if not written:
                return ToolError(
                    f"Error: Failed to set variable '{variable_name}' in .env",
                    "execution",
                )

            # Success message
            action = "updated" if variable_existed else "created"

            # Mask long values in success message
            if value and len(value) > 20:
                masked_value = f"{value[:8]}...{value[-8:]}"
            else:
                masked_value = value or "(empty)"

            return ToolSuccess(
                f"✓ Variable '{variable_name}' {action}\n"
                f"Value: {masked_value}\n"
                f"File: {project_ctx.to_relative(env_path)}"
            )

    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Exception as e:  # noqa: BLE001 - tool boundary: any .env read or write failure becomes a ToolError, since tools must not raise into the loop
        return ToolError(f"Error managing environment variables: {str(e)}", "execution")

    # Fallback return to satisfy type checker
    return ToolError("Error: Unknown mode or unexpected error", "validation")

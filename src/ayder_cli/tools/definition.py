"""
Schema-driven ToolDefinition — single source of truth for all tool metadata.

Every tool's schema, permissions, aliases, path parameters, terminal/safe-mode
flags, and description template live in one frozen dataclass.  All existing
constants (tools_schema, TOOL_PERMISSIONS, PARAMETER_ALIASES, PATH_PARAMETERS,
TERMINAL_TOOLS) are generated from TOOL_DEFINITIONS at import time.
"""

import importlib
import pkgutil
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from ayder_cli.log import get_logger

logger = get_logger("plugin")


@dataclass(frozen=True)
class ToolDefinition:
    """Immutable definition of a single tool."""

    # ---- identity ----
    name: str
    description: str
    parameters: Dict[str, Any]  # OpenAI "parameters" object

    # ---- permission & flags ----
    # Main-session tools may choose a token from canonical arguments.
    permission: str | Callable[[dict[str, Any]], str] = "r"
    is_terminal: bool = False
    safe_mode_blocked: bool = False
    # Whether consecutive auto-approved calls may run concurrently: a bool, or a
    # predicate over the call's parsed arguments. False makes the call a
    # barrier that runs alone, in emission order.
    parallel_safe: "bool | Callable[[Dict[str, Any]], bool]" = False

    # ---- UI ----
    description_template: Optional[str] = None

    # ---- capability tags (used for schema filtering) ----
    tags: Tuple[str, ...] = ("core",)

    # ---- implementation reference ----
    func_ref: str = ""  # "module.path:function_name" for auto-registration

    # ---- optional system prompt block injected when tool is enabled ----
    system_prompt: str = ""

    # ---- parameter normalisation helpers ----
    parameter_aliases: Tuple[Tuple[str, str], ...] = ()  # ((alias, canonical), ...)
    path_parameters: Tuple[str, ...] = ()  # parameter names resolved via ProjectContext

    # ---- result handling ----
    # Per-tool override for the chat-loop's generic tool-result truncation.
    # ``None`` (default) → use the loop's global default.
    # ``0`` → exempt from truncation; the tool's own output bounds the size
    #        (e.g. read_file paginates, so head+tail truncation would corrupt
    #        a deliberately-bounded payload).
    # Any positive int → custom max_chars for this tool.
    max_result_chars: Optional[int] = None

    # Read-only tools can still have actions unsafe to infer from partial JSON.
    refuse_repaired: Callable[[dict[str, Any]], bool] | None = None

    def to_openai_schema(self) -> Dict[str, Any]:
        """Return the OpenAI function-calling dict for this tool.

        Note: description_template is an internal UI hint and is intentionally
        excluded from the schema sent to the LLM to avoid leaking internal state.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self._parameters_with_required_marked(),
            },
        }

    def _parameters_with_required_marked(self) -> Dict[str, Any]:
        """``parameters`` with "Required." leading each required field's description.

        Providers' chat templates drop the ``required`` array, so the model
        learns what is required only from the descriptions.
        """
        required = self.parameters.get("required") or []
        properties = self.parameters.get("properties")
        if not required or not isinstance(properties, dict):
            return self.parameters
        marked = dict(properties)
        for name in required:
            field = marked.get(name)
            if not isinstance(field, dict):
                continue
            text = field.get("description", "")
            if not text.startswith("Required."):
                field = {**field, "description": f"Required. {text}".strip()}
            marked[name] = field
        return {**self.parameters, "properties": marked}

# ---------------------------------------------------------------------------
# Auto-Discovery System
# ---------------------------------------------------------------------------


def parallel_safe_when(
    param: str, *values: str, default: Optional[str] = None
) -> Callable[[Dict[str, Any]], bool]:
    """Predicate for ``parallel_safe``: true iff ``args[param]`` is one of ``values``.

    Values compare exactly, so any other value (or case) makes the call a
    barrier. ``values`` is a tuple: unhashable argument values compare
    without raising.
    """

    def predicate(args: Dict[str, Any]) -> bool:
        return args.get(param, default) in values

    return predicate


def _discover_definitions() -> Tuple["ToolDefinition", ...]:
    """
    Auto-discover all tool definitions from *_definitions.py modules.
    
    Discovery Rules:
    - Scans all modules in ayder_cli.tools package
    - Loads any module ending with '_definitions'
    - Extracts TOOL_DEFINITIONS tuple from each module
    - Validates for duplicates and required tools
    
    Safety Safeguards:
    - Detects and rejects duplicate tool names
    - Validates required core tools are present
    - Gracefully handles import errors
    - Logs discovery process for debugging
    
    Returns:
        Tuple of all discovered ToolDefinition instances
        
    Raises:
        ValueError: If duplicate tool names found
        ImportError: If required core tools are missing
    """
    # Collect (definition, source_module) pairs to track provenance
    all_defs: list = []
    discovered_modules = []

    # Get the tools.builtins package path
    import ayder_cli.tools.builtins as builtins_package
    package_path = builtins_package.__path__

    # Iterate through all modules in tools.builtins package
    for finder, name, is_pkg in pkgutil.iter_modules(package_path):
        # Only process *_definitions.py files (not packages)
        if name.endswith('_definitions') and not is_pkg:
            try:
                module = importlib.import_module(f'ayder_cli.tools.builtins.{name}')
                if hasattr(module, 'TOOL_DEFINITIONS'):
                    module_defs = module.TOOL_DEFINITIONS
                    all_defs.extend((td, name) for td in module_defs)
                    discovered_modules.append(name)
                    logger.debug(
                        "Discovered {} tools from {}", len(module_defs), name
                    )
            except ImportError:
                logger.warning("Failed to import {}", name)
            except Exception:  # noqa: BLE001 - tool discovery boundary: importing a definitions module executes third-party code
                logger.opt(exception=True).error("Error loading definitions from {}", name)

    # Validate: Detect duplicate tool names (with accurate source tracking)
    seen: dict[str, str] = {}
    for td, source_module in all_defs:
        if td.name in seen:
            raise ValueError(
                f"Duplicate tool name '{td.name}' found. "
                f"Previously defined in '{seen[td.name]}', "
                f"duplicate found in '{source_module}'"
            )
        seen[td.name] = source_module

    definitions = [td for td, _ in all_defs]
    
    # Validate: Ensure required core tools are present
    required_tools = {'file_explorer', 'read_file', 'file_editor', 'bash'}
    found_tools = {td.name for td in definitions}
    missing = required_tools - found_tools
    if missing:
        raise ImportError(
            f"Required core tools missing: {missing}. "
            f"Ensure builtins/filesystem_definitions.py and builtins/shell_definitions.py exist."
        )
    
    logger.info(
        "Auto-discovered {} tool definitions "
        "from {} modules: {}",
        len(definitions),
        len(discovered_modules),
        ", ".join(discovered_modules),
    )
    
    return tuple(definitions)


# ---------------------------------------------------------------------------
# All tool definitions
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Auto-Discovered Tool Definitions
# ---------------------------------------------------------------------------
# Tool definitions are now auto-discovered from *_definitions.py modules.
# See filesystem_definitions.py, search_definitions.py, etc.
# To add a new tool: create a *_definitions.py file with TOOL_DEFINITIONS tuple.

_BUILTIN_DEFINITIONS: Tuple[ToolDefinition, ...] = _discover_definitions()

# Phase 1: Merge global plugins at import time.
#
# Discovery runs *inside this module's own body*, so a plugin whose definitions
# module reads ``TOOL_DEFINITIONS`` at import time (e.g. to avoid tool-name
# collisions, as mcp-tool does) would otherwise hit a circular import — the name
# isn't bound yet. Bind it provisionally to the builtins first; those are the
# only definitions that exist during discovery anyway. It is reassigned to the
# full set (builtins + plugins) immediately after discovery completes.
TOOL_DEFINITIONS: Tuple[ToolDefinition, ...] = _BUILTIN_DEFINITIONS
_GLOBAL_PLUGIN_DEFS: Tuple[ToolDefinition, ...] = ()
_PLUGIN_HANDLERS: Dict[str, Any] = {}

try:
    from ayder_cli.tools.plugin_manager import discover_global_plugins

    _GLOBAL_PLUGIN_DEFS, _PLUGIN_HANDLERS = discover_global_plugins()
except Exception:  # noqa: BLE001 - import-time plugin discovery: a failing plugin must not make this module unimportable
    logger.opt(exception=True).warning("Failed to load global plugins")

TOOL_DEFINITIONS = _BUILTIN_DEFINITIONS + _GLOBAL_PLUGIN_DEFS
TOOL_DEFINITIONS_BY_NAME: Dict[str, ToolDefinition] = {
    td.name: td for td in TOOL_DEFINITIONS
}


def register_dynamic_definition(td: ToolDefinition) -> None:
    """Add a dynamically registered tool to the name lookup.

    Called from ToolRegistry.register_dynamic_tool() so that
    SchemaValidator can validate dynamic tools like agent.
    """
    TOOL_DEFINITIONS_BY_NAME[td.name] = td


def is_parallel_safe(name: str, args: Dict[str, Any]) -> bool:
    """Whether this call may share a parallel segment with its neighbours.

    Reads the name lookup at call time; a tool that is not registered, or that
    never set ``parallel_safe``, is a barrier.
    """
    td = TOOL_DEFINITIONS_BY_NAME.get(name)
    if td is None:
        return False
    flag = td.parallel_safe
    return bool(flag(args)) if callable(flag) else bool(flag)

"""Tool Registry — registration, schema queries, and dispatch.

Responsibilities (after Phase 2 decomposition):
1. Tool function registration and lookup.
2. Schema queries with optional capability-tag filtering.
3. Dispatch to the execution engine in tools/execution.py.
"""

import importlib
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, Callable, Dict, List

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError, ToolResult
from ayder_cli.core.skills import LoadedPlugin
from ayder_cli.log import get_logger
from ayder_cli.tools.definition import TOOL_DEFINITIONS, ToolDefinition
from ayder_cli.tools.execution import execute_tool
from ayder_cli.tools.hooks import HookManager
from ayder_cli.tools.normalization import normalize_arguments as normalize_arguments  # re-export: callers/tests use registry.normalize_arguments

logger = get_logger("tool")

Around = Callable[[Callable[[], bool]], AbstractAsyncContextManager[None]]


class ToolRegistry:
    """Registry for tool functions with schema queries and execution dispatch."""

    def __init__(
        self,
        project_ctx: ProjectContext,
        process_manager: Any = None,
        app: Any = None,
    ) -> None:
        self.project_ctx = project_ctx
        self.process_manager = process_manager
        self.app = app
        self.skill_scope: Any = None  # SkillScope; the runtime factory sets it
        # Return the figures of the session's context, a Reading, and its conversation's Snapshot,
        # from any thread; the chat loop sets them.
        self.read_facts: Callable[[], Any] | None = None
        self.read_conversation: Callable[[], Any] | None = None
        # Imported here: loading curl_cffi with the module would slow every import of it.
        from ayder_cli.tools.builtins.web import WebState

        self.web_state = WebState()  # this agent's fetch_web cookie jar and scratch dir
        self.excluded_tools: set[str] = set()  # names hidden from the model
        self.project_plugins: list[LoadedPlugin] = []  # loaded project plugins, in order
        # What a chat loop enters around a call of a tool, in the task of its turn. It gets what
        # tells whether the turn still waits for the result. For a call that is not parallel-safe:
        # of others that run side by side, only the first is asked for.
        self.around: dict[str, Around] = {}
        self._registry: Dict[str, Callable] = {}
        self._dynamic_definitions: list = []
        self._agent_tools: dict[str, ToolDefinition] | None = None
        self._agent_tags: frozenset[str] | None = None
        self.hooks = HookManager()

    def register(self, name: str, func: Callable) -> None:
        self._registry[name] = func

    def register_dynamic_tool(
        self, tool_def: Any, handler: Callable, around: Around | None = None
    ) -> None:
        """Register a tool dynamically at runtime (e.g., agent).

        Adds the ToolDefinition to a per-instance list (included in schema
        queries), the handler to _registry (for execution dispatch), and
        the definition to the global name lookup (for SchemaValidator), and
        its permission to the execution policy's lookup.
        """
        from ayder_cli.tools.definition import register_dynamic_definition
        from ayder_cli.tools.schemas import TOOL_PERMISSIONS

        self._dynamic_definitions.append(tool_def)
        self._registry[tool_def.name] = handler
        if around:
            self.around[tool_def.name] = around
        register_dynamic_definition(tool_def)
        TOOL_PERMISSIONS[tool_def.name] = tool_def.permission

    def freeze_agent_tools(
        self, agent: AgentDefinition, tags: frozenset[str] | None, grants: set[str]
    ) -> None:
        """Fix this run's inventory after all dynamic tools are registered."""
        if self._agent_tools is not None:
            raise RuntimeError("Agent tools already frozen")
        self._agent_tags = tags
        self._agent_tools = {
            td.name: td
            for td in self._selected_definitions(tags)
            if td.name == "report_outcome"
            or (
                isinstance(td.permission, str)
                and agent.allows_tool(td.name)
                and (
                    td.permission in grants
                    or (td.permission == "w" and td.path_parameters)
                )
            )
        }

    def agent_definition(self, name: str) -> ToolDefinition | None:
        return self._agent_tools.get(name) if self._agent_tools is not None else None

    def _selected_definitions(self, tags: frozenset | None) -> list:
        """Definitions the model may see: tag-selected and not excluded."""
        if self._agent_tools is not None:
            return list(self._agent_tools.values())
        all_defs = list(TOOL_DEFINITIONS) + self._dynamic_definitions
        return [
            td
            for td in all_defs
            if td.name not in self.excluded_tools
            and (
                td.name in ("agent", "create_agent", "report_outcome")
                or tags is None
                or set(td.tags) & tags
            )
        ]

    def selected_names(self, tags: frozenset[str] | None) -> set[str]:
        return {td.name for td in self._selected_definitions(tags)}

    def get_schemas(self, tags: frozenset | None = None) -> List[Dict[str, Any]]:
        return [td.to_openai_schema() for td in self._selected_definitions(tags)]

    def execute(self, name: str, arguments: Any) -> ToolResult:
        error = ungiven_tool_error(self, name)
        if error is not None:
            return error
        if name in self.excluded_tools:
            return ToolError(f"Error: Unknown tool '{name}'", "validation")
        tool_func = self._registry.get(name)
        return execute_tool(
            tool_name=name,
            arguments=arguments,
            tool_func=tool_func,
            hook_manager=self.hooks,
            project_ctx=self.project_ctx,
            process_manager=self.process_manager,
            app=self.app,
            skill_scope=self.skill_scope,
            web_state=self.web_state,
            read_facts=self.read_facts,
            read_conversation=self.read_conversation,
        )

    def get_system_prompts(self, tags: frozenset | None = None) -> str:
        """Concatenated system_prompt blocks for enabled tools, then the
        skill catalog when the skill tool is enabled; both follow ``tags``."""
        if self._agent_tools is not None:
            tags = self._agent_tags
        defs = self._selected_definitions(tags)
        prompts = "".join(td.system_prompt for td in defs if td.system_prompt)
        if self.skill_scope is not None and any(td.name == "skill" for td in defs):
            from ayder_cli.core.skills import format_catalog

            prompts += format_catalog(self.skill_scope.enabled_skills_under(tags))
        return prompts

    def get_registered_tools(self) -> list:
        if self._agent_tools is not None:
            return list(self._agent_tools)
        return list(self._registry.keys())

    # -- Hook convenience delegates ------------------------------------------

    def add_middleware(self, mw: Callable) -> None:
        self.hooks.add_middleware(mw)

    def remove_middleware(self, mw: Callable) -> None:
        self.hooks.remove_middleware(mw)

    def clear_middlewares(self) -> None:
        self.hooks.clear_middlewares()

    def get_middlewares(self) -> list:
        return self.hooks.get_middlewares()

    def add_pre_execute_callback(self, cb: Callable) -> None:
        self.hooks.add_pre_callback(cb)

    def add_post_execute_callback(self, cb: Callable) -> None:
        self.hooks.add_post_callback(cb)

    def remove_pre_execute_callback(self, cb: Callable) -> None:
        self.hooks.remove_pre_callback(cb)

    def remove_post_execute_callback(self, cb: Callable) -> None:
        self.hooks.remove_post_callback(cb)


def ungiven_tool_error(registry: Any, name: str) -> ToolError | None:
    """Reject before validation or confirmation, only on frozen agent registries."""
    tools = getattr(registry, "_agent_tools", None)
    if isinstance(tools, dict) and name not in tools:
        return ToolError(f"Tool '{name}' was not given to this agent", "validation")
    return None


def _resolve_func_ref(func_ref: str) -> Callable:
    """Import and return a callable from a ``'module.path:function_name'`` ref."""
    module_path, func_name = func_ref.split(":")
    module = importlib.import_module(module_path)
    return getattr(module, func_name)


def create_default_registry(
    project_ctx: ProjectContext,
    process_manager: Any = None,
    app: Any = None,
    *,
    include_project: bool = True,
) -> ToolRegistry:
    """Create a ToolRegistry with all tools from TOOL_DEFINITIONS auto-registered."""
    from ayder_cli.tools.definition import _PLUGIN_HANDLERS

    reg = ToolRegistry(
        project_ctx,
        process_manager=process_manager,
        app=app,
    )
    for td in TOOL_DEFINITIONS:
        if td.name in _PLUGIN_HANDLERS:
            # External plugin — use pre-resolved handler
            reg.register(td.name, _PLUGIN_HANDLERS[td.name])
        else:
            # Builtin — resolve func_ref as before
            func = _resolve_func_ref(td.func_ref)
            reg.register(td.name, func)

    if not include_project:
        return reg

    # Phase 2: Load project-local plugins
    project_path = project_ctx.root
    _load_project_plugins(reg, project_path)

    # MCP is a built-in capability, loaded per project after ordinary tools so
    # remote names cannot replace builtins or installed plugin tools.
    from ayder_cli.tools.mcp import register_mcp_tools

    register_mcp_tools(reg)

    return reg


def _load_project_plugins(reg: ToolRegistry, project_path: Path) -> None:
    """Load project-local plugins and register them dynamically."""
    from ayder_cli.core.skills import plugin_skills
    from ayder_cli.tools.plugin_manager import (
        global_plugins,
        load_plugin_definitions,
        is_disabled,
        loaded_plugin,
        project_plugins_dir,
        skill_clash,
        GLOBAL_PLUGINS_DIR,
    )

    plugins_dir = project_plugins_dir(project_path)
    if plugins_dir is None or not plugins_dir.exists():
        return

    for plugin_dir in sorted(plugins_dir.iterdir()):
        if not plugin_dir.is_dir() or plugin_dir.name == "plugins.json":
            continue
        toml_path = plugin_dir / "plugin.toml"
        if not toml_path.exists() or is_disabled(plugins_dir, plugin_dir.name):
            continue

        try:
            # Check for plugin-name conflict with global plugins
            if GLOBAL_PLUGINS_DIR.exists() and (GLOBAL_PLUGINS_DIR / plugin_dir.name).exists():
                raise ValueError(
                    f"Plugin name conflict: '{plugin_dir.name}' exists in both "
                    f"global and project-local plugins"
                )

            skills = plugin_skills(plugin_dir.name, plugin_dir)
            if skill_clash(plugin_dir.name, skills, global_plugins() + reg.project_plugins):
                continue

            defs, handlers = load_plugin_definitions(plugin_dir)

            # Pre-check all names before registering any
            existing_names = set(reg.get_registered_tools())
            for td in defs:
                if td.name in existing_names:
                    raise ValueError(
                        f"Tool name conflict: '{td.name}' from project plugin "
                        f"'{plugin_dir.name}' conflicts with an existing tool"
                    )

            # All checks passed — register all
            for td in defs:
                reg.register_dynamic_tool(td, handlers[td.name])
            loaded = loaded_plugin(plugin_dir, defs, skills)
            if loaded is not None:
                reg.project_plugins.append(loaded)

            logger.info(
                "Loaded project plugin '{}' ({} tools)", plugin_dir.name, len(defs)
            )
        except Exception:  # noqa: BLE001 - plugin sandbox: loading a project plugin executes third-party module code
            logger.opt(exception=True).warning("Skipping project plugin '{}'", plugin_dir.name)

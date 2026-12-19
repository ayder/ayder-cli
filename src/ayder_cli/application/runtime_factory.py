"""Shared runtime composition factory for CLI and TUI.

Creates all runtime components from a single composition root,
eliminating the duplicate `_build_services()` / `AyderApp.__init__()` wiring.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from ayder_cli.application.execution_policy import permission_flags
from ayder_cli.core.config import Config, load_config, load_config_for_provider
from ayder_cli.core.reasoning import validate_effort
from ayder_cli.core.context_manager_factory import context_manager_factory

if TYPE_CHECKING:
    from ayder_cli.agents.contexts import LiveContext
    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.agents.tool import OutcomeRecorder
from ayder_cli.core.context import ProjectContext, new_scratch_dir, reusable_scratch_dir
from ayder_cli.core.skills import LoadedPlugin, build_scope
from ayder_cli.providers import AIProvider, evren, provider_orchestrator
from ayder_cli.providers.request_slots import slots_for
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from ayder_cli.tools.plugin_manager import global_plugins
from ayder_cli.tools.registry import ToolRegistry, create_default_registry
from ayder_cli.process_manager import ProcessManager
from ayder_cli.prompts import (
    build_environment_prompt,
    get_system_prompt,
)
from ayder_cli.log import get_logger

logger = get_logger("core")


@dataclass
class RuntimeComponents:
    """All runtime dependencies assembled by create_runtime()."""

    config: Config
    llm_provider: AIProvider
    process_manager: ProcessManager
    project_ctx: ProjectContext
    tool_registry: ToolRegistry
    system_prompt: str
    context_manager: Any = field(default=None)  # ContextManagerProtocol
    environment_prompt: str = ""
    tool_tags: frozenset[str] | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now().astimezone())


def _loaded_plugins(tool_registry: ToolRegistry) -> list[LoadedPlugin]:
    """The global plugins, then the registry's project plugins."""
    return global_plugins() + tool_registry.project_plugins


def _config_tags(cfg: Config) -> frozenset[str] | None:
    """A config's tool tags as the loops use them (None: every tag)."""
    return frozenset(cfg.tool_tags) if cfg.tool_tags else None


def apply_skill_setting(
    tool_registry: ToolRegistry,
    project_ctx: ProjectContext,
    setting: Any,
    messages: list[dict] | None = None,
    tool_tags: Callable[[], frozenset[str] | None] | None = None,
    include_project: bool = True,
) -> None:
    """Scope the registry's skills; hide the skill tool for "none", show it otherwise.

    Called at runtime construction and again on a provider switch, where
    ``messages`` is the live history (ChatLoop binds it only once).
    ``tool_tags`` returns the tags plugin skills follow; without it a new
    scope keeps the previous scope's (the loop's, on a provider switch), or
    follows every tag.
    """
    previous = tool_registry.skill_scope
    tool_registry.skill_scope = build_scope(
        Path(project_ctx.root) if include_project else None,
        setting,
        functools.partial(_loaded_plugins, tool_registry),
    )
    if tool_tags is None and previous is not None:
        tool_tags = previous.tool_tags
    if tool_tags is not None:
        tool_registry.skill_scope.tool_tags = tool_tags
    tool_registry.skill_scope.messages = messages
    if setting == "none":
        tool_registry.excluded_tools.add("skill")
    else:
        tool_registry.excluded_tools.discard("skill")


PrepareSession = Callable[
    [Config, ProjectContext, ProcessManager, ToolRegistry, frozenset[str] | None],
    frozenset[str] | None,
]


def session_prompt(
    cfg: Config,
    override: str | None,
    environment: str,
    registry: ToolRegistry,
    tags: frozenset[str] | None,
) -> str:
    """Compose the same prompt at startup and on a session change."""
    base = override if override is not None else get_system_prompt(cfg.prompt)
    return base + environment + registry.get_system_prompts(tags=tags)


def create_runtime(
    *,
    config: Config | None = None,
    project_root: str = ".",
    model_name: str | None = None,
    prompt_tier: str | None = None,
    system_prompt_override: str | None = None,
    resume_scratch_dir: Path | str | None = None,
    prepare_session: PrepareSession | None = None,
) -> RuntimeComponents:
    """Assemble and return all shared runtime components.

    Args:
        config: Pre-built Config object; loads from disk if None.
        project_root: Project root directory (default: current directory).
        model_name: Override model name from config when provided.
        prompt_tier: Override the system-prompt tier from config when provided
            (e.g. "AGENTIC" for `ayder-cli --agent`). See prompts.get_system_prompt.
        system_prompt_override: When set, use this text as the system-prompt base
            instead of prompts.get_system_prompt (ayder --system-prompt FILE). Tool
            prompts are still appended.
        prepare_session: Register session tools and return their effective tags.
        resume_scratch_dir: The scratch directory saved with a resumed session;
            reused when it still exists and belongs to this project (see
            core.context.reusable_scratch_dir), otherwise a new one is made.

    Returns:
        RuntimeComponents with all dependencies wired.
    """
    cfg = config or load_config()

    if model_name:
        cfg = cfg.model_copy(update={"model": model_name})

    if prompt_tier:
        cfg = cfg.model_copy(update={"prompt": prompt_tier})

    llm_provider: AIProvider = provider_orchestrator.create(cfg)
    project_ctx = ProjectContext(project_root)
    # A resumed session keeps the directory its history refers to; the file
    # tools admit only this one, so a new directory would refuse those paths.
    scratch_dir = reusable_scratch_dir(
        project_ctx.root, resume_scratch_dir
    ) or new_scratch_dir(project_ctx.root)
    if scratch_dir is not None:
        project_ctx.scratch_dir = scratch_dir.resolve()
    process_manager = ProcessManager(max_processes=cfg.max_background_processes)

    # Create context manager before registry so tools can receive it via DI.
    context_mgr = context_manager_factory.create(cfg)
    tool_registry = create_default_registry(
        project_ctx,
        process_manager=process_manager,
        context_manager=context_mgr,
    )
    tool_tags = _config_tags(cfg)
    if prepare_session is not None:
        tool_tags = prepare_session(cfg, project_ctx, process_manager, tool_registry, tool_tags)
    apply_skill_setting(
        tool_registry, project_ctx, cfg.session_skills(), tool_tags=lambda: tool_tags,
    )

    started_at = datetime.now().astimezone()
    environment_prompt = build_environment_prompt(
        project_ctx.root, started_at, project_ctx.scratch_dir,
        added_directories=project_ctx.added_paths,
    )
    system_prompt = session_prompt(
        cfg, system_prompt_override, environment_prompt, tool_registry, tool_tags
    )

    # Freeze system prompt after tool schemas are known.
    tool_schemas = tool_registry.get_schemas(tags=tool_tags)
    context_mgr.freeze_system_prompt(system_prompt, tool_schemas)

    llm_provider = _maybe_wrap_with_retry(llm_provider, cfg, context_mgr)

    return RuntimeComponents(
        config=cfg,
        llm_provider=llm_provider,
        process_manager=process_manager,
        project_ctx=project_ctx,
        tool_registry=tool_registry,
        system_prompt=system_prompt,
        context_manager=context_mgr,
        environment_prompt=environment_prompt,
        tool_tags=tool_tags,
        started_at=started_at,
    )


def _maybe_wrap_with_retry(
    provider: AIProvider, cfg: Config, context_mgr: Any
) -> AIProvider:
    """Wrap provider with RetryingProvider when cfg.retry.enabled, or when a stall
    timeout (cfg.request_timeout_seconds > 0) is set.

    With retry off, a timeout still wraps: the stream is guarded and a stall
    surfaces after one attempt. Wires CacheMonitor.reset() as the on_reconnect
    hook for drivers whose context manager exposes ``_cache_monitor`` (currently
    OllamaContextManager).
    """
    # An evren profile always gets a pool, so the limit evren reports in a
    # concurrency refusal can shrink it (unlimited until then).
    on_evren = evren.is_evren_url(cfg.base_url)
    if (
        not cfg.retry.enabled
        and not cfg.request_timeout_seconds
        and not cfg.max_concurrent_requests
        and not on_evren
    ):
        return provider
    retry_cfg = RetryConfig(
        enabled=cfg.retry.enabled,
        max_attempts=cfg.retry.max_attempts,
        initial_delay_seconds=cfg.retry.initial_delay_seconds,
        max_delay_seconds=cfg.retry.max_delay_seconds,
        backoff_coefficient=cfg.retry.backoff_coefficient,
        jitter=cfg.retry.jitter,
        retry_on_names=cfg.retry.retry_on_names,
    )
    on_reconnect = None
    monitor = getattr(context_mgr, "_cache_monitor", None)
    if monitor is not None and hasattr(monitor, "reset"):
        on_reconnect = monitor.reset
    return RetryingProvider(
        provider,
        retry_cfg,
        on_reconnect=on_reconnect,
        request_timeout_seconds=cfg.request_timeout_seconds,
        slots=(
            slots_for(cfg.provider, cfg.max_concurrent_requests)
            if cfg.max_concurrent_requests > 0 or on_evren else None
        ),
        limit_from=(
            functools.partial(evren.concurrency_limit_from, cfg.base_url) if on_evren else None
        ),
    )


# None explicitly means unfiltered. Standalone callers may omit the session.
SessionTags = frozenset[str] | None | Literal["profile"]


AGENT_SHELL_BLOCK = (
    "Use shell commands such as git diff, git log and git status to inspect changes.\n"
)


def create_agent_runtime(
    *,
    agent_config: "AgentDefinition",
    parent_config: Config,
    project_ctx: "ProjectContext",
    process_manager: "ProcessManager",
    permissions: set[str],
    session_tags: SessionTags = "profile",
    outcome_recorder: OutcomeRecorder | None = None,
    context: LiveContext | None = None,
    worktree: bool = False,
) -> RuntimeComponents:
    """Assemble runtime components for a single agent run.

    Does NOT call create_runtime() — assembles components directly.
    Shares ProcessManager and ProjectContext with parent; isolates
    AIProvider, ToolRegistry, and ContextManager.

    Args:
        agent_config: Agent-specific configuration.
        parent_config: Parent's Config for inheriting provider/model defaults.
        project_ctx: Project directory or the branch checkout for this run.
        worktree: Exclude checkout-local skills, plugins and MCP servers.
        process_manager: Shared process manager (global process limit).
        permissions: Grants at run start.
        session_tags: Frozen session tags, or use profile tags when omitted.

    Returns:
        RuntimeComponents with agent-specific wiring.
    """

    # 1. Resolve provider config
    if agent_config.provider:
        cfg = load_config_for_provider(agent_config.provider)
    else:
        cfg = parent_config

    # 2. Apply the file's overrides to the selected profile.
    overrides = agent_config.overrides()
    if overrides:
        cfg = cfg.model_copy(update=overrides)

    validate_effort(cfg.driver, cfg.reasoning_effort)

    # 3. Create isolated AIProvider
    llm_provider = provider_orchestrator.create(cfg)

    # 4. Create isolated context manager and ToolRegistry (shared PM/ProjectContext)
    context_mgr = context_manager_factory.create(cfg)
    tool_registry = create_default_registry(
        project_ctx,
        process_manager=process_manager,
        context_manager=context_mgr,
        include_project=not worktree,
    )
    tool_tags = _config_tags(cfg) if isinstance(session_tags, str) else session_tags
    # An agent reads its own setting, then its provider profile's; never [app].
    skills_setting = agent_config.skills if agent_config.skills is not None else cfg.profile_skills
    apply_skill_setting(
        tool_registry, project_ctx, skills_setting,
        tool_tags=lambda: tool_tags,
        include_project=not worktree,
    )

    from ayder_cli.agents.tool import REPORT_OUTCOME, OutcomeRecorder

    recorder = outcome_recorder or OutcomeRecorder()
    tool_registry.register_dynamic_tool(REPORT_OUTCOME, recorder.record)

    tool_registry.freeze_agent_tools(agent_config, tool_tags, permissions)
    available = set(tool_registry.get_registered_tools())

    # 5. Build agent system prompt
    identity_prefix = (
        f"You are the specialized agent named '{agent_config.name}'.\n"
        "When asked for your agent name, report this configured name exactly.\n\n"
        "You run inside the project's working directory. Use the tools available "
        "to you to investigate references in the task before reporting missing context.\n"
    )
    if "bash" in available:
        identity_prefix += AGENT_SHELL_BLOCK
    if "read_file" in available:
        identity_prefix += "Read referenced files directly from the working tree.\n"
    if "search_codebase" in available:
        identity_prefix += "Search the codebase for related definitions.\n"
    identity_prefix += "\n"
    deliverable_directive = (
        "\n\n---\n"
        "Put your COMPLETE deliverable in your FINAL message, formatted exactly as the task "
        "requests. Only your final message is returned to the caller — intermediate messages and "
        "tool output are not. Do not truncate it and do not add a separate summary block."
    )
    tool_prompts = tool_registry.get_system_prompts(tags=tool_tags)
    agent_scratch = context.history.scratch_dir if context else None
    if context is None and project_ctx.scratch_dir is not None:
        label = "agent-" + re.sub(r"[^A-Za-z0-9_-]", "-", agent_config.name)
        agent_scratch = new_scratch_dir(project_ctx.root, parent=project_ctx.scratch_dir, label=label)
    if agent_scratch is not None:
        tool_registry.web_state.scratch_dir = agent_scratch.resolve()
    added_paths = project_ctx.added_paths
    started_at = datetime.now().astimezone()
    environment_prompt = build_environment_prompt(
        project_ctx.root, started_at, agent_scratch,
        flags=permission_flags(permissions), added_directories=added_paths,
    )
    system_prompt = (
        identity_prefix + agent_config.system_prompt + environment_prompt
        + tool_prompts + deliverable_directive
    )

    # Freeze agent system prompt after tool schemas are known.
    tool_schemas = tool_registry.get_schemas(tags=tool_tags)
    if context is not None:
        # Environment time changes independently of the actual prompt inputs.
        inputs = (
            identity_prefix, agent_config.system_prompt, tool_schemas, tool_prompts,
            skills_setting, permission_flags(permissions), project_ctx.root, agent_scratch,
            added_paths,
        )
        if context.prompt_inputs == inputs and context.history.messages:
            system_prompt = context.history.messages[0]["content"]
        context.prompt_inputs = inputs
    context_mgr.freeze_system_prompt(system_prompt, tool_schemas)

    llm_provider = _maybe_wrap_with_retry(llm_provider, cfg, context_mgr)

    return RuntimeComponents(
        config=cfg,
        llm_provider=llm_provider,
        process_manager=process_manager,
        project_ctx=project_ctx,
        tool_registry=tool_registry,
        system_prompt=system_prompt,
        context_manager=context_mgr,
        environment_prompt=environment_prompt,
        tool_tags=tool_tags,
        started_at=started_at,
    )

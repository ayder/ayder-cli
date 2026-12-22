"""Extracted TUI command handlers from AyderApp.

Each handler is a standalone function taking (app, args, chat_view) instead of
being a method on AyderApp. This cuts AyderApp roughly in half.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ayder_cli.core.config import list_provider_profiles, load_config_for_provider
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.reasoning import get_effort_label
from ayder_cli.log import LOG_LEVELS, get_logger
from ayder_cli.logging_config import setup_logging
from ayder_cli.prompts import AGENT_RESULTS_GONE, AGENT_RESULTS_UNREAD
import openai

from ayder_cli.providers import evren, provider_orchestrator, ProviderUnavailableError
from ayder_cli.application.runtime_factory import _maybe_wrap_with_retry, apply_skill_setting
from ayder_cli.core.result import ToolError
from ayder_cli.core.skills import SkillInfo, active_skills, render_skill_block, unload_notice
from ayder_cli.tools.builtins.skill import _after_change
from ayder_cli.tui.config_wizard import ConfigWizardScreen
from ayder_cli.tui.screens import (
    AgentListScreen,
    CLISelectScreen,
    EvrenTermsScreen,
    CLIMultiSelectScreen,
    CLIPermissionScreen,
    TaskEditScreen,
)
from ayder_cli.tui.widgets import ActivityBar, ChatView, StatusBar

if TYPE_CHECKING:
    from ayder_cli.tui.app import AyderApp

logger = get_logger("ui")


def command_offered(app: Any, name: str) -> bool:
    """Whether /help and Tab completion offer ``name`` under the active
    profile: /quota only on evren, everything else always."""
    if name == "/quota":
        return evren.is_evren_url(getattr(getattr(app, "config", None), "base_url", None))
    return True


def handle_help(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """List the slash commands; Ctrl+H shows the keyboard shortcuts."""
    lines = ["**Slash commands:**", ""]
    for cmd_name in filter(lambda name: command_offered(app, name), COMMAND_MAP):
        usage, description = COMMAND_HELP[cmd_name]
        # A code span keeps placeholders such as <name>: bare, Markdown reads them as HTML.
        lines.append(f"- `{usage}` — {description}")
    lines += ["", "Keyboard shortcuts: Ctrl+H."]
    chat_view.add_command_output("\n".join(lines))


def handle_provider(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Switch active LLM provider profile from [llm.<name>] config sections."""
    providers = list_provider_profiles()
    current_provider = app.config.provider
    if current_provider not in providers:
        providers.append(current_provider)
    providers = sorted(dict.fromkeys(providers))
    provider_aliases = {p.lower(): p for p in providers}

    if args.strip():
        selected_key = args.strip().lower()
        selected = provider_aliases.get(selected_key)
        if selected is None:
            chat_view.add_system_message(
                f"Unknown provider: {args.strip()}. Choose from: {', '.join(providers)}"
            )
            return
    else:
        # Show interactive select screen
        items = [(p, p) for p in providers]

        def on_provider_selected(selected: str | None) -> None:
            if selected:
                _apply_provider_switch(app, selected, chat_view)

        app.push_screen(
            CLISelectScreen(
                title="Select provider",
                items=items,
                current=current_provider,
                description=f"Currently using: {current_provider}",
            ),
            on_provider_selected,
        )
        return

    _apply_provider_switch(app, selected, chat_view)


def _apply_provider_switch(
    app: "AyderApp", provider: str, chat_view: ChatView
) -> None:
    """Switch provider: build config, create provider, then commit on success.

    The build (config load + provider create) stays eager so a failed build
    reports immediately without enqueuing a turn. Only the state COMMIT is
    deferred into ``prepare`` (run when quiescent) so it never races a turn.
    """
    new_config = load_config_for_provider(provider)

    # Create FIRST - only mutate app state after a successful build.
    try:
        # Wrap like the startup path, so the new provider keeps retry and the
        # stall timeout.
        new_llm = _maybe_wrap_with_retry(
            provider_orchestrator.create(new_config),
            new_config,
            getattr(app, "context_manager", None),
        )
    except ProviderUnavailableError as e:
        chat_view.add_system_message(str(e))   # already actionable; keep current provider
        return
    except (ModuleNotFoundError, ImportError, ValueError) as e:
        chat_view.add_system_message(f"Cannot switch to {provider}: {e}")
        return

    def _prepare() -> None:
        app.config = new_config
        app.llm = new_llm
        app.chat_loop.llm = app.llm
        # The new profile's skills setting: scope, tool exclusion and catalog
        # (the prompt rebuild below reads the registry).
        apply_skill_setting(
            app.registry, app.registry.project_ctx, new_config.session_skills(), app.messages
        )

        # Update model and UI
        app.model = new_config.model
        loop_config = app.chat_loop.config
        loop_config.model = new_config.model
        loop_config.max_context_tokens = new_config.max_context_tokens
        loop_config.max_output_tokens = new_config.max_output_tokens
        loop_config.stop_sequences = list(new_config.stop_sequences)
        app.chat_loop.switch_facts(new_config)
        app.update_system_prompt_model()
        app.refresh_commands()  # /quota is offered on evren only
        _agent_reg = getattr(app, "_agent_registry", None)
        if _agent_reg is not None:
            _agent_reg.set_parent_config(new_config)

        status_bar = app.query_one("#status-bar", StatusBar)
        status_bar.set_model(new_config.model)
        status_bar.set_effort(get_effort_label(new_config))
        status_bar.reset_context_usage()

        chat_view.add_system_message(
            f"Switched to provider: {provider} (model: {new_config.model})"
        )

    app.request_turn(prepare=_prepare, run_loop=False)


def open_config_wizard(
    app: "AyderApp", chat_view: ChatView, *, first_run: bool = False
) -> None:
    """Push the config wizard; its provider switches go through _apply_provider_switch."""
    app.push_screen(
        ConfigWizardScreen(
            project_root=app.registry.project_ctx.root,
            session_provider=lambda: app.config.provider,
            on_switch=lambda name: _apply_provider_switch(app, name, chat_view),
            first_run=first_run,
        )
    )


def handle_config(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Add, edit or delete provider profiles and set the default (config wizard)."""
    open_config_wizard(app, chat_view)


def _epoch(app: AyderApp) -> int:
    """The number of the profile and model in use: every switch of either raises it."""
    return app.chat_loop.facts.snapshot.epoch


async def _list_and_show_models(
    app: AyderApp, chat_view: ChatView, *, terms_prompted: bool = False
) -> None:
    """Async helper to list models and show selector.

    Whatever arrives after a switch of the provider or model, a list, an error or a choice, belongs
    to what the user has left, and is dropped. A choice made in time waits its turn in the queue.
    """
    epoch = _epoch(app)
    try:
        models = await app.llm.list_models()
        if _epoch(app) != epoch:
            return
        if not models:
            chat_view.add_system_message(f"Current model: {app.model}")
            return

        # Show interactive select screen
        items = [(m, m) for m in sorted(models)]

        def on_model_selected(selected: str | None) -> None:
            if selected and _epoch(app) == epoch:
                _request_model(app, chat_view, selected, listed_by=app.llm)

        app.push_screen(
            CLISelectScreen(
                title="Select model",
                items=items,
                current=app.model,
                description=f"Currently using: {app.model}",
            ),
            on_model_selected,
        )
    except Exception as e:  # noqa: BLE001 - slash-command guard: /model reports listing failures in chat rather than killing the app
        logger.opt(exception=True).error("Model listing failed")
        if _epoch(app) != epoch:
            return
        if not terms_prompted and evren.is_evren_terms_error(app.config.base_url, e):
            await _prompt_evren_terms(app, chat_view)
            return
        chat_view.add_system_message(f"Error listing models: {e}")


def handle_quota(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Show the evren account's concurrent requests and token quota."""
    if not evren.is_evren_url(app.config.base_url):
        chat_view.add_system_message("/quota is available for the evren profile only.")
        return
    asyncio.create_task(_show_quota(app, chat_view))


async def _show_quota(app: AyderApp, chat_view: ChatView) -> None:
    try:
        quota = await evren.fetch_quota(evren.make_client(app.config))
    except (openai.APIError, ValueError) as e:
        logger.opt(exception=True).warning("Reading the evren quota failed")
        chat_view.add_system_message(f"Could not read the evren quota: {e}")
        return
    chat_view.add_command_output(evren.format_quota(quota))


async def _prompt_evren_terms(app: AyderApp, chat_view: ChatView) -> None:
    """Show the evren terms; on Approve accept them and list models again.

    A switch of the provider or model meanwhile ends it: nothing more is shown, sent or listed. An
    acceptance that is already on its way still reports, under the name of its profile.
    """
    epoch, profile = _epoch(app), app.config.provider
    client = evren.make_client(app.config)
    try:
        terms = await evren.fetch_terms(client)
    except (openai.APIError, ValueError) as e:
        logger.opt(exception=True).warning("Fetching evren terms failed")
        if _epoch(app) == epoch:
            chat_view.add_system_message(f"Could not load evren terms: {e}")
        return
    if _epoch(app) != epoch:
        return

    def left() -> str:
        return "" if _epoch(app) == epoch else f" for the profile '{profile}'"

    async def _accept_and_relist() -> None:
        if _epoch(app) != epoch:
            return  # switched between the decision and this worker's start
        try:
            accepted = await evren.accept_terms(client, terms.version)
        except openai.APIError as e:
            logger.opt(exception=True).warning("Accepting evren terms failed")
            chat_view.add_system_message(f"Could not accept evren terms{left()}: {e}")
            return
        chat_view.add_system_message(f"Accepted evren terms v{accepted}{left()}.")
        if _epoch(app) == epoch:
            await _list_and_show_models(app, chat_view, terms_prompted=True)

    def on_decision(approved: bool | None) -> None:
        if _epoch(app) != epoch:
            return
        if approved:
            app.run_worker(_accept_and_relist(), exclusive=False)
        else:
            chat_view.add_system_message(
                "evren terms not accepted; models cannot be listed until they are."
            )

    app.push_screen(EvrenTermsScreen(terms), on_decision)


def _request_model(
    app: AyderApp, chat_view: ChatView, model: str, *, listed_by: Any = None
) -> None:
    """Switch to ``model`` once no turn runs. One picked from the list of ``listed_by`` is dropped
    when the provider was switched first; a model asked for first only comes before it."""

    def _prepare() -> None:
        if listed_by is not None and app.llm is not listed_by:
            return
        app.model = model
        app.chat_loop.config.model = model
        app.chat_loop.switch_facts(app.config)
        app.update_system_prompt_model()
        status_bar = app.query_one("#status-bar", StatusBar)
        status_bar.set_model(model)
        status_bar.reset_context_usage()
        chat_view.add_system_message(f"Switched to model: {model}")

    app.request_turn(prepare=_prepare, run_loop=False)


def handle_model(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /model command."""
    if not args.strip():
        # Run async model listing in the background
        asyncio.create_task(_list_and_show_models(app, chat_view))
    else:
        _request_model(app, chat_view, args.strip())


def handle_effort(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Set reasoning effort for this session, or open the effort picker."""
    from ayder_cli.core.reasoning import OPENAI_EFFORTS, OLLAMA_EFFORTS, validate_effort
    from ayder_cli.providers.impl.ollama import OllamaProvider
    from ayder_cli.providers.impl.openai import OpenAIProvider
    from ayder_cli.providers.retry import RetryingProvider

    def choices(driver: str) -> tuple[str, ...]:
        if driver == "openai":
            return ("default", *OPENAI_EFFORTS)
        if driver == "ollama":
            return ("default", "on", "off", *OLLAMA_EFFORTS[1:])
        return ()

    def apply(value: str) -> None:
        def prepare() -> None:
            # Resolve the active driver here: a provider switch may be queued
            # ahead of this change while the current turn is still running.
            driver = app.config.driver
            selected = value.strip().lower()
            if driver == "ollama":
                selected = {"true": "on", "false": "off", "none": "off"}.get(
                    selected, selected
                )
            available = choices(driver)
            if selected not in available:
                chat_view.add_system_message(
                    f"Unsupported effort for {driver}: {value}. "
                    f"Choose from: {', '.join(available) or 'not supported'}."
                )
                return
            updates: dict = {
                "reasoning_effort": None if selected == "default" else selected
            }
            if driver == "ollama" and selected in {"on", "off"}:
                updates = {"reasoning_effort": None, "think": selected == "on"}
            if driver == "ollama" and selected == "default":
                updates["think"] = None
            config = app.config.model_copy(update=updates)
            validate_effort(config.driver, config.reasoning_effort)
            provider = app.llm
            while isinstance(provider, RetryingProvider):
                provider = provider._inner
            if not isinstance(provider, (OpenAIProvider, OllamaProvider)):
                chat_view.add_system_message(
                    "The active provider does not support /effort."
                )
                return
            provider.config = config
            app.config = config
            app.query_one("#status-bar", StatusBar).set_effort(get_effort_label(config))
            agent_registry = getattr(app, "_agent_registry", None)
            if agent_registry is not None:
                agent_registry.set_parent_config(config)
            chat_view.add_system_message(f"Reasoning effort: {selected} ({driver}).")

        app.request_turn(prepare=prepare, run_loop=False)

    available = choices(app.config.driver)
    if not available:
        chat_view.add_system_message(
            "/effort is supported by the openai and ollama drivers."
        )
        return
    if args.strip():
        apply(args)
        return

    current = get_effort_label(app.config)
    app.push_screen(
        CLISelectScreen(
            title="Reasoning effort",
            items=[(value, value) for value in available],
            current=current,
            description=f"Current: {current}. Model support varies.",
        ),
        lambda selected: apply(selected) if selected is not None else None,
    )


def handle_tasks(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /tasks command — show interactive task selector or edit by ID."""
    from ayder_cli.tools.builtins.tasks import (
        _get_tasks_dir,
        _get_task_path_by_id,
        _parse_title,
        _extract_id,
    )

    project_ctx = ProjectContext(".")

    # Direct edit by ID if arg provided
    if args.strip():
        try:
            task_id = int(args.strip())
        except ValueError:
            chat_view.add_system_message(f"Invalid task ID: {args.strip()}")
            return

        task_path = _get_task_path_by_id(project_ctx, task_id)
        if task_path is None:
            chat_view.add_system_message(f"Task TASK-{task_id:03d} not found.")
            return

        _open_task_in_editor(app, task_id, task_path, chat_view)
        return

    # No arg — show interactive select screen
    try:
        tasks_dir = _get_tasks_dir(project_ctx)

        if not tasks_dir.exists():
            chat_view.add_system_message(
                "No tasks directory found. Create tasks first with /plan."
            )
            return

        items = []
        task_paths = {}

        for task_file in sorted(tasks_dir.glob("*.md")):
            task_id = _extract_id(task_file.name)
            if task_id is None:
                continue

            title = _parse_title(task_file)
            content = task_file.read_text(encoding="utf-8")

            status = "pending"
            if "- **status:** done" in content.lower():
                status = "done"
            elif "- **status:** in_progress" in content.lower():
                status = "in_progress"

            status_icon = (
                "✓" if status == "done" else "○" if status == "pending" else "◐"
            )
            display = f"TASK-{task_id:03d}: {title} [{status_icon}]"

            items.append((str(task_id), display))
            task_paths[str(task_id)] = task_file

        if not items:
            chat_view.add_system_message(
                "No tasks found. Create tasks first with /plan."
            )
            return

        def on_task_selected(selected: str | None) -> None:
            if selected:
                tid = int(selected)
                path = task_paths.get(selected)
                if path:
                    _open_task_in_editor(app, tid, path, chat_view)

        app.push_screen(
            CLISelectScreen(
                title="Select task to edit",
                items=items,
                description=f"{len(items)} task(s) found • Enter to edit • Esc to cancel",
            ),
            on_task_selected,
        )

    except Exception as e:  # noqa: BLE001 - slash-command guard: /tasks reports listing failures in chat rather than killing the app
        logger.opt(exception=True).error("Task listing failed for /tasks")
        chat_view.add_system_message(f"Error listing tasks: {e}")


_TOOL_TABLE_CHROME = 14  # /tools: table borders and padding plus the reply's margins


def _fit_lines(text: str, width: int, rows: int) -> str:
    """``text`` cut at a word to what wraps into ``rows`` lines of ``width``,
    ending in "…" when cut."""
    import textwrap

    wrapped = textwrap.wrap(" ".join(text.split()), width)
    if len(wrapped) <= rows:
        return " ".join(wrapped)
    kept = wrapped[:rows]
    kept[-1] = textwrap.shorten(kept[-1] + " " + wrapped[rows], width - 1, placeholder="") + "…"
    return " ".join(kept)


def handle_tools(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /tools command - list currently enabled tools."""
    try:
        tags = app.chat_loop.config.tool_tags
        schemas = app.registry.get_schemas(tags=tags)

        if not schemas:
            chat_view.add_system_message("No tools enabled.")
            return

        tag_str = ", ".join(sorted(tags)) if tags else "all"
        names = [tool.get("function", {}).get("name", "Unknown") for tool in schemas]
        # The description column: the chat's width less the name column, the
        # table's borders and padding, and the reply's margins.
        column = max(20, chat_view.size.width - max(map(len, names)) - _TOOL_TABLE_CHROME)
        lines = [f"**Enabled tools** (tags: {tag_str})", "", "| Tool | Description |", "|---|---|"]
        for name, tool in zip(names, schemas):
            desc = tool.get("function", {}).get("description") or "No description provided."
            lines.append(f"| `{name}` | {_cell(_fit_lines(desc, column, 3))} |")

        chat_view.add_command_output("\n".join(lines))
    except Exception as e:  # noqa: BLE001 - slash-command guard: /tools reports listing failures in chat rather than killing the app
        logger.opt(exception=True).error("Tool listing failed")
        chat_view.add_system_message(f"Error listing tools: {e}")


def handle_rename(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Rename this session's messaging handle (/rename <name>)."""
    name = args.strip()
    if not name:
        chat_view.add_system_message(
            f"Session name: {app.session_name()}\nUsage: /rename <name>"
        )
        return
    # The name is published to peers and appears inside their message envelope,
    # which cannot carry quotes, angle brackets or newlines.
    if len(name) > 64 or any(ch in name for ch in '"<>\n\r'):
        chat_view.add_system_message(
            "Invalid name: up to 64 characters, no quotes, angle brackets or newlines."
        )
        return
    chat_view.add_system_message(f"Session renamed to: {app.rename_session(name)}")


def handle_verbose(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /verbose command."""
    # Loop-safe scalar mutation: apply immediately (NOT deferred), same as
    # /permission — toggling a debug flag does not race the running turn.
    current = getattr(app, "_verbose_mode", False)
    app._verbose_mode = not current
    if hasattr(app, "chat_loop"):
        app.chat_loop.config.verbose = app._verbose_mode
    status = "ON" if app._verbose_mode else "OFF"
    chat_view.add_system_message(f"Verbose mode: {status}")


def handle_logging(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Open log-level picker and apply level for this session."""
    from dataclasses import replace

    current_level = getattr(app, "_logging_level", "NONE")

    if args.strip():
        selected = args.strip().upper()
        if selected not in LOG_LEVELS:
            chat_view.add_system_message(
                f"Invalid level: {selected}. Choose from: {', '.join(LOG_LEVELS)}"
            )
            return
        app._log_settings = replace(app._log_settings, level=selected)
        effective = setup_logging(app._log_settings)
        app._logging_level = effective
        log_path = Path(app.config.logging_file_path).expanduser().absolute()
        chat_view.add_system_message(
            f"Logging level set to {effective} (session only). Logs: {log_path}"
        )
        return

    items = [(level, level) for level in LOG_LEVELS]

    def on_logging_selected(selected: str | None) -> None:
        if selected:
            app._log_settings = replace(app._log_settings, level=selected)
            effective = setup_logging(app._log_settings)
            app._logging_level = effective
            log_path = Path(app.config.logging_file_path).expanduser().absolute()
            chat_view.add_system_message(
                f"Logging level set to {effective} (session only). Logs: {log_path}"
            )

    app.push_screen(
        CLISelectScreen(
            title="Select logging level",
            items=items,
            current=current_level,
            description=f"Current level: {current_level}",
        ),
        on_logging_selected,
    )


def _withdraw_result_notices(messages: list[dict]) -> list[dict]:
    """``messages`` where no notice asks for agent results any more. Each keeps its place, because
    the model has answered it."""
    asks = AGENT_RESULTS_UNREAD.partition("{n}")[2]
    return [
        {**message, "content": AGENT_RESULTS_GONE}
        if message.get("role") == "user" and str(message.get("content")).endswith(asks)
        else message
        for message in messages
    ]


def handle_compact(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /compact command."""
    from ayder_cli.prompts import COMPACT_COMMAND_PROMPT_TEMPLATE

    registry = getattr(app, "_agent_registry", None)

    def blocked() -> bool:
        if registry is None:
            return False
        _, names = registry.compaction_check()
        if names:
            chat_view.add_system_message(f"Cannot compact. Busy agents: {', '.join(names)}.")
        return bool(names)

    if blocked():
        return
    if len(app.messages) <= 1:
        chat_view.add_system_message("No conversation to compact.")
        return

    chat_view.add_system_message("Compacting: summarize → save → clear → load")
    prepared = False
    earlier: list[dict] = []
    revoke: Callable[[], bool] | None = None
    clears = 0

    def _prepare() -> None:
        nonlocal prepared, revoke, clears
        if blocked():
            return
        earlier.extend(app.messages)
        # Read post-turn state (not a stale snapshot taken at dispatch).
        from ayder_cli.application.message_contract import (
            get_message_role,
            get_message_content,
        )

        conversation_text = ""
        for msg in app.messages:
            role = get_message_role(msg)
            if role in ("user", "assistant"):
                content = get_message_content(msg)
                conversation_text += f"[{role}] {content}\n\n"

        system_msg = None
        if app.messages and get_message_role(app.messages[0]) == "system":
            system_msg = app.messages[0]
        app.messages.clear()
        if system_msg:
            app.messages.append(system_msg)

        compact_prompt = COMPACT_COMMAND_PROMPT_TEMPLATE.format(
            conversation_text=conversation_text
        )
        app.messages.append({"role": "user", "content": compact_prompt})
        if registry is not None:
            clears = registry.clear_epoch
            revoke = registry.revocable_generation()
        prepared = True

    def _undo() -> None:
        """The conversation goes on uncompacted, with its agent results within reach. If a skill
        change has put them out of reach meanwhile, their notices go. A session that was cleared
        meanwhile gets nothing back."""
        if registry is None or revoke is None or revoke():
            app.messages[:] = earlier
        elif registry.clear_epoch == clears:
            app.messages[:] = _withdraw_result_notices(earlier)

    app.request_turn(prepare=_prepare, run_loop=lambda: prepared, prompt=True, undo=_undo)


def handle_plan(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /plan command."""
    from ayder_cli.prompts import PLANNING_PROMPT_TEMPLATE

    if not args.strip():
        chat_view.add_system_message(
            "Usage: /plan <task description>\nExample: /plan Implement user authentication"
        )
        return

    planning_prompt = PLANNING_PROMPT_TEMPLATE.format(task_description=args.strip())
    chat_view.add_system_message(f"Planning: {args.strip()[:50]}...")

    def _prepare() -> None:
        app.messages.append({"role": "user", "content": planning_prompt})

    app.request_turn(prepare=_prepare, prompt=True)


def handle_ask(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /ask command."""
    q = args.strip()
    if not q:
        chat_view.add_system_message(
            "Usage: /ask <question>\nExample: /ask What is Python?"
        )
        return

    chat_view.add_user_message(q)

    def _prepare() -> None:
        app.messages.append({"role": "user", "content": q})

    app.request_turn(prepare=_prepare, no_tools=True, prompt=True)


def handle_implement(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /implement command — interactive task picker or implement by ID."""
    from ayder_cli.tools.builtins.tasks import (
        _get_tasks_dir,
        _get_task_path_by_id,
        _parse_title,
        _extract_id,
    )
    from ayder_cli.prompts import TASK_EXECUTION_PROMPT_TEMPLATE

    project_ctx = ProjectContext(".")

    # Direct implement by ID if arg provided
    if args.strip():
        try:
            task_id = int(args.strip())
        except ValueError:
            chat_view.add_system_message(f"Invalid task ID: {args.strip()}")
            return

        task_path = _get_task_path_by_id(project_ctx, task_id)
        if task_path is None:
            chat_view.add_system_message(f"Task TASK-{task_id:03d} not found.")
            return

        title = _parse_title(task_path)
        rel_path = project_ctx.to_relative(task_path)
        command = TASK_EXECUTION_PROMPT_TEMPLATE.format(task_path=rel_path)
        chat_view.add_system_message(f"Running TASK-{task_id:03d}: {title}")

        def _prepare() -> None:
            app.messages.append({"role": "user", "content": command})

        app.request_turn(prepare=_prepare, prompt=True)
        return

    # No arg — show interactive select screen
    try:
        tasks_dir = _get_tasks_dir(project_ctx)

        if not tasks_dir.exists():
            chat_view.add_system_message(
                "No tasks directory found. Create tasks first with /plan."
            )
            return

        items = []
        task_paths = {}

        for task_file in sorted(tasks_dir.glob("*.md")):
            tid = _extract_id(task_file.name)
            if tid is None:
                continue

            title = _parse_title(task_file)
            content = task_file.read_text(encoding="utf-8")

            status = "pending"
            if "- **status:** done" in content.lower():
                status = "done"
            elif "- **status:** in_progress" in content.lower():
                status = "in_progress"

            status_icon = (
                "✓" if status == "done" else "○" if status == "pending" else "◐"
            )
            display = f"TASK-{tid:03d}: {title} [{status_icon}]"

            items.append((str(tid), display))
            task_paths[str(tid)] = task_file

        if not items:
            chat_view.add_system_message(
                "No tasks found. Create tasks first with /plan."
            )
            return

        def on_task_selected(selected: str | None) -> None:
            if selected:
                path = task_paths.get(selected)
                if path:
                    t_id = int(selected)
                    t_title = _parse_title(path)
                    rel = project_ctx.to_relative(path)
                    cmd = TASK_EXECUTION_PROMPT_TEMPLATE.format(task_path=rel)
                    chat_view.add_system_message(
                        f"Running TASK-{t_id:03d}: {t_title}"
                    )

                    def _prepare(command=cmd) -> None:
                        app.messages.append({"role": "user", "content": command})

                    app.request_turn(prepare=_prepare, prompt=True)

        app.push_screen(
            CLISelectScreen(
                title="Select task to implement",
                items=items,
                description=f"{len(items)} task(s) found • Enter to implement • Esc to cancel",
            ),
            on_task_selected,
        )

    except Exception as e:  # noqa: BLE001 - slash-command guard: /implement reports listing failures in chat rather than killing the app
        logger.opt(exception=True).error("Task listing failed for /implement")
        chat_view.add_system_message(f"Error listing tasks: {e}")


def _open_task_in_editor(
    app: AyderApp, task_id: int, task_path, chat_view: ChatView
) -> None:
    """Open task in an in-app TextArea editor screen."""
    from pathlib import Path

    path = Path(task_path)
    try:
        content = path.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001 - file boundary: an unreadable task file is reported in chat, not raised into the app
        logger.opt(exception=True).error("Failed to read task file {}", path)
        chat_view.add_system_message(f"Error reading task: {e}")
        return

    def on_edit_result(new_content: str | None) -> None:
        if new_content is None:
            chat_view.add_system_message("Edit cancelled.")
            return
        try:
            path.write_text(new_content, encoding="utf-8")
            chat_view.add_system_message(f"Task TASK-{task_id:03d} saved.")
        except Exception as e:  # noqa: BLE001 - file boundary: a failed task save is reported in chat from a screen callback
            logger.opt(exception=True).error("Failed to save task file {}", path)
            chat_view.add_system_message(f"Error saving task: {e}")

    app.push_screen(
        TaskEditScreen(title=f"TASK-{task_id:03d}", content=content), on_edit_result
    )


def _open_note_in_editor(
    app: "AyderApp", note_path, display_name: str, chat_view: ChatView
) -> None:
    """Open a note file in the in-app TextArea editor."""
    from pathlib import Path

    path = Path(note_path)
    try:
        content = path.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001 - file boundary: an unreadable note file is reported in chat, not raised into the app
        logger.opt(exception=True).error("Failed to read note file {}", path)
        chat_view.add_system_message(f"Error reading note: {e}")
        return

    def on_edit_result(new_content: str | None) -> None:
        if new_content is None:
            chat_view.add_system_message("Edit cancelled.")
            return
        try:
            path.write_text(new_content, encoding="utf-8")
            chat_view.add_system_message(f"Note '{display_name}' saved.")
        except Exception as e:  # noqa: BLE001 - file boundary: a failed note save is reported in chat from a screen callback
            logger.opt(exception=True).error("Failed to save note file {}", path)
            chat_view.add_system_message(f"Error saving note: {e}")

    app.push_screen(
        TaskEditScreen(title=display_name, content=content), on_edit_result
    )


def handle_notes(app: "AyderApp", args: str, chat_view: ChatView) -> None:
    """Browse and edit notes in .ayder/notes/ — optional filename argument to open directly."""
    project_ctx = ProjectContext(".")
    notes_dir = project_ctx.root / ".ayder" / "notes"

    # Direct open by filename/stem if arg provided
    if args.strip():
        name = args.strip()
        # Try exact match, then .md extension
        candidates = [
            notes_dir / name,
            notes_dir / f"{name}.md",
        ]
        note_path = next((p for p in candidates if p.exists()), None)
        if note_path is None:
            chat_view.add_system_message(
                f"Note '{name}' not found in .ayder/notes/."
            )
            return
        _open_note_in_editor(app, note_path, note_path.name, chat_view)
        return

    # No arg — show interactive select screen
    try:
        if not notes_dir.exists():
            chat_view.add_system_message(
                "No notes directory found (.ayder/notes/). "
                "Create a note first with the note tool."
            )
            return

        note_files = sorted(notes_dir.glob("*.md"))
        if not note_files:
            chat_view.add_system_message(
                "No notes found in .ayder/notes/. "
                "Create a note first with the note tool."
            )
            return

        items = []
        note_paths: dict[str, Path] = {}
        for note_file in note_files:
            key = note_file.name
            # Show stem as display label, full name as key
            items.append((key, note_file.stem))
            note_paths[key] = note_file

        def on_note_selected(selected: str | None) -> None:
            if selected:
                path = note_paths.get(selected)
                if path:
                    _open_note_in_editor(app, path, selected, chat_view)

        app.push_screen(
            CLISelectScreen(
                title="Select note to edit",
                items=items,
                description=(
                    f"{len(items)} note(s) • ↑↓ navigate • Enter to edit • Esc to cancel"
                ),
            ),
            on_note_selected,
        )

    except Exception as e:  # noqa: BLE001 - slash-command guard: /notes reports listing failures in chat rather than killing the app
        logger.opt(exception=True).error("Note listing failed")
        chat_view.add_system_message(f"Error listing notes: {e}")


def handle_archive(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /archive-completed-tasks command."""
    import shutil
    from ayder_cli.tools.builtins.tasks import _get_tasks_dir, _extract_id, _parse_title

    project_ctx = ProjectContext(".")
    tasks_dir = _get_tasks_dir(project_ctx)

    if not tasks_dir.exists():
        chat_view.add_system_message("No tasks directory found.")
        return

    archive_dir = tasks_dir.parent / "task_archive"
    archived = []

    for task_file in sorted(tasks_dir.glob("*.md")):
        task_id = _extract_id(task_file.name)
        if task_id is None:
            continue
        content = task_file.read_text(encoding="utf-8")
        if "- **status:** done" in content.lower():
            title = _parse_title(task_file)
            archive_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(task_file), str(archive_dir / task_file.name))
            archived.append((task_id, title))

    if not archived:
        chat_view.add_system_message("No completed tasks to archive.")
    else:
        lines = "\n".join(f"  TASK-{tid:03d}: {title}" for tid, title in archived)
        chat_view.add_system_message(
            f"Archived {len(archived)} completed task(s):\n{lines}"
        )


def handle_addir(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """List or extend this session's file tool roots, even during a turn."""
    project = app.registry.project_ctx
    added = app.added_directories
    if not args.strip():
        chat_view.add_system_message(
            "\n".join(map(str, added.paths)) or "No added directories."
        )
        return

    try:
        path = project.resolve_path(args)
        if not path.exists():
            chat_view.add_system_message(f"Directory does not exist: {path}")
            return
        if not path.is_dir():
            chat_view.add_system_message(f"Not a directory: {path}")
            return
    except (OSError, RuntimeError, ValueError) as exc:
        chat_view.add_system_message(f"Could not resolve {args}: {exc}")
        return

    if project.contains(path):
        chat_view.add_system_message(f"Already reachable: {path}")
        return
    added.paths += (path,)
    app.refresh_workspace()
    chat_view.add_system_message(f"Added directory: {path}")


def handle_permission(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Handle /permission command -- open permission toggle screen."""

    def on_result(new_permissions: set | None):
        if new_permissions is not None:
            # Loop-safe scalar mutation: apply immediately (NOT deferred) so a
            # grant/revoke takes effect on the in-flight turn. on_result runs on
            # the event loop, and `permissions` is a single config field read at
            # each tool gate — no race with the cooperatively-scheduled chat loop.
            app.permissions = new_permissions
            app.chat_loop.config.permissions = new_permissions
            status_bar = app.query_one("#status-bar", StatusBar)
            status_bar.update_permissions(new_permissions)
            mode_str = "".join(sorted(new_permissions))
            chat_view.add_system_message(f"Permissions updated: mode {mode_str}")

    app.push_screen(CLIPermissionScreen(app.permissions), on_result)


def _load_skill_for_user(
    app: "AyderApp",
    info: SkillInfo,
    command: str,
    chat_view: ChatView,
) -> bool:
    """Append ``info``'s block (plus an optional command) as a user message.

    Returns True when a user message was appended, so a command can run. With
    the skill already active, the command alone is appended.
    """
    active = [load.name for load in active_skills(app.messages)]
    if info.name in active:
        chat_view.add_system_message(f"Skill '{info.name}' is already active.")
        if not command:
            return False
        app.messages.append({"role": "user", "content": command})
        chat_view.add_user_message(command)
        return True
    block = render_skill_block(info)
    if isinstance(block, ToolError):
        chat_view.add_system_message(str(block))
        return False
    content = f"{block}\n\n{command}" if command else block
    app.messages.append({"role": "user", "content": content})
    chat_view.add_system_message(f"Activated skill: {info.name}")
    if command:
        chat_view.add_user_message(command)
    _after_change(app)
    return True


def handle_skill(app: "AyderApp", args: str, chat_view: ChatView) -> None:
    """Load a skill as a user message: /skill <name> [command], or a picker."""
    skills = app.registry.skill_scope.all_skills()

    if not skills:
        chat_view.add_system_message("No skills found.")
        return

    by_name: dict[str, SkillInfo] = {info.name: info for info in skills}

    if args.strip():
        parts = args.strip().split(None, 1)
        name = parts[0]
        command = parts[1] if len(parts) > 1 else ""
        match = by_name.get(name)
        if match is None:
            chat_view.add_system_message(
                f"Unknown skill: '{name}'. Available: {', '.join(by_name)}"
            )
            return

        loaded = False

        def _prepare() -> None:
            nonlocal loaded
            loaded = _load_skill_for_user(app, match, command, chat_view)

        app.request_turn(
            prepare=_prepare, run_loop=lambda: loaded and bool(command), prompt=command
        )
        return

    current = ", ".join(load.name for load in active_skills(app.messages))
    items = [(info.name, f"{info.name} ({info.layer})") for info in skills]

    def on_skill_selected(selected: str | None) -> None:
        if selected:
            chosen = by_name[selected]

            def _prepare() -> None:
                _load_skill_for_user(app, chosen, "", chat_view)

            app.request_turn(prepare=_prepare, run_loop=False)

    app.push_screen(
        CLISelectScreen(
            title="Select skill",
            items=items,
            current=current,
            description=f"Active: {current or 'none'}",
        ),
        on_skill_selected,
    )


def do_clear(app: AyderApp, chat_view: ChatView) -> None:
    """Clear conversation history and reset context-manager counters.

    Called by both ``/clear`` and Ctrl+L (``action_clear``). The wipe (and the
    pre-wipe recovery snapshot, which READS the conversation) is deferred into
    ``prepare`` and enqueued with ``run_loop=False`` so it runs only when the
    turn consumer is quiescent — serializing Ctrl+L too.

    Before wiping, snapshots the current conversation into the recovery slot
    `latest-context-before-clear` so the user (or a future LLM turn) can
    inspect what was cleared by loading it.
    """

    async def _prepare() -> None:
        from ayder_cli.application.message_contract import get_message_role
        from ayder_cli.tools.builtins.context import snapshot_conversation_for_clear

        registry = getattr(app, "registry", None)
        project_ctx = getattr(registry, "project_ctx", None) if registry else None
        recovery_slot = None
        if project_ctx is not None:
            recovery_slot = snapshot_conversation_for_clear(project_ctx, app)

        agents = getattr(app, "_agent_registry", None)
        if agents is not None:
            failure = await agents.clear_session()
            if isinstance(failure, ToolError):
                chat_view.add_system_message(
                    f"Could not clear all agent contexts. {failure}"
                )
                return
            agents.new_generation()
            app.query_one("#activity-bar", ActivityBar).set_agents_running(0)
            app._maybe_stop_activity_timer()
        app._pending_compact = None

        if app.messages:
            if get_message_role(app.messages[0]) == "system":
                system_msg = app.messages[0]
                app.messages.clear()
                app.messages.append(system_msg)
            else:
                app.messages.clear()

        context_manager = getattr(app, "context_manager", None)
        if context_manager is not None and hasattr(context_manager, "clear"):
            context_manager.clear()
        chat_loop = getattr(app, "chat_loop", None)
        if chat_loop is not None:
            chat_loop.facts.forget_reply()
            app.query_one("#status-bar", StatusBar).reset_context_usage()

        chat_view.clear_messages()
        if recovery_slot is not None:
            chat_view.add_system_message(
                f"Conversation history cleared. Snapshot saved to slot '{recovery_slot}' "
                f"(use context(action='load', name='{recovery_slot}') to inspect)."
            )
        else:
            chat_view.add_system_message("Conversation history cleared.")

    app.request_turn(prepare=_prepare, run_loop=False)


def handle_save_context(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """/context save <name>: the model summarizes the conversation into a slot."""
    from ayder_cli.application.message_contract import (
        get_message_content,
        get_message_role,
    )
    from ayder_cli.prompts import SAVE_CONTEXT_COMMAND_PROMPT_TEMPLATE

    name = args.strip() or "session"
    if len(app.messages) <= 1:
        chat_view.add_system_message("No conversation to save.")
        return

    chat_view.add_system_message(f"Saving context to slot '{name}'...")

    def _prepare() -> None:
        # Read post-turn state (not a stale snapshot taken at dispatch).
        conversation_text = ""
        for message in app.messages:
            role = get_message_role(message)
            if role in ("user", "assistant"):
                content = get_message_content(message)
                conversation_text += f"[{role}] {content}\n\n"

        prompt = SAVE_CONTEXT_COMMAND_PROMPT_TEMPLATE.format(
            name=name,
            conversation_text=conversation_text,
        )
        app.messages.append({"role": "user", "content": prompt})

    app.request_turn(prepare=_prepare, prompt=True)


def handle_load_context(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """/context load <name>: load a context slot into the conversation."""
    name = args.strip()
    if not name:
        chat_view.add_system_message("Usage: /context load <name>")
        return

    result = app.registry.execute("context", {"action": "load", "name": name})
    if getattr(result, "is_error", False):
        chat_view.add_system_message(str(result))
        return

    content = f"[Loaded context '{name}']\n\n{str(result)}"
    chat_view.add_system_message(f"Loaded context from slot '{name}'.")

    def _prepare() -> None:
        app.messages.append({"role": "user", "content": content})

    app.request_turn(prepare=_prepare, run_loop=False)


def _cell(text: str) -> str:
    """``text`` as one Markdown table cell: ``|`` escaped, and ``<``, which
    Markdown would read as the start of an HTML tag and drop with what follows."""
    return " ".join(text.split()).replace("|", "\\|").replace("<", "\\<")


def _text_cell(text: str) -> str:
    """``text`` as a table cell shown as typed: Markdown emphasis and code
    characters escaped too (for names and times, not for descriptions)."""
    return _cell(re.sub(r"([\\`*_\[\]])", r"\\\1", text))


def _code(text: str) -> str:
    """``text`` as one inline code span, whatever backticks it holds."""
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}" if "`" in text else f"`{text}`"


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def format_context_list(entries: list[dict]) -> str:
    """The context tool's slot list as a Markdown table."""
    if not entries:
        return "No saved contexts."
    lines = ["**Saved contexts**", "", "| Name | Saved | Size |", "|---|---|---|"]
    for entry in entries:
        name = str(entry.get("name", ""))
        if entry.get("unreadable"):
            name += " (unreadable)"
        saved = str(entry.get("saved_at") or "")[:16].replace("T", " ") or "—"
        lines.append(
            f"| {_text_cell(name)} | {_text_cell(saved)} | {_size(int(entry.get('size_bytes', 0)))} |"
        )
    return "\n".join(lines)


def _count(n: int | None) -> str:
    return "not reported" if n is None else f"{n:,}"


def _reply_lines(reply: dict | None) -> list[str]:
    if reply is None:
        return ["- No reply yet"]
    return [
        f"- Prompt tokens: {_count(reply['prompt_tokens'])}"
        f" · from cache: {_count(reply['cached_tokens'])}",
        f"- Reply tokens: {_count(reply['completion_tokens'])}"
        f" · reasoning: {_count(reply['reasoning_tokens'])}",
        f"- Stopped: {(reply['stop'] or 'not reported').replace('_', ' ')}",
    ]


def _limit_line(label: str, limits: dict, field: str) -> str:
    if limits[field] is None:
        return f"- {label}: unknown"
    source = limits["source"].get(field)
    return f"- {label}: {limits[field]:,}" + (f" ({_text_cell(source)})" if source else "")


def format_context_stats(stats: dict) -> str:
    """The context tool's stats as Markdown lists: ayder's own estimate, what the server counted
    for the last reply, and the limits it serves."""
    total, available = stats["total_tokens"], stats["available_tokens"]
    cache = str(stats.get("cache_state") or "n/a")
    ratio = stats.get("cache_hit_ratio")
    if isinstance(ratio, (int, float)):
        cache += f", {ratio:.0%} hits"
    return "\n".join([
        "**Context**",
        "",
        f"- Tokens: {total:,} of {total + available:,} ({stats['utilization_percent']:.1f}%)",
        f"- Messages: {stats['message_count']} · compactions: {stats['compaction_count']}"
        f" ({stats['messages_compacted']} messages compacted)",
        f"- Cache: {cache}",
        f"- Saved contexts: {stats['saved_contexts_count']}",
        "",
        "**Last reply, as the server counted it**",
        "",
        *_reply_lines(stats["last_reply"]),
        "",
        "**Model limits, as served**",
        "",
        _limit_line("Window", stats["limits"], "window"),
        _limit_line("Prompt", stats["limits"], "max_input"),
        _limit_line("Reply", stats["limits"], "max_output"),
    ])


def handle_list_contexts(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """/context list: the saved context slots."""
    result = app.registry.execute("context", {"action": "list"})
    if getattr(result, "is_error", False):
        chat_view.add_system_message(str(result))
        return
    chat_view.add_command_output(format_context_list(json.loads(str(result))))


def handle_context_stats(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """/context stats: token and cache usage."""
    result = app.registry.execute("context", {"action": "stats"})
    if getattr(result, "is_error", False):
        chat_view.add_system_message(str(result))
        return
    chat_view.add_command_output(format_context_stats(json.loads(str(result))))


CONTEXT_USAGE = "Usage: /context [stats | list | save <name> | load <name>]"


def handle_context(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """/context stats | list | save <name> | load <name>; alone, stats."""
    word, _, rest = args.strip().partition(" ")
    handler = {
        "": handle_context_stats,
        "stats": handle_context_stats,
        "list": handle_list_contexts,
        "save": handle_save_context,
        "load": handle_load_context,
    }.get(word.lower())
    if handler is None:
        chat_view.add_system_message(CONTEXT_USAGE)
        return
    handler(app, rest, chat_view)



def _builtin_tags() -> set[str]:
    from ayder_cli.tools.definition import _BUILTIN_DEFINITIONS

    tags = {tag for tool in _BUILTIN_DEFINITIONS for tag in tool.tags}
    return tags | {"agents"}  # registered dynamically


def _available_plugin_tags(tool_definitions, statuses) -> list[str]:
    """Include inactive plugins with badges and exclude every built-in tag."""
    tags = {tag for tool in tool_definitions for tag in tool.tags}
    tags.update(statuses)
    return sorted(tags - _builtin_tags())


def _refresh_status_badges(app: "AyderApp") -> None:
    """Re-render status-bar plugin badges after the enabled tags change, so a
    disabled plugin (e.g. mcp) greys out and a re-enabled one regains its colour."""
    try:
        from ayder_cli.tui.widgets import StatusBar

        app.query_one("#status-bar", StatusBar).refresh_plugin_badges()
    except Exception:  # noqa: BLE001 - status-bar guard: badge refresh is cosmetic and must not kill the app
        logger.opt(exception=True).debug("Status-bar badge refresh failed")


def _enabled_tags(tool_tags, available: list[str]) -> set[str]:
    """The enabled tags; ``None`` (no filter) means every available one."""
    if tool_tags is None:
        return _builtin_tags().union(available)
    return set(tool_tags)


def _unload_unavailable_skills(app: "AyderApp", chat_view: ChatView) -> None:
    """Unload active skills whose plugin the new tags switched off (P3)."""
    scope = app.registry.skill_scope
    if scope is None:
        return
    offered = {info.name for info in scope.plugin_skills(app.chat_loop.config.tool_tags)}
    from_plugins = {info.name for info in scope.plugin_skills(None)}
    active = [load.name for load in active_skills(app.messages)]
    gone = [name for name in active if name in from_plugins and name not in offered]
    if not gone:
        return
    app.messages.append({"role": "user", "content": unload_notice(gone)})
    _after_change(app)
    chat_view.add_system_message(f"Unloaded skills of disabled plugins: {', '.join(gone)}")


def _after_plugin_change(app: "AyderApp", chat_view: ChatView) -> None:
    """Rebuild the prompt for the new tags and unload what they switched off."""
    app.update_system_prompt_model()
    _unload_unavailable_skills(app, chat_view)


def handle_plugin(app: "AyderApp", args: str, chat_view: ChatView) -> None:
    """Toggle installed plugins by tag."""
    from ayder_cli.tools.definition import _GLOBAL_PLUGIN_DEFS
    from ayder_cli.tools import plugin_status

    available_plugins_list = _available_plugin_tags(
        (*_GLOBAL_PLUGIN_DEFS, *app.registry.project_plugins), plugin_status.get_all()
    )

    # Read current tags for the (eager) picker display; the MUTATION of
    # chat_loop.config.tool_tags is deferred into prepare (run_loop=False).
    current_tags = _enabled_tags(app.chat_loop.config.tool_tags, available_plugins_list)

    if args.strip():
        plugin_name = args.strip().lower()
        if plugin_name in _builtin_tags():
            chat_view.add_system_message(f"'{plugin_name}' is a built-in tag, not a plugin.")
            return
        if plugin_name not in available_plugins_list:
            chat_view.add_system_message(
                f"Unknown plugin: '{plugin_name}'. "
                f"Available: {', '.join(available_plugins_list)}"
            )
            return

        def _prepare() -> None:
            # Re-read tool_tags at turn-prep so we toggle against current state.
            tags = _enabled_tags(app.chat_loop.config.tool_tags, available_plugins_list)
            if plugin_name in tags:
                tags.remove(plugin_name)
                status = "disabled"
            else:
                tags.add(plugin_name)
                status = "enabled"
            app.chat_loop.config.tool_tags = frozenset(tags)
            _refresh_status_badges(app)
            chat_view.add_system_message(f"Plugin '{plugin_name}' {status}.")
            _after_plugin_change(app, chat_view)

        app.request_turn(prepare=_prepare, run_loop=False)
    else:
        # Show multi-select screen
        items = []
        for p in available_plugins_list:
            items.append((p, p))

        currently_selected = {
            p for p in available_plugins_list if p in current_tags
        }

        def on_plugins_confirmed(result: set[str] | None) -> None:
            if result is None:
                return  # Cancelled

            def _prepare() -> None:
                tags = _enabled_tags(app.chat_loop.config.tool_tags, available_plugins_list)
                tags.difference_update(available_plugins_list)
                tags.update(result.intersection(available_plugins_list))
                app.chat_loop.config.tool_tags = frozenset(tags)
                _refresh_status_badges(app)
                enabled = sorted(result)
                chat_view.add_system_message(
                    f"Plugins updated: {', '.join(enabled) if enabled else 'none enabled'}"
                )
                _after_plugin_change(app, chat_view)

            app.request_turn(prepare=_prepare, run_loop=False)

        app.push_screen(
            CLIMultiSelectScreen(
                title="Toggle Tool Plugins",
                items=items,
                selected=currently_selected,
                description="Space to toggle, Enter to confirm, Esc to cancel",
            ),
            on_plugins_confirmed,
        )


def handle_agent(app: "AyderApp", args: str, chat_view: "ChatView") -> None:
    """Dispatch, list, stop or destroy agents."""
    from ayder_cli.agents.definition import AGENT_NAME
    from ayder_cli.tui.screens import context_lines
    from ayder_cli.agents.catalog import IMPORT_HINT

    parts = args.strip().split(None, 1)
    registry = app._agent_registry
    if not parts or parts[0] == "list":
        payload = registry.list_payload()
        if not payload["agents"]:
            chat_view.add_system_message(payload.get("problem") or IMPORT_HINT)
            return

    if not parts:
        def on_agent_selected(name: str | None) -> None:
            if not name or not AGENT_NAME.fullmatch(name):
                return
            from textual.widgets import TextArea

            try:
                input_widget = app.query_one("#chat-input", TextArea)
            except Exception:  # noqa: BLE001 - widget lookup guard: without the chat input there is nothing to prefill
                logger.opt(exception=True).debug(
                    "Chat input lookup failed; cannot prefill the /agent command"
                )
                return
            input_widget.text = f"/agent {name} "
            try:
                input_widget.focus()
            except Exception:  # noqa: BLE001 - focus guard: failing to focus the chat input must not kill the app
                logger.opt(exception=True).debug(
                    "Could not focus the chat input after agent selection"
                )

        app.push_screen(
            AgentListScreen(registry=registry, initial=payload),
            on_agent_selected,
        )
        return

    subcommand = parts[0]

    if subcommand == "list":
        agents = payload["agents"]
        lines = ["**Agents**", ""]
        if warning := payload.get("problem"):
            lines.extend(_code(line) for line in warning.splitlines())
            lines.append("")
        for row in agents:
            name = row["name"]
            status = row["status"]
            count = row["running_count"]
            instances = f" ({count} instances)" if count > 1 else ""
            problem = f" — {_code(row['problem'])}" if row.get("problem") else ""
            source = f" ({row['source']})" if row.get("source") else ""
            lines.append(f"- {_code(name)} — {status}{instances}{source}{problem}")
            lines.extend(f"  - {_code(line)}" for line in context_lines(row))
        chat_view.add_command_output("\n".join(lines))
        return

    if subcommand in ("stop", "cancel", "destroy"):
        target = parts[1].strip() if len(parts) > 1 else ""
        if not target:
            chat_view.add_system_message(f"Usage: /agent {subcommand} <name>")
            return

        async def destroy() -> None:
            result = await registry.destroy(target)
            if isinstance(result, ToolError):
                if not result.startswith("{"):
                    chat_view.add_system_message(str(result))
                    return
                result = json.loads(result)
            dropped = ", ".join(result["dropped"]) or "none"
            detail = result.get("message") or f"Dropped contexts: {dropped}."
            for entry in result.get("shared", []):
                owners = ", ".join(entry["agents"])
                detail += f" Context {entry['id']} remains with {owners}."
            for key, count in result.get("uncommitted", {}).items():
                noun = "file" if count == 1 else "files"
                detail += f" Removed {key} with {count} uncommitted {noun}."
            failures = result.get("failures", {})
            if failures:
                detail += " " + " ".join(failures.values())
                chat_view.add_system_message(f"Could not fully destroy '{target}'. {detail}")
            else:
                chat_view.add_system_message(f"Destroyed '{target}'. {detail}")

        if subcommand == "destroy":
            app.run_worker(destroy(), exclusive=False)
        else:
            reply = registry.stop(target, None)
            if isinstance(reply, ToolError):
                chat_view.add_system_message(str(reply))
            else:
                chat_view.add_system_message(
                    reply.get("message") or
                    f"Cancelled {reply['cancelled']}. Stopping {reply['stopping']}."
                )
        return

    # /agent <name> <task>
    agent_name = subcommand
    task = parts[1] if len(parts) > 1 else ""
    if not task:
        chat_view.add_system_message(f"Usage: /agent {agent_name} <task description>")
        return

    # Create the run (runs on the event loop) and show it in the chat
    result = registry.create_run(agent_name, task)

    if isinstance(result, int):
        # Success — run_id returned
        run_id = result
        try:
            chat_view.agent_event(
                run_id, agent_name, "dispatch", None, registry.run_label(run_id)
            )
        except Exception:  # noqa: BLE001 - agent panel guard: showing the new run is cosmetic and must not kill the app
            # agent_name is validated by the catalog.
            logger.opt(exception=True).debug(
                "Agent panel could not show run {} of agent {}", run_id, agent_name
            )

        chat_view.add_system_message(
            f"Agent '{agent_name}' dispatched as run #{run_id}.\n"
            'Use agent(action="status") / agent(action="read_result") to collect it.'
        )
    elif isinstance(result, str):
        chat_view.add_system_message(result)

    # Update activity bar with agent count and start timer
    try:
        activity = app.query_one("#activity-bar", ActivityBar)
        count = app._agent_registry.active_count if app._agent_registry else 0
        activity.set_agents_running(count)
        app._start_activity_timer()
    except Exception:  # noqa: BLE001 - activity bar guard: the agent count is cosmetic and must not kill the app
        logger.opt(exception=True).debug(
            "Activity bar agent count update failed after /agent dispatch"
        )


# Command dispatch map: command name -> handler function
# All handlers have signature (app, args, chat_view) -> None
def handle_clear(app: AyderApp, args: str, chat_view: ChatView) -> None:
    """Clear the conversation (saved first as latest-context-before-clear)."""
    do_clear(app, chat_view)


COMMAND_MAP: dict[str, Callable] = {
    "/help": handle_help,
    "/clear": handle_clear,
    "/provider": handle_provider,
    "/config": handle_config,
    "/model": handle_model,
    "/effort": handle_effort,
    "/tasks": handle_tasks,
    "/tools": handle_tools,
    "/verbose": handle_verbose,
    "/logging": handle_logging,
    "/compact": handle_compact,
    "/context": handle_context,
    "/quota": handle_quota,
    "/plan": handle_plan,
    "/ask": handle_ask,
    "/implement": handle_implement,
    "/notes": handle_notes,
    "/archive-completed-tasks": handle_archive,
    "/addir": handle_addir,
    "/permission": handle_permission,
    "/skill": handle_skill,
    "/plugin": handle_plugin,
    "/agent": handle_agent,
    "/rename": handle_rename,
}

# What /help shows for each command: (usage, description). Every COMMAND_MAP
# key has an entry; the wording follows the README's command table.
COMMAND_HELP: dict[str, tuple[str, str]] = {
    "/help": ("/help", "List the slash commands"),
    "/clear": ("/clear", "Clear the conversation; it is saved first as the "
               "latest-context-before-clear slot"),
    "/provider": ("/provider [name]", "Switch the LLM provider profile, or pick one"),
    "/config": ("/config", "Config wizard: add, edit or delete provider profiles "
                "and set the default"),
    "/model": ("/model [name]", "Switch the model, or list the available ones"),
    "/effort": ("/effort [level]", "Set the reasoning effort, or pick one"),
    "/tasks": ("/tasks [id]", "Browse tasks in .ayder/tasks/, or open one by ID"),
    "/tools": ("/tools", "List the enabled tools and their descriptions"),
    "/verbose": ("/verbose", "Toggle verbose mode"),
    "/logging": ("/logging [level]", "Set the log level for this session, or pick one"),
    "/compact": ("/compact", "Summarize the conversation, save a context snapshot, "
                 "clear and reload"),
    "/context": ("/context [stats | list | save <name> | load <name>]",
                 "Show context usage, or list, save or load context slots"),
    "/quota": ("/quota", "evren profile: show concurrent requests and the token quota"),
    "/plan": ("/plan <request>", "Analyze a request and create implementation tasks"),
    "/ask": ("/ask <question>", "Ask a general question"),
    "/implement": ("/implement [id]", "Pick a task to implement, or implement one by ID"),
    "/notes": ("/notes [file]", "Browse and edit notes in .ayder/notes/, or open one"),
    "/archive-completed-tasks": ("/archive-completed-tasks", "Move completed tasks "
                                 "to .ayder/task_archive/"),
    "/addir": ("/addir <directory>", "Add a directory or list added directories with /addir"),
    "/permission": ("/permission", "Toggle the permission levels (r/w/x/http)"),
    "/skill": ("/skill <name> [request]", "Load a skill as a user message, "
               "or pick one"),
    "/plugin": ("/plugin [tag]", "Toggle installed plugins by tag (e.g. mcp)"),
    "/agent": ("/agent list | <name> <task> | stop/cancel/destroy <name>",
               "List conversations, dispatch a task, stop runs or release contexts"),
    "/rename": ("/rename <name>", "Rename this session's messaging handle"),
}

# Commands removed in 2.5.13 (user, 2026-12-05) -> the form that replaced them.
REMOVED_COMMANDS: dict[str, str] = {
    "/save-context": "/context save <name>",
    "/load-context": "/context load <name>",
    "/list-contexts": "/context list",
    "/context-stats": "/context stats",
}

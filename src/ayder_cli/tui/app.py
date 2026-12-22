"""
AyderApp — main Textual application for ayder-cli TUI.

Contains init, compose, AppCallbacks, and UI actions.
LLM pipeline and tool execution are delegated to ChatLoop.
Command handlers are in tui.commands.
"""

from textual.app import App, ComposeResult, InvalidThemeError
from textual.binding import Binding
from textual.content import Content
from textual.css.query import NoMatches
from textual.widgets import Static
from textual.timer import Timer
from textual import on
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast
import asyncio
import inspect
import uuid

from ayder_cli.application.execution_policy import ExecutionPolicy, ToolRequest
from ayder_cli.application.runtime_factory import create_runtime, session_prompt
from ayder_cli.core.config import Config, load_config_for_provider
from ayder_cli.core.context import AddedDirectories, PathOutsideSandboxError
from ayder_cli.core.reasoning import get_effort_label
from ayder_cli.prompts import build_environment_prompt
from ayder_cli.diagnostics import install_asyncio_handler
from ayder_cli.log import get_logger
from ayder_cli.logging_config import (
    get_effective_log_level,
    is_logging_configured,
    setup_logging,
)
from ayder_cli.application.validation import ValidationAuthority
from ayder_cli.tools.builtins.filesystem import file_editor
from ayder_cli.tools.normalization import canonicalize_arguments, normalize_arguments
from ayder_cli.tui.helpers import create_tui_banner
from ayder_cli.tui.theme_manager import (
    get_theme_css,
    get_theme_palette,
    get_theme_textual_theme,
)
from ayder_cli.themes.ayder import AYDER_TEXTUAL_THEMES
from ayder_cli.tui.types import ConfirmResult
from ayder_cli.tui.screens import CLIConfirmScreen, CLIHelpScreen
from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.contexts import AgentContext
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.tool import register_agent_tool
from ayder_cli.tui.widgets import (
    ChatView,
    ActivityBar,
    CLIInputBar,
    StatusBar,
    _SubmitTextArea,
)
from ayder_cli.tui.commands import (
    COMMAND_MAP,
    _available_plugin_tags,
    REMOVED_COMMANDS,
    command_offered,
    do_clear,
    open_config_wizard,
)
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig, new_session_id
from ayder_cli.services.messaging_inbox import MessagingInbox
from ayder_cli import __version__ as ayder_version

logger = get_logger("ui")


@dataclass
class TurnRequest:
    """A single queued unit of work for the serial turn consumer.

    ``prepare`` runs while no turn is active (quiescent); if ``run_loop`` is
    True the consumer then starts one ``ChatLoop.run()`` and awaits its full
    teardown before pulling the next request.

    ``prompt`` says that the message ``prepare`` ends the history with is what the
    user asks for in this turn: all of it (True), or the text it ends with. A cancel
    takes that back while it is unsent. Without it the message stays, as a record
    of something that happened. ``undo`` does this for a request whose ``prepare``
    changed more than that.
    """

    prepare: Callable[[], None | Awaitable[None]] | None = None
    run_loop: bool | Callable[[], bool] = True
    no_tools: bool = False
    prompt: bool | str = False
    undo: Callable[[], None] | None = None


class AppCallbacks:
    """Implements TuiCallbacks by dispatching to Textual widgets."""

    def __init__(self, app: "AyderApp") -> None:
        self._app = app
        self._cancel_event: asyncio.Event | None = None

    def on_thinking_start(self) -> None:
        activity = self._app.query_one("#activity-bar", ActivityBar)
        activity.set_thinking(True)
        # A new reasoning phase: its box appears with the first text.
        self._app.query_one("#chat-view", ChatView).start_thinking()
        self._app._start_activity_timer()

    def on_thinking_stop(self) -> None:
        self._app.query_one("#chat-view", ChatView).stop_thinking()
        activity = self._app.query_one("#activity-bar", ActivityBar)
        activity.set_thinking(False)
        # Transition to "Generating" so the user sees activity while content streams
        activity.set_generating(True)

    def on_assistant_content(self, text: str) -> None:
        chat_view = self._app.query_one("#chat-view", ChatView)
        chat_view.add_assistant_message(text)

    def on_thinking_content(self, text: str) -> None:
        # Reasoning streams into its box in the chat (Ctrl+T shows all of it).
        self._app.query_one("#chat-view", ChatView).add_thinking_text(text)

    def on_token_usage(self, total_tokens: int) -> None:
        # The bar shows how full the context is, not the session's total.
        self._app.call_later(self._show_context_usage)

    def _show_context_usage(self) -> None:
        """Paint the last reply's prompt, as the server counted it, over the running manager's
        budget; its estimate where the server gave no count.

        Everything is read here, when the call is delivered: a switch, /clear or a newer reply may
        have come since it was made.
        """
        bar = self._app.query_one("#status-bar", StatusBar)
        reply = self._app.chat_loop.facts.snapshot.reply
        if reply is None:
            bar.reset_context_usage()
            return
        measured = reply.prompt_tokens
        cm = getattr(self._app, "context_manager", None)
        if cm is None or not hasattr(cm, "budget_tokens"):
            return
        try:
            used = int(cm.estimated_prompt_tokens) if measured is None else measured
            total = int(cm.budget_tokens)
        except Exception:  # noqa: BLE001 - status-bar guard: context-manager stats are optional, so any failure skips the update
            logger.opt(exception=True).debug(
                "Context stats unavailable; skipping status-bar usage update"
            )
            return
        bar.update_context_usage(used, total, estimated=measured is None)

    def on_tool_start(self, call_id: str, name: str, arguments: dict) -> None:
        self._app.query_one("#chat-view", ChatView).tool_started(call_id, name, arguments)
        activity = self._app.query_one("#activity-bar", ActivityBar)
        activity.set_generating(False)
        activity.set_tools_working(True)
        self._app._start_activity_timer()

    def on_tool_complete(self, call_id: str, result: str) -> None:
        chat_view = self._app.query_one("#chat-view", ChatView)
        self._app.call_later(
            lambda tid=call_id, res=result: chat_view.tool_completed(tid, res)
        )

    def on_tools_cleanup(self) -> None:
        activity = self._app.query_one("#activity-bar", ActivityBar)
        activity.set_tools_working(False)
        activity.set_generating(False)

    def on_system_message(self, text: str) -> None:
        chat_view = self._app.query_one("#chat-view", ChatView)
        chat_view.add_system_message(text)

    async def request_confirmation(
        self, name: str, arguments: dict
    ) -> ConfirmResult | None:
        return await self._app._request_confirmation(name, arguments)

    def is_cancelled(self) -> bool:
        ev = self._cancel_event
        return ev is not None and ev.is_set()


def _enable_installed_plugin_tags(tool_tags, plugin_defs, status_names) -> frozenset | None:
    """Auto-enable installed plugins' capability tags at startup.

    A plugin the user deliberately installed (e.g. mcp-tool) should work without a
    manual /plugin toggle, so its capability tags are merged into the effective
    ``tool_tags``. Tags come from loaded plugins (``plugin_defs``: global plugin
    tool definitions and recorded project plugins, anything with ``tags``) and
    from any status badge a plugin published (so an installed-but-disconnected
    plugin like mcp-tool is still enabled). Builtin/optional tags stay governed
    by config.

    ``tool_tags`` of ``None`` means "no filter / everything enabled" — left as-is.
    """
    if tool_tags is None:
        return None
    extra = set(_available_plugin_tags(plugin_defs, status_names))
    return frozenset(tool_tags | extra) if extra else tool_tags


# The arguments a call may give file_editor (dispatch refuses any other); the
# preview forces dry_run itself.
_FILE_EDITOR_PARAMETERS = frozenset(inspect.signature(file_editor).parameters) - {"project_ctx"}

class AyderApp(App):
    """
    Main CLI-style application for ayder-cli.

    Layout:
    - Banner at top (compact, not full screen)
    - Main area: Chat view
    - Input bar: CLI prompt style at bottom
    - Status bar: Context info at very bottom
    """

    CSS = get_theme_css()
    # Ctrl+P opens Textual's command palette, whose "Change theme" provider
    # switches App.theme (the palette) live — handy for previewing palettes on
    # the ayder layout before pinning one via [ui] palette.
    ENABLE_COMMAND_PALETTE = True
    ENABLE_MOUSE_SUPPORT = True

    BINDINGS = [
        ("ctrl+q", "quit", "Quit"),
        ("ctrl+x", "cancel", "Cancel"),
        ("ctrl+c", "cancel", "Cancel"),
        Binding("escape", "cancel_wait", "Cancel", show=False, priority=True),
        ("ctrl+l", "clear", "Clear Chat"),
        ("ctrl+o", "toggle_tools", "Expand tool and agent items"),
        ("ctrl+t", "toggle_thinking", "Expand thinking"),
        ("ctrl+g", "toggle_agents", "Expand agent items"),
        ("ctrl+h", "show_help", "Help"),
        ("pageup", "scroll_chat_up", "Scroll Up"),
        ("pagedown", "scroll_chat_down", "Scroll Down"),
    ]

    def __init__(
        self,
        model: str = "default",
        safe_mode: bool = False,
        permissions: set | None = None,
        system_prompt_override: str | None = None,
        provider: str | None = None,
        initial_messages: list[dict] | None = None,
        resume_session_id: str | None = None,
        resume_scratch_dir: str | None = None,
        log_settings=None,
        first_run: bool = False,
        agent_contexts: list[AgentContext] | None = None,
        session_agents: list[AgentDefinition] | None = None,
        resume_added_directories: tuple[Path, ...] | None = None,
        **kwargs,
    ):
        """
        Initialize the TUI app.

        Args:
            model: The LLM model name to use
            safe_mode: Whether to enable safe mode
            permissions: Set of granted permission levels ("r", "w", "x")
            system_prompt_override: When set, use this text as the system-prompt base
                instead of the built-in prompts.py prompt (ayder --system-prompt FILE).
            log_settings: Fully-resolved LoggingSettings from the CLI entry point.
                When None, resolved from config via build_logging_settings (e.g.
                when AyderApp is constructed directly in tests).
            resume_added_directories: Saved paths to recheck for this session.
            first_run: When True (no config.toml existed at startup), open the
                config wizard after mount.
        """
        # Pop before super(): Textual's App.__init__ rejects unknown kwargs.
        session_name = str(kwargs.pop("session_name", "") or "")
        super().__init__(**kwargs)
        # Register our ANSI palettes (ayder-dark / ayder-light) and paint the
        # active layout with the resolved palette ([ui] palette). The default
        # ANSI palettes make every Textual surface the terminal default — the
        # blessed way to honour the user's terminal colours (background, palette,
        # and the TextArea input) on every terminal; an RGB palette (monokai …)
        # overlays a fixed look on the same layout. 'claude' resolves to None and
        # keeps Textual's default RGB theme. Guarded so an unknown palette name
        # (or a Textual build lacking the named theme) falls back to the layout's
        # own default palette, and finally to direct ANSI passthrough, instead of
        # crashing.
        for _ansi_theme in AYDER_TEXTUAL_THEMES:
            self.register_theme(_ansi_theme)
        _palette = get_theme_palette()
        # The palette also colours code blocks, so a silent fallback would look
        # like the setting did nothing; on_mount shows this in the chat.
        self._palette_notice: str | None = None
        if _palette:
            try:
                self.theme = _palette
            except InvalidThemeError:
                _default_palette = get_theme_textual_theme()
                try:
                    if _default_palette and _default_palette != _palette:
                        self.theme = _default_palette
                    else:
                        self.ansi_color = True
                except InvalidThemeError:
                    self.ansi_color = True
                self._palette_notice = (
                    f"Unknown [ui] palette {_palette!r}; using {self.theme!r}."
                    " Ctrl+P > Theme lists the available themes."
                )
        self.safe_mode = safe_mode
        self.permissions = permissions or {"r"}
        self._system_prompt_override = system_prompt_override
        self.resume_session_id = resume_session_id
        # Reserve the transcript id up front so the handle peers address
        # this session by is the same id `ayder --resume` takes. Generated
        # here rather than at save time; an unused reservation writes no
        # file, because an empty conversation is never persisted.
        from ayder_cli.core.session import new_session_id as _new_transcript_id
        self._transcript_id: str = resume_session_id or _new_transcript_id()
        # A resumed session keeps its persisted id so its events stay one
        # thread; a fresh session gets an event-correlation id (C11b).
        self._session_id = resume_session_id or new_session_id()
        self._inbox: MessagingInbox | None = None
        self._session_name: str = session_name
        self._log_settings = log_settings
        self._first_run = first_run
        self._resuming = bool(
            initial_messages and initial_messages[0].get("role") == "system"
        )

        self._requests: asyncio.Queue[TurnRequest] = asyncio.Queue()
        self._run_task: asyncio.Task | None = None
        # The running turn's request and the prompt it added, see _take_back_prompt.
        self._turn_prompt: tuple[TurnRequest, dict] | None = None
        # The prompt a confirmation waits on: its dialog and a resolver that answers the wait with
        # no result. Set only while the wait lasts (R14).
        self._pending_confirmation: tuple[CLIConfirmScreen, Callable[[], None]] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._verbose_mode: bool = False
        self._show_thinking: bool = False

        # Agent progress fires once per streamed chunk. A persistent failure
        # would otherwise write one traceback per chunk, so the first
        # unexpected error records its stack and then switches this purely
        # cosmetic mirroring off for the rest of the session.
        self._agent_registry: AgentRegistry
        self.settled_contexts: list[AgentContext] = []
        self.settled_agents: list[AgentDefinition] = []
        self._agent_ui_sync_off = False

        def _agent_progress(run_id, name, event, data):
            """Forward agent events to the chat items and sync activity bar."""
            if self._agent_ui_sync_off or self._agent_registry.draining:
                return
            epoch = self._agent_registry.clear_epoch
            try:
                chat = self.query_one("#chat-view", ChatView)
                label = self._agent_registry.run_label(run_id) if self._agent_registry else None

                def show_progress():
                    if self._agent_registry.clear_epoch == epoch:
                        chat.agent_event(run_id, name, event, data, label)

                self.call_later(show_progress)
            except NoMatches:
                pass                      # chat not mounted (yet) — nothing to mirror
            except Exception:  # noqa: BLE001 - agent-event guard: residual after NoMatches; a raise in this callback would kill the app
                self._agent_ui_sync_off = True
                logger.opt(exception=True).warning(
                    "Agent panel update failed; agent UI mirroring disabled for this session"
                )
                return
            # Keep activity bar agent count in sync and ensure spinner animates
            try:
                activity = self.query_one("#activity-bar", ActivityBar)
                count = self._agent_registry.active_count if self._agent_registry else 0
                self.call_later(lambda: activity.set_agents_running(count))
                self.call_later(self._start_activity_timer)
            except NoMatches:
                pass                      # activity bar not mounted (yet)
            except Exception:  # noqa: BLE001 - agent-event guard: residual after NoMatches; a raise in this callback would kill the app
                self._agent_ui_sync_off = True
                logger.opt(exception=True).warning(
                    "Activity bar sync failed; agent UI mirroring disabled for this session"
                )

        def _agent_complete(run_id, run):
            """Handle agent completion: update UI and nudge the idle LLM."""
            if self._agent_registry.draining:
                return
            epoch = self._agent_registry.clear_epoch
            try:
                chat = self.query_one("#chat-view", ChatView)

                def show_completion():
                    if self._agent_registry.clear_epoch == epoch:
                        chat.agent_completed(run_id, run.agent_name, run.result, run.status)

                self.call_later(show_completion)
            except Exception:  # noqa: BLE001 - agent-completion guard: panel mirroring is cosmetic and must not kill the app
                logger.opt(exception=True).debug(
                    "Agent panel completion update failed for run {}", run_id
                )
            try:
                activity = self.query_one("#activity-bar", ActivityBar)
                count = self._agent_registry.active_count if self._agent_registry else 0
                self.call_later(lambda: activity.set_agents_running(count))
            except Exception:  # noqa: BLE001 - agent-completion guard: activity-bar mirroring is cosmetic and must not kill the app
                logger.opt(exception=True).debug(
                    "Activity bar agent count update failed after run {}", run_id
                )
            self._maybe_nudge()                 # event-driven nudge (spec §7)

        self.added_directories = AddedDirectories()

        def prepare_session(cfg, project, processes, tools, tags):
            from ayder_cli.tools import plugin_status
            from ayder_cli.tools.definition import _GLOBAL_PLUGIN_DEFS

            tags = _enable_installed_plugin_tags(
                tags, (*_GLOBAL_PLUGIN_DEFS, *tools.project_plugins), plugin_status.get_all()
            )
            self._directory_notices = self._restore_directories(resume_added_directories or ())
            project.added_directories = self.added_directories
            catalog = AgentCatalog(project)
            self._agent_registry = AgentRegistry(
                catalog=catalog,
                parent_config=cfg,
                project_ctx=project,
                process_manager=processes,
                permissions=self.permissions,
                read_config=lambda: self.config,
                read_permissions=lambda: self.chat_loop.config.permissions,
                read_tags=lambda: self.chat_loop.config.tool_tags,
                read_inventory=lambda tags: tools.selected_names(tags),
                agent_timeout=cfg.agent_timeout,
                max_concurrent_agents=cfg.max_concurrent_agents,
                on_progress=_agent_progress,
                on_complete=_agent_complete,
                session_id=self._session_id,
            )
            self._agent_registry.restore_session(agent_contexts or [], session_agents or [])
            register_agent_tool(tools, self._agent_registry)
            return tags

        # Build all shared runtime components via the factory. An explicit
        # model argument is used for resumed sessions so they continue with the
        # model saved in the session file instead of the current config default.
        rt = create_runtime(
            config=load_config_for_provider(provider) if provider else None,
            model_name=None if model == "default" else model,
            system_prompt_override=system_prompt_override,
            resume_scratch_dir=resume_scratch_dir,
            prepare_session=prepare_session,
        )
        self.config = rt.config
        self._environment_prompt = rt.environment_prompt
        self._session_started_at = rt.started_at
        if self._log_settings is None:
            from ayder_cli.cli import build_logging_settings

            class _Defaults:
                logging_level = None
                log_channel = None
                trace = False
                verbose = False

            self._log_settings = build_logging_settings(_Defaults(), self.config)
        if isinstance(self.config, Config) and not is_logging_configured():
            setup_logging(self._log_settings)
        self._logging_level = get_effective_log_level()

        actual_model = self.config.model
        self.model = actual_model if actual_model != "default" else model

        self.llm = rt.llm_provider
        self._process_manager = rt.process_manager
        self.registry = rt.tool_registry
        self.registry.app = self
        self.context_manager = rt.context_manager
        self._pending_compact: dict | None = None

        # Wire up debug logging for verbose mode
        from ayder_cli.tui.adapter import TUIInteractionSink
        
        def on_llm_debug(messages, model, tools, options):
            num_msg = len(messages) if messages else 0
            num_tools = len(tools) if tools else 0
            chat_view = self.query_one("#chat-view", ChatView)
            chat_view.add_system_message(
                f"[DEBUG] LLM Request: {model} | {num_msg} messages | {num_tools} tools"
            )

        if hasattr(self.llm, "interaction_sink"):
            self.llm.interaction_sink = TUIInteractionSink(
                on_llm_request_debug_cb=on_llm_debug
            )

        self._setup_registry_callbacks()
        self._setup_registry_middleware()

        self.messages: list[dict] = list(initial_messages) if initial_messages else []
        # Replace the saved session's stale environment, preserving the conversation.
        system = {"role": "system", "content": rt.system_prompt}
        if self._resuming:
            self.messages[0] = system
        else:
            self.messages.insert(0, system)

        # Initialize command list from tui.commands
        self.commands = sorted(name for name in COMMAND_MAP if command_offered(self, name))
        # Add TUI-only commands to autocomplete
        if "/permission" not in self.commands:
            self.commands.append("/permission")

        self._activity_timer: Timer | None = None

        # Create chat loop
        num_ctx = self.config.num_ctx
        self._callbacks = AppCallbacks(self)
        max_output_tokens = self.config.max_output_tokens
        stop_sequences = list(self.config.stop_sequences)
        self.chat_loop = ChatLoop(
            llm=self.llm,
            registry=self.registry,
            messages=self.messages,
            config=ChatLoopConfig(
                model=self.model,
                provider=self.config.provider,
                num_ctx=num_ctx,
                max_output_tokens=max_output_tokens,
                stop_sequences=stop_sequences,
                permissions=self.permissions,
                tool_tags=rt.tool_tags,
                max_history=self.config.max_history_messages,
                max_iterations=self.config.max_iterations,
                session_id=self._session_id,
            ),
            callbacks=self._callbacks,
            context_manager=self.context_manager,
        )

        existing_hook = self.chat_loop.config.pre_iteration_hook

        async def _composed_pre_iteration(messages):
            await apply_pending_compact(self, messages)

            if existing_hook is not None:
                result = existing_hook(messages)
                if hasattr(result, "__await__"):
                    await result

        self.chat_loop.config.pre_iteration_hook = _composed_pre_iteration

        # /skill <name> completions: every skill the session's scope knows,
        # read once the ChatLoop has bound the scope.
        try:
            for _skill in self.registry.skill_scope.all_skills():
                self.commands.append(f"/skill {_skill.name}")
        except (AttributeError, TypeError):
            pass

    def _replay_history(self, chat_view) -> None:
        """Render restored user/assistant turns into the chat view on resume."""
        from ayder_cli.core.session import messages_to_replay_items

        for role, content in messages_to_replay_items(self.messages):
            if role == "user":
                chat_view.add_user_message(content)
            else:
                chat_view.add_assistant_message(content)

    def _restore_directories(self, saved: tuple[Path, ...]) -> list[str]:
        """Restore canonical directories without following a redirected grant."""
        restored = []
        notices = []
        for path in dict.fromkeys(saved):
            try:
                target = path.resolve()
                if target != path:
                    notices.append(f"Skipped {path} (now resolves to {target}).")
                elif not path.is_dir():
                    notices.append(f"Skipped {path} (missing or no longer a directory).")
                else:
                    restored.append(path)
                    notices.append(f"Restored directory: {path}")
            except (OSError, RuntimeError, ValueError) as exc:
                notices.append(f"Skipped {path} ({exc}).")
        self.added_directories.paths = tuple(restored)
        return notices

    def refresh_workspace(self) -> None:
        """Apply a new grant to the main model's next request."""
        project = self.registry.project_ctx
        self._environment_prompt = build_environment_prompt(
            project.root, self._session_started_at, project.scratch_dir,
            added_directories=self.added_directories.paths,
        )
        self.update_system_prompt_model()

    def update_system_prompt_model(self) -> None:
        """Rebuild the system prompt (after /model, /provider, /plugin, and on resume).

        The context manager's frozen copy is replaced too, so a manager that
        sends its frozen prompt (Ollama) sends the new one.
        """
        if self.messages and self.messages[0].get("role") == "system":
            tags = self.chat_loop.config.tool_tags
            prompt = session_prompt(
                self.config, self._system_prompt_override, self._environment_prompt,
                self.registry, tags,
            )
            self.messages[0]["content"] = prompt
            self.context_manager.freeze_system_prompt(prompt, self.registry.get_schemas(tags=tags))

    def _animate_activity(self) -> None:
        """Animate spinners in the activity bar and refresh the running chat items.

        Both updates are wrapped in a single ``batch_update`` so the 10fps tick
        produces one repaint instead of two — under load (streaming + tools +
        agents) this keeps the per-tick redraw cost (and the flicker that comes
        with it) down.

        A tick that lands once the app is shutting down (torn down without
        ``exit()``, as a headless run is) does nothing: the widgets may be gone.
        ``is_running`` turns false before they are removed, and the id lookups
        below keep Textual's cached fast path (a ``query()`` walks the DOM).
        """
        if not self.is_running:
            return
        activity = self.query_one("#activity-bar", ActivityBar)
        chat_view = self.query_one("#chat-view", ChatView)
        with self.batch_update():
            activity.update_spinners()
            chat_view.tick_live_items()

    def _start_activity_timer(self) -> None:
        """Start the shared activity animation timer if not running."""
        if not self._activity_timer:
            self._activity_timer = self.set_interval(0.1, self._animate_activity)

    def _maybe_stop_activity_timer(self) -> None:
        """Stop the activity timer if nothing is active."""
        activity = self.query_one("#activity-bar", ActivityBar)
        if (not activity._thinking and not activity._generating
                and not activity._tools_working and activity._agents_running == 0):
            if self._activity_timer:
                self._activity_timer.stop()
                self._activity_timer = None

    def _setup_registry_callbacks(self) -> None:
        """Setup callbacks for tool registry.

        Note: Registry callbacks run inside asyncio.to_thread() (background thread),
        so they MUST NOT mount widgets on the ChatView (not thread-safe in Textual).
        Tool call/result display is handled by the ChatView items and by TuiChatLoop
        which runs on the main event loop.
        """
        pass

    def _setup_registry_middleware(self) -> None:
        """Setup middleware for safe mode."""

        def safe_mode_check(tool_name: str, arguments: dict):
            if self._is_tool_blocked_in_safe_mode(tool_name):
                raise PermissionError(f"Tool '{tool_name}' blocked in safe mode")

        if self.safe_mode:
            self.registry.add_middleware(safe_mode_check)

    def _is_tool_blocked_in_safe_mode(self, tool_name: str) -> bool:
        from ayder_cli.tui.helpers import is_tool_blocked_in_safe_mode
        return is_tool_blocked_in_safe_mode(tool_name, self.safe_mode)

    def _generate_diff(self, tool_name: str, arguments: dict) -> str | None:
        """The diff file_editor itself would make: its own dry run, so the preview
        can never disagree with the edit (None when the tool would refuse or change
        nothing)."""
        if tool_name != "file_editor":
            return None

        try:
            # The executor's own normalisation (tools/execution.py): aliases, coercion, and
            # the path resolved against the project root, inside the sandbox.
            # dispatch's own argument checks, in its order (execution_policy.py): a call
            # it refuses has nothing to preview
            canonical = canonicalize_arguments(tool_name, arguments)
            if set(canonical) - _FILE_EDITOR_PARAMETERS:
                return None
            valid, _ = ValidationAuthority().validate(ToolRequest(name=tool_name, arguments=canonical))
            if not valid:
                return None
            ctx = self.registry.project_ctx
            arguments = normalize_arguments(tool_name, canonical, ctx)
            if not arguments.get("file_path") or not arguments.get("operation"):
                return None
            text = str(file_editor(ctx, **{**arguments, "dry_run": True}))
            shown = ctx.to_relative(ctx.validate_path(arguments["file_path"]))
            target = shown if Path(shown).is_absolute() else f"b/{shown}"
            if text.startswith("[DRY RUN] Would create"):
                # the tool creates an empty file: say so, without inventing a diff row
                return f"--- /dev/null\n+++ {target}\n(new empty file)"
            if text.startswith("[DRY RUN] Would rewrite the line endings"):
                source = shown if Path(shown).is_absolute() else f"a/{shown}"
                return f"--- {source}\n+++ {target}\n(line endings change; the text is unchanged)"
            written = f"[DRY RUN] No changes written to {shown}."
            if not text.startswith(written):
                return None  # a refusal, a no-op, or nothing to show
            # the known prefix first: a file name may itself hold a newline
            note, _, diff = text[len(written):].partition("\n")
            note = note.strip()  # what the tool adds about line endings
            diff = diff.rstrip("\n")
            return (f"{diff}\n{note}" if note else diff) or None

        except PathOutsideSandboxError:
            return None  # the tool refuses this path: nothing is read, nothing is shown
        except Exception:  # noqa: BLE001 - diff preview guard: preview rendering is cosmetic and must never block a confirmation
            logger.opt(exception=True).debug(
                "Diff preview generation failed for tool {}", tool_name
            )
            return None

    async def _request_confirmation(
        self, tool_name: str, arguments: dict
    ) -> ConfirmResult | None:
        """Push CLIConfirmScreen and await the user's response.

        Since async workers run in the app's event loop (same thread),
        we use asyncio.Event + push_screen callback instead of call_from_thread.
        """
        from ayder_cli.ui import describe_tool_action

        event = asyncio.Event()
        result_holder: list[ConfirmResult | None] = [None]

        description = describe_tool_action(tool_name, arguments)
        # The dry run waits on the editor's path lock and reads the file: off the
        # event loop, so the TUI keeps running while another edit holds the lock.
        diff_content = (
            await asyncio.to_thread(self._generate_diff, tool_name, arguments)
            if tool_name == "file_editor"
            else None  # no preview: never wait on a worker thread
        )

        def on_result(result):
            if event.is_set():
                return  # the first answer wins
            result_holder[0] = result
            event.set()

        dialog = CLIConfirmScreen(
            title=tool_name,
            description=description,
            diff_content=diff_content,
            action_name=description,
        )
        self.push_screen(dialog, on_result)
        pending = (dialog, lambda: on_result(None))
        self._pending_confirmation = pending
        try:
            await event.wait()
        finally:
            if self._pending_confirmation is pending:
                self._pending_confirmation = None
            if not event.is_set():
                # The waiter ended without an answer (its turn was cancelled): retire this
                # dialog, and no other screen.
                dialog.retire()
        return result_holder[0]

    def compose(self) -> ComposeResult:
        """Compose the UI layout - terminal style with scrolling content."""
        yield ChatView(id="chat-view")
        yield ActivityBar(id="activity-bar")
        yield CLIInputBar(commands=self.commands, id="input-bar")
        yield StatusBar(
            model=self.model,
            permissions=self.permissions,
            effort=get_effort_label(self.config),
            id="status-bar",
        )

    def on_mount(self) -> None:
        """Called when app is mounted."""
        install_asyncio_handler(asyncio.get_running_loop())
        self.title = f"ayder - {self.model}"
        self._show_session_name()

        # Before the consumer takes work: a turn's request may wait for this lookup.
        self.chat_loop.start_facts(self.config)

        # Start the single serial turn consumer (owns the turn lifecycle)
        self._engine_task = asyncio.create_task(self._turn_consumer())

        # Publish the peer inbox so other processes can send this session work.
        if self._messaging_enabled():
            asyncio.create_task(self._start_inbox())

        # Set the event loop on the agent registry now that it's running (Part 3)
        self._agent_registry.set_loop(asyncio.get_running_loop())
        self.set_interval(1.0, self._maybe_nudge)   # recovery fallback (spec §7)

        # Show the banner as scrollable content in the chat view
        chat_view = self.query_one("#chat-view", ChatView)
        banner = create_tui_banner(self.model)
        self._banner_spacer = Static("", id="banner-spacer")
        chat_view.mount(self._banner_spacer)
        chat_view.mount(Static(banner, classes="banner-content"))

        if self._palette_notice:
            chat_view.add_system_message(self._palette_notice)

        if self._resuming:
            chat_view.add_system_message(f"↻ Resumed session {self.resume_session_id}")
            self._replay_history(chat_view)

        if self._directory_notices:
            chat_view.add_system_message("\n".join(self._directory_notices))

        # After layout is computed, size the spacer to push the banner near the input
        self.call_after_refresh(self._position_banner)

        if self._first_run:
            open_config_wizard(self, chat_view, first_run=True)

        # Installed plugins with a newer version at their source: checked in a
        # thread, so startup never waits; the message follows when it is done.
        self._plugin_update_task = asyncio.create_task(self._announce_plugin_updates())
        # Loaded plugins whose declared dependencies are missing (a reinstall of
        # ayder drops them); a warning only, nothing is installed.
        self._plugin_deps_task = asyncio.create_task(self._announce_missing_plugin_dependencies())

    async def _announce_plugin_updates(self) -> None:
        """Show one chat message naming installed plugins that can be updated."""
        from datetime import datetime, timezone

        from ayder_cli.tools import plugin_updates

        updates = await asyncio.to_thread(
            plugin_updates.check_plugin_updates,
            Path(self.registry.project_ctx.root),
            datetime.now(timezone.utc),
        )
        if not updates:
            return
        try:
            chat_view = self.query_one("#chat-view", ChatView)
        except NoMatches:
            return  # the app closed while the check ran
        chat_view.add_system_message(plugin_updates.update_message(updates))

    async def _announce_missing_plugin_dependencies(self) -> None:
        """Show one chat message naming loaded plugins' missing dependencies."""
        from ayder_cli.tools import plugin_manager

        plugins = plugin_manager.global_plugins() + self.registry.project_plugins
        problems = await asyncio.to_thread(plugin_manager.missing_dependencies, plugins)
        if not problems:
            return
        try:
            chat_view = self.query_one("#chat-view", ChatView)
        except NoMatches:
            return  # the app closed while the check ran
        chat_view.add_system_message(plugin_manager.dependency_message(problems))

    def _position_banner(self) -> None:
        """Size the top spacer so the banner sits just above the input bar."""
        chat_view = self.query_one("#chat-view", ChatView)
        viewport_h = chat_view.size.height
        content_h = sum(
            child.size.height
            for child in chat_view.children
            if child.id != "banner-spacer"
        )
        spacer_h = max(0, viewport_h - content_h)
        self._banner_spacer.styles.height = spacer_h

    @property
    def _is_processing(self) -> bool:
        """Back-compat read of "a turn is running" (was an eager flag)."""
        return self._run_task is not None

    @property
    def is_turn_running(self) -> bool:
        """True while the active turn's ChatLoop.run() coroutine is in flight."""
        return self._run_task is not None

    async def _turn_consumer(self) -> None:
        """Serial owner of the turn lifecycle.

        Pulls one TurnRequest at a time. Runs ``prepare`` while quiescent (no
        turn active), then optionally starts a single ``ChatLoop.run()`` and
        awaits its full teardown (including cancellation) before pulling the
        next request. This is the single point of serialization that replaces
        Textual's non-awaiting ``exclusive=True`` worker.
        """
        req: TurnRequest | None
        while True:
            req = None  # it may hold a whole conversation, and the next one may be long in coming
            req = await self._requests.get()
            try:
                if req.prepare is not None:
                    maybe_awaitable = req.prepare()    # quiescent: no turn running here
                    if hasattr(maybe_awaitable, "__await__"):
                        await cast(Awaitable[None], maybe_awaitable)
            except Exception as e:  # noqa: BLE001 - turn-preparation boundary: a failed prepare is reported and the consumer takes the next request
                logger.opt(exception=True).error("Turn preparation failed")
                self._report_turn_error(e)
                continue
            should_run = req.run_loop() if callable(req.run_loop) else req.run_loop
            if not should_run:
                continue
            self._cancel_event = asyncio.Event()
            callbacks = getattr(self, "_callbacks", None)
            if callbacks is not None:
                callbacks._cancel_event = self._cancel_event
            self._set_inbox_status("busy")
            self._turn_prompt = (req, self.messages[-1]) if req.prompt else None
            self._run_task = asyncio.create_task(self.chat_loop.run(no_tools=req.no_tools))
            try:
                await self._run_task
            except asyncio.CancelledError:
                # A cancel targeting the consumer itself (e.g. app shutdown) must
                # terminate the loop; a cancel that only targeted the active turn
                # (Ctrl+C / interrupt) is swallowed so queued requests still run.
                consumer_task = asyncio.current_task()
                if consumer_task is not None and consumer_task.cancelling():
                    raise
            except Exception as e:  # noqa: BLE001 - turn-execution boundary: a failed turn is reported and the consumer stays alive for the next one
                logger.opt(exception=True).error("Turn execution failed")
                self._report_turn_error(e)
            else:
                # The task returned normally, so run() reset and published this
                # turn's outcome. After a cancellation the loop may still hold the
                # previous turn's (R1), so it is not read there.
                outcome = getattr(self.chat_loop, "outcome", None)
                if (
                    outcome is not None
                    and outcome.status == "failed"
                    and not outcome.reported
                    and outcome.message
                ):
                    # The callbacks could not show the failure: show it once.
                    self._report_turn_message(outcome.message)
            finally:
                self._run_task = self._turn_prompt = None
                self._after_turn_finished()

    def request_turn(
        self,
        prepare: Callable[[], None | Awaitable[None]] | None = None,
        *,
                     run_loop: bool | Callable[[], bool] = True,
                     no_tools: bool = False,
                     interrupt: bool = False,
                     prompt: bool | str = False,
                     undo: Callable[[], None] | None = None) -> None:
        """Enqueue a unit of work for the serial turn consumer.

        ``prepare`` runs when quiescent (no turn active). With ``interrupt`` the
        active turn is cancelled so this request runs sooner; queued requests
        are never discarded. For ``prompt`` and ``undo`` see ``TurnRequest``.
        """
        self._requests.put_nowait(TurnRequest(prepare, run_loop, no_tools, prompt, undo))
        if interrupt and self._run_task is not None:
            cancel_event = getattr(self, "_cancel_event", None)
            if cancel_event is not None:
                cancel_event.set()
            self._run_task.cancel()

    def _report_turn_error(self, exc: Exception) -> None:
        """Surface a turn/prepare error in the chat view (best effort)."""
        self._report_turn_message(f"Error: {exc}")

    def _report_turn_message(self, text: str) -> None:
        """Show ``text`` as a system message in the chat view (best effort)."""
        try:
            self.query_one("#chat-view", ChatView).add_system_message(text)
        except Exception:  # noqa: BLE001 - error-reporting guard: failing to surface an error must not raise a second one
            # The turn error itself is already logged with its stack by the
            # consumer; this only records that it could not be surfaced.
            logger.opt(exception=True).debug(
                "Could not surface the turn error in the chat view"
            )

    def refresh_commands(self) -> None:
        """Bring Tab completion in line with the active profile after a switch.

        The input bar holds this same list, so it is changed in place.
        """
        for name in COMMAND_MAP:
            offered = command_offered(self, name)
            if offered and name not in self.commands:
                self.commands.append(name)
            elif not offered and name in self.commands:
                self.commands.remove(name)
        self.commands.sort()

    def _handle_command(self, cmd: str) -> None:
        """Handle slash commands - dispatch to tui.commands handlers."""
        chat_view = self.query_one("#chat-view", ChatView)
        chat_view.add_user_message(cmd)

        parts = cmd.split(None, 1)
        cmd_name = parts[0].lower()
        cmd_args = parts[1] if len(parts) > 1 else ""

        try:
            handler = COMMAND_MAP.get(cmd_name)
            if handler:
                handler(self, cmd_args, chat_view)
            elif cmd_name in REMOVED_COMMANDS:
                chat_view.add_system_message(
                    f"Unknown command: {cmd_name}. Use {REMOVED_COMMANDS[cmd_name]}."
                )
            else:
                chat_view.add_system_message(
                    f"Unknown command: {cmd_name}. Type /help for available commands."
                )
        except Exception as e:  # noqa: BLE001 - slash-command guard: COMMAND_MAP handlers are arbitrary code and a raise would kill the app
            # Only an allowlisted COMMAND_MAP key is logged — never raw input.
            logger.opt(exception=True).error(
                "Slash command handler failed for {}",
                cmd_name if cmd_name in COMMAND_MAP else "<unknown command>",
            )
            chat_view.add_system_message(f"Command error: {type(e).__name__}: {e}")

    def _format_shell_context_message(self, command: str, result: str) -> str:
        """Return the user message appended after a shell shortcut."""
        return f"Shell command executed:\n$ {command}\n\nResult:\n{result}"

    def _format_shell_display_message(self, command: str, result: str) -> str:
        """Return the visible TUI message for a shell shortcut."""
        return f"Shell command output:\n$ {command}\n\n{result}"

    async def _prepare_shell_shortcut(self, command: str) -> bool:
        """Execute a leading-! shell command before the LLM turn.

        Returns True when a command result was appended and the LLM should run.
        """
        chat_view = self.query_one("#chat-view", ChatView)
        arguments = {"command": command, "shell": "bash"}
        call_id = f"shell-shortcut-{uuid.uuid4().hex}"
        policy = ExecutionPolicy(self.chat_loop.config.permissions)

        if policy.get_confirmation_requirement("bash").requires_confirmation:
            confirm = await self._request_confirmation("bash", arguments)
            if confirm is None or getattr(confirm, "action", None) != "approve":
                chat_view.add_system_message("Shell command skipped.")
                return False
            pre_approved = True
        else:
            pre_approved = False

        self._callbacks.on_tool_start(call_id, "bash", arguments)
        try:
            exec_result = await asyncio.to_thread(
                policy.execute_with_registry,
                ToolRequest("bash", arguments),
                self.registry,
                pre_approved=pre_approved,
            )
        except Exception as exc:  # noqa: BLE001 - shell shortcut boundary: a raising tool dispatch becomes a chat message, not an app crash
            logger.opt(exception=True).error("Shell shortcut execution raised")
            result = f"Error executing shell command: {exc}"
            chat_view.add_system_message(result)
            self._callbacks.on_tool_complete(call_id, result)
            self._callbacks.on_tools_cleanup()
            return False

        if not exec_result.success:
            error = str(exec_result.error)
            chat_view.add_system_message(error)
            self._callbacks.on_tool_complete(call_id, error)
            self._callbacks.on_tools_cleanup()
            self.messages.append(
                {
                    "role": "user",
                    "content": self._format_shell_context_message(command, error),
                }
            )
            return False

        result = str(exec_result.result or "")
        self._callbacks.on_tool_complete(call_id, result)
        self._callbacks.on_tools_cleanup()
        chat_view.add_system_message(self._format_shell_display_message(command, result))

        if self._agent_registry:
            self._agent_registry.reset_settled()
        self.messages.append(
            {
                "role": "user",
                "content": self._format_shell_context_message(command, result),
            }
        )
        return True

    def _handle_shell_shortcut(self, text: str) -> None:
        """Handle leading ! shell shortcuts."""
        command = text[1:].strip()
        chat_view = self.query_one("#chat-view", ChatView)
        if not command:
            chat_view.add_system_message("Shell command is empty.")
            return

        chat_view.add_user_message(text)

        should_run = False

        async def _prepare() -> None:
            nonlocal should_run
            should_run = await self._prepare_shell_shortcut(command)

        def _run_loop() -> bool:
            return should_run

        self._requests.put_nowait(TurnRequest(_prepare, run_loop=_run_loop))

    @on(CLIInputBar.Submitted)
    def handle_input_submitted(self, event: CLIInputBar.Submitted) -> None:
        """Handle user input submission.

        Plain messages are echoed immediately but only appended to
        ``self.messages`` inside ``prepare`` (when the consumer is quiescent),
        so message order across messages and commands is unambiguous.
        """
        user_input = event.value
        if user_input.startswith(("/", "!")) and self._agent_registry:
            self._agent_registry.clear_provider_blocks()
        if user_input.startswith("/"):
            self._handle_command(user_input)
            return
        if user_input.startswith("!"):
            self._handle_shell_shortcut(user_input)
            return
        try:
            self.query_one("#chat-view", ChatView).add_user_message(user_input)  # echo now
        except Exception:  # noqa: BLE001 - echo guard: failing to echo the submission must not stop the turn from running
            logger.opt(exception=True).debug(
                "Could not echo the submitted message into the chat view"
            )

        def _prepare(text=user_input):
            if self._agent_registry:
                self._agent_registry.clear_provider_blocks()
                self._agent_registry.reset_settled()   # finding 5: at turn-prep, not submit
            self.messages.append({"role": "user", "content": text})

        self.request_turn(prepare=_prepare, prompt=True)

    def _messaging_enabled(self) -> bool:
        """Whether the peer inbox should be published for this session."""
        return self.config.messaging_enabled

    async def _start_inbox(self) -> None:
        """Bind the peer inbox; a failure leaves the session running without one."""
        inbox = MessagingInbox(
            self._on_peer_message,
            session_id=self._session_id,
            name=self._session_name or f"ayder-{self._transcript_id}",
            name_source="user" if self._session_name else "auto",
            cwd=Path.cwd(),
            version=ayder_version,
        )
        if await inbox.start():
            self._inbox = inbox
        self._show_session_name()

    def finish_agent_worktrees(self) -> list[str]:
        """Called by run_tui after the app and its tool executor have stopped."""
        return self._agent_registry.cleanup_after_loop()

    async def on_unmount(self) -> None:
        """Snapshot settled agents before the loop closes, remove the inbox, end the lookups."""
        try:
            self.settled_contexts, self.settled_agents = await self._agent_registry.finish_session()
        finally:
            try:
                if self._inbox is not None:
                    await self._inbox.stop()
                    self._inbox = None
            finally:
                await self.chat_loop.facts.aclose()

    def _on_peer_message(self, text: str) -> None:
        """Run a prompt received from a peer as an ordinary user turn.

        Enqueued exactly like a typed message, so it never interrupts an
        in-flight turn — it runs when the consumer is next quiescent.
        """
        try:
            self.query_one("#chat-view", ChatView).add_user_message(text)
        except Exception:  # noqa: BLE001 - echo guard: a failed echo must not drop the turn
            logger.opt(exception=True).debug("Could not echo a peer message")

        def _prepare(msg=text):
            self.messages.append({"role": "user", "content": msg})

        logger.info("Peer message accepted; enqueued as a user turn")
        self.request_turn(prepare=_prepare, prompt=True)

    def rename_session(self, name: str) -> str:
        """Set the handle peers address this session by.

        Returns the name actually in effect, so a caller can report it even
        when no inbox is published.
        """
        self._session_name = name
        inbox = getattr(self, "_inbox", None)
        if inbox is not None:
            inbox.set_name(name)
        self._show_session_name()
        return inbox.name if inbox is not None else name

    def _show_session_name(self) -> None:
        """The session name, as typed, right-aligned in the input separator."""
        try:
            bar = self.query_one(CLIInputBar)
        except NoMatches:
            return  # not mounted (tests that build the app without running it)
        bar.border_title = Content(f" {self.session_name()} ")

    def session_name(self) -> str:
        """The handle currently published, falling back to the cwd default."""
        inbox = getattr(self, "_inbox", None)
        if inbox is not None and inbox.name:
            return inbox.name
        return getattr(self, "_session_name", "") or f"ayder-{self._transcript_id}"

    def _set_inbox_status(self, status: str) -> None:
        """Publish busy/idle so peers can see whether this session is working.

        Tolerates a partially constructed app: the turn consumer runs in tests
        against instances built with ``__new__``.
        """
        inbox = getattr(self, "_inbox", None)
        if inbox is not None:
            inbox.set_status(status)

    def _after_turn_finished(self) -> None:
        """UI teardown after a turn fully exits; the consumer pulls the next one."""
        self._set_inbox_status("idle")
        try:
            # Clear first: a text-only turn ends with the bar still "generating",
            # which keeps the stop check below from ever seeing an idle bar.
            self.query_one("#activity-bar", ActivityBar).clear()
            self._maybe_stop_activity_timer()
            self.query_one("#input-bar", CLIInputBar).focus_input()
        except Exception:  # noqa: BLE001 - teardown guard: post-turn UI cleanup is cosmetic and must not kill the app
            logger.opt(exception=True).debug("Post-turn UI teardown failed")
        if self._agent_registry:
            self._maybe_nudge()

    def _maybe_nudge(self) -> None:
        """Wake the LLM once when it left a finished agent result unread while idle."""
        if self._is_processing or not self._agent_registry:
            return
        if self._agent_registry.draining:
            return
        pending = self._agent_registry.pending_nudge()
        if not pending:
            return
        n = len(pending)
        text = (
            f"[system] {n} agent result(s) are ready and unread. "
            'Call agent(action="status") then agent(action="read_result", run_id=...) to collect.'
        )

        # Defer the append into the request's prepare so ALL self.messages writes
        # are uniformly deferred — a user message submitted just before this nudge
        # (whose append is also deferred) keeps its submission order.
        epoch = self._agent_registry.clear_epoch

        def current() -> bool:
            reg = self._agent_registry
            return reg.clear_epoch == epoch and not reg.draining

        def _prepare(msg=text):
            if current():
                self.messages.append({"role": "user", "content": msg})

        logger.debug("agent nudge: {} unread result(s) -> waking LLM", n)
        self.request_turn(prepare=_prepare, run_loop=current)
        self._agent_registry.mark_nudged(pending)   # finding A: AFTER enqueue

    def action_cancel(self) -> None:
        """Cancel the active turn only; queued requests survive and proceed.

        With no turn task, a prompt that is still open belongs to the request being prepared (a
        leading-``!`` command): Ctrl+C rejects it, and nothing else happens (R14). A dialog that was
        answered is already off the screen stack while its answer waits for delivery, so its answer
        stands.

        A turn that still waits for the model's limits has sent nothing: its prompt leaves the
        history with it.
        """
        pending = getattr(self, "_pending_confirmation", None)
        if self._run_task is None and pending is not None:
            dialog, resolve = pending
            if dialog in self.screen_stack:
                resolve()  # the preparation's wait ends now, with no answer
                dialog.retire()
                return
        if self._activity_timer:
            self._activity_timer.stop()
            self._activity_timer = None

        cancel_event = getattr(self, "_cancel_event", None)
        if cancel_event is not None:
            cancel_event.set()
        if self._run_task is not None:
            self._take_back_prompt()
            self._run_task.cancel()          # active turn only — do NOT drain self._requests

        activity = self.query_one("#activity-bar", ActivityBar)
        activity.clear()

        input_bar = self.query_one("#input-bar", CLIInputBar)
        input_bar.focus_input()
        chat_view = self.query_one("#chat-view", ChatView)
        chat_view.add_system_message("Turn cancelled.")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Esc cancels a turn only while it waits for the model's limits and nothing else on the
        screen has a use for the key; otherwise the key goes on as if it were not bound."""
        if action == "cancel_wait":
            return self._esc_cancels_the_wait()
        return super().check_action(action, parameters)

    def _waits_for_limits(self) -> bool:
        return self._run_task is not None and self.chat_loop.facts.is_waiting(self._run_task)

    def _esc_cancels_the_wait(self) -> bool:
        if not self._waits_for_limits():
            return False
        if len(self.screen_stack) > 1 or self.screen.selections:
            return False
        return not (isinstance(self.focused, _SubmitTextArea) and self.focused.takes_escape)

    def action_cancel_wait(self) -> None:
        """Esc: the turn ends as with Ctrl+C. The lookup goes on, for the next request."""
        self.action_cancel()

    def _take_back_prompt(self) -> None:
        """Take the prompt of a turn that waits for the model's limits out of the history, or the
        next request sends it. The chat still shows it. A prompt that the model has replied to in
        this turn stays."""
        if self._turn_prompt is None or not self._waits_for_limits():
            return
        request, message = self._turn_prompt
        at = next((i for i, m in enumerate(self.messages) if m is message), None)
        if at is None or any(m.get("role") == "assistant" for m in self.messages[at:]):
            return
        if request.undo is not None:
            request.undo()
            return
        rest = ""
        if isinstance(request.prompt, str):
            rest = message["content"].removesuffix(request.prompt).rstrip()
        self.messages[at:at + 1] = [{**message, "content": rest}] if rest else []

    def action_toggle_tools(self) -> None:
        """Ctrl+O: expand (or collapse) every tool and agent item in the chat."""
        self.query_one("#chat-view", ChatView).toggle_tools_expanded()

    def action_toggle_thinking(self) -> None:
        """Ctrl+T: show the full reasoning in every thinking box, or the tail."""
        self._show_thinking = self.query_one("#chat-view", ChatView).toggle_thinking_expanded()

    def action_toggle_agents(self) -> None:
        """Ctrl+G: expand (or collapse) every agent item in the chat."""
        self.query_one("#chat-view", ChatView).toggle_agents_expanded()

    def action_show_help(self) -> None:
        """Show help modal with keybindings."""
        self.push_screen(CLIHelpScreen())

    def action_scroll_chat_up(self) -> None:
        """PageUp: scroll the chat view."""
        chat_view = self.query_one("#chat-view", ChatView)
        chat_view.disable_follow_mode()
        chat_view.scroll_page_up(animate=False)

    def action_scroll_chat_down(self) -> None:
        """PageDown: scroll the chat view."""
        chat_view = self.query_one("#chat-view", ChatView)
        chat_view.page_down()

    def action_clear(self) -> None:
        """Clear chat history."""
        chat_view = self.query_one("#chat-view", ChatView)
        do_clear(self, chat_view)

    def on_app_focus(self) -> None:
        """Restore input focus when terminal window regains focus."""
        try:
            input_bar = self.query_one("#input-bar", CLIInputBar)
            input_bar.focus_input()
        except Exception:  # noqa: BLE001 - focus guard: a raise in this Textual event handler would kill the app
            logger.opt(exception=True).debug(
                "Could not restore input focus on app focus"
            )


def _split_into_exchanges(messages: list[dict]) -> list[list[dict]]:
    """Group messages into user-led exchanges."""
    exchanges: list[list[dict]] = []
    current: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "user":
            if current:
                exchanges.append(current)
            current = [message]
        elif current:
            current.append(message)
    if current:
        exchanges.append(current)
    return exchanges


async def apply_pending_compact(app, messages: list[dict]) -> None:
    """Consume pending context compaction at the chat-loop boundary."""
    pending = getattr(app, "_pending_compact", None)
    if not pending:
        return

    registry = getattr(app, "_agent_registry", None)
    if registry is not None:
        _, names = registry.compaction_check(pending.get("dispatch_checkpoint"))
        if names:
            app._pending_compact = None
            notice = (
                "Summary saved, but compaction cancelled due to activity by "
                f"agents: {', '.join(names)}. Conversation retained."
            )
            app._report_turn_message(notice)
            messages.append({"role": "user", "content": f"[system] {notice}"})
            return

    summary_content = pending.get("summary_content", "")
    keep_last_n = max(0, int(pending.get("keep_last_n", 0)))

    system_msg = None
    if messages and messages[0].get("role") == "system":
        system_msg = messages[0]

    tail_messages: list[dict] = []
    if keep_last_n > 0:
        exchanges = _split_into_exchanges(messages)
        for exchange in exchanges[-keep_last_n:]:
            tail_messages.extend(exchange)

    messages.clear()
    if system_msg is not None:
        messages.append(system_msg)
    messages.append(
        {
            "role": "user",
            "content": f"[Previous session summary]\n\n{summary_content}",
        }
    )
    messages.extend(tail_messages)

    context_manager = getattr(app, "context_manager", None)
    if context_manager is not None and hasattr(context_manager, "clear"):
        context_manager.clear()

    if registry is not None:
        registry.new_generation()

    app._pending_compact = None

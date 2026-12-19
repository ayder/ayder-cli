"""CLI entry point for ayder.

This module handles argument parsing and delegates to cli_runner.py for execution.
"""

import argparse
import sys
from pathlib import Path
from ayder_cli.version import get_app_version
from ayder_cli.diagnostics import install_exception_hooks
from ayder_cli.log import LOG_LEVELS, get_logger
from ayder_cli.logging_config import LoggingSettings, set_log_dir, setup_logging

logger = get_logger("core")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    """Add all shared arguments to *parser* (used by both create_parser and _create_base_parser)."""
    # Task-related CLI options
    parser.add_argument(
        "--tasks", action="store_true", help="List all saved tasks and exit"
    )
    parser.add_argument(
        "--implement",
        type=str,
        metavar="TASK",
        default=None,
        help="Implement a task by ID or name and exit (e.g., --implement 1 or --implement auth)",
    )
    parser.add_argument(
        "--implement-all",
        action="store_true",
        help="Implement all pending tasks sequentially and exit",
    )

    # Mutually exclusive group for file and stdin
    input_group = parser.add_mutually_exclusive_group()
    input_group.add_argument(
        "--file",
        "-f",
        type=str,
        default=None,
        metavar="FILE",
        help="Read prompt from file",
    )
    input_group.add_argument(
        "--stdin", action="store_true", help="Read prompt from stdin"
    )
    parser.add_argument(
        "--system-prompt",
        type=str,
        default=None,
        metavar="FILE",
        help="Use FILE's contents as the main LLM system prompt, overriding the "
        "built-in prompt from prompts.py (tool instructions and project structure "
        "are still appended)",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=str,
        default=None,
        metavar="FILE",
        help="Path to a config.toml to use instead of ~/.ayder/config.toml",
    )

    # Permission flags: r=read, w=write, x=execute, http=web/network
    parser.add_argument(
        "-r",
        action="store_true",
        default=True,
        help="Auto-approve read tools (default: enabled)",
    )
    parser.add_argument(
        "-w",
        action="store_true",
        help="Auto-approve write tools (file_editor, note, task, etc.)",
    )
    parser.add_argument(
        "-x", action="store_true", help="Auto-approve execute tools (bash)"
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Auto-approve web/network tools (fetch_web)",
    )
    parser.add_argument(
        "--name",
        metavar="NAME",
        help="Handle other processes address this session by on the messaging "
        "inbox (default: the working directory's name). Change it later with "
        "/rename",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help="Agent harness mode: inject the AGENTIC orchestrator system prompt so the "
        "main LLM drives the configured agents (spec -> plan -> build -> QA -> review -> gate). "
        "Implies write+execute+http permissions (the agents run unattended)",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show logs on the console. The level comes from --logging-level (or "
        "config); if neither is set, defaults to INFO. Does not otherwise change "
        "the log level.",
    )
    parser.add_argument(
        "--logging-level",
        type=str.upper,
        choices=LOG_LEVELS,
        metavar="LEVEL",
        default=None,
        help="Set the logging level for this session (e.g. DEBUG, INFO). Logs are written to .ayder/log/ayder.log",
    )
    parser.add_argument(
        "--log-channel", type=str, default=None, metavar="CHANNELS",
        help="Comma-separated channels to log (llm,tool,agent,context,plugin,ui,"
             "core,external). Omit for all. Never filters the error log.",
    )
    parser.add_argument(
        "--trace", action="store_true",
        help="Write structured events to .ayder/log/trace.jsonl (not a log level).",
    )

    parser.add_argument(
        "--resume",
        type=str,
        metavar="ID",
        default=None,
        help="Resume a saved session by id (or unique prefix) from "
        ".ayder/sessions/. Takes no other session options "
        "(restores the original model, permissions, and system prompt).",
    )

    # Version flag
    parser.add_argument("--version", action="version", version=get_app_version())


# The verbs of `ayder plugin`, and the old top-level commands that name them.
_OLD_PLUGIN_COMMANDS = {
    "install-plugin": "install",
    "uninstall-plugin": "uninstall",
    "update-plugin": "update",
    "list-plugins": "list",
}


_HELP_EPILOG = "Agents: `ayder agent -h`. Plugins: `ayder plugin -h` (install, uninstall, update, list, disable, enable)"


def _add_install_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "source", help="Plugin name[@ref], GitHub URL or local path"
    )
    parser.add_argument(
        "--project", action="store_true",
        help="Install to project-local .ayder/plugins/ instead of global",
    )
    parser.add_argument(
        "--force", action="store_true", help="Overwrite if already installed"
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", help="Auto-confirm dependency installation"
    )


def _add_uninstall_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="Plugin name to uninstall")


def _add_switch_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="Plugin name")


def _add_update_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "name", nargs="?", default=None, help="Plugin name (omit for all)"
    )


_PLUGIN_VERBS = {
    "install": (
        "Install a plugin by name (from ayder/ayder-plugins), GitHub URL or local path",
        _add_install_args,
    ),
    "uninstall": ("Uninstall a plugin by name", _add_uninstall_args),
    "update": ("Update one or all plugins", _add_update_args),
    "list": ("List installed plugins", None),
    "disable": ("Stop loading a plugin, keeping it installed", _add_switch_args),
    "enable": ("Load a disabled plugin again", _add_switch_args),
}


def create_parser() -> argparse.ArgumentParser:
    """Create and configure the argument parser (includes plugin subcommands)."""
    parser = argparse.ArgumentParser(
        prog="ayder", description="AI-powered CLI assistant", epilog=_HELP_EPILOG
    )

    # The metavar keeps the old commands out of usage lines and help.
    subparsers = parser.add_subparsers(dest="subcommand", metavar="{agent,plugin}")

    agents = subparsers.add_parser("agent", help="Manage project agent files")
    agent_verbs = agents.add_subparsers(dest="agent_verb", required=True)
    agent_verbs.add_parser("list", help="List project agents")

    importer = agent_verbs.add_parser("import", help="Import agents from config.toml")
    importer.add_argument("names", nargs="*", metavar="NAME")
    importer.add_argument("--force", action="store_true", help="Replace existing files")

    # `ayder plugin <verb>`: plugin management
    plugin_parser = subparsers.add_parser(
        "plugin", help="Manage plugins (install, uninstall, update, list)"
    )
    verbs = plugin_parser.add_subparsers(dest="verb", required=True)
    for verb, (help_text, add_args) in _PLUGIN_VERBS.items():
        verb_parser = verbs.add_parser(verb, help=help_text)
        if add_args is not None:
            add_args(verb_parser)

    # The old top-level commands, deprecated until 2.6.0: same arguments as
    # their verbs, and no help= so the command list doesn't show them.
    for old, verb in _OLD_PLUGIN_COMMANDS.items():
        _, add_args = _PLUGIN_VERBS[verb]
        old_parser = subparsers.add_parser(old)
        if add_args is not None:
            add_args(old_parser)

    _add_common_args(parser)

    return parser


def _create_detection_parser() -> argparse.ArgumentParser:
    """Read the arguments as the base parser does, silently, to find the command.

    No -h and no subcommands, so `ayder plugin install -h` reaches the full
    parser. An argument error means "no management command": the base parser then
    reports it as usual.
    """
    parser = argparse.ArgumentParser(
        prog="ayder", add_help=False, exit_on_error=False
    )
    _add_common_args(parser)
    parser.add_argument("command", nargs="?", default=None)
    return parser


def _is_subcommand(argv: list[str]) -> bool:
    """Whether *argv*'s command, read after any options, is a management command.

    Each candidate word is checked with the arguments up to it only: the words
    after the command are the command's own (`install-plugin src --f` is
    install's --force, not ayder's --file).
    """
    parser = _create_detection_parser()
    for i, word in enumerate(argv):
        if word not in ("agent", "plugin") and word not in _OLD_PLUGIN_COMMANDS:
            continue
        try:
            known, _ = parser.parse_known_args(argv[: i + 1])
        except argparse.ArgumentError:
            return False
        if known.command == word:
            return True
    return False


def _create_base_parser() -> argparse.ArgumentParser:
    """Create a parser without management subcommands but with the positional command arg.

    Used by main() when no management subcommand is detected, so that free-form
    command strings (e.g. `ayder -w "do something"`) are accepted as plain
    positionals without being validated against subcommand choices.
    """
    parser = argparse.ArgumentParser(
        prog="ayder", description="AI-powered CLI assistant", epilog=_HELP_EPILOG
    )
    _add_common_args(parser)

    # Positional command argument (not present in create_parser to avoid
    # conflicting with plugin subcommand choices)
    parser.add_argument(
        "command", nargs="?", default=None, help="Command to execute directly"
    )

    return parser


def build_logging_settings(args, cfg) -> LoggingSettings:
    """Resolve CLI args + config into frozen LoggingSettings. CLI wins."""
    from ayder_cli.log import SELECTABLE_CHANNELS, level_no

    level = getattr(args, "logging_level", None) or cfg.logging_level
    if getattr(args, "verbose", False) and level is None:
        level = "INFO"
    level = level or "NONE"

    channels = None
    if getattr(args, "log_channel", None):
        requested = [c.strip() for c in args.log_channel.split(",") if c.strip()]
        unknown = [c for c in requested if c not in SELECTABLE_CHANNELS]
        if unknown:
            print(
                f"Error: unknown log channel(s): {', '.join(unknown)}. "
                f"Expected: {', '.join(SELECTABLE_CHANNELS)}",
                file=sys.stderr,
            )
            sys.exit(1)
        channels = frozenset(requested)

    channel_levels: dict[str, int | None] = {}
    for channel, name in (cfg.logging_channels or {}).items():
        channel_levels[channel] = None if name == "NONE" else level_no(name)

    verbose = bool(getattr(args, "verbose", False))
    return LoggingSettings(
        level=level,
        channels=channels,
        channel_levels=channel_levels,
        trace_enabled=bool(getattr(args, "trace", False)) or cfg.logging_trace_enabled,
        console=verbose,
        console_stream=sys.stdout if verbose else None,
        file_enabled=cfg.logging_file_enabled,
        file_path=cfg.logging_file_path,
        error_path=cfg.logging_error_path,
        trace_path=cfg.logging_trace_path,
        rotation=cfg.logging_rotation,
        retention=cfg.logging_retention,
    )


def main():
    """Main entry point for the CLI."""
    # Find the command the way the parser reads the arguments, so options that
    # take a value (`-c x.toml plugin list`) don't hide it. The full parser,
    # whose subcommands reject any other word, is used only for management commands.
    has_subcommand = _is_subcommand(sys.argv[1:])

    if has_subcommand:
        parser = create_parser()
        args = parser.parse_args()
        args.command = None
        plugin_verb = (
            args.verb if args.subcommand == "plugin"
            else _OLD_PLUGIN_COMMANDS.get(args.subcommand)
        )
        if args.subcommand in _OLD_PLUGIN_COMMANDS:
            print(
                f"{args.subcommand} is now `ayder plugin {plugin_verb}`; "
                "the old form goes in 2.6.0",
                file=sys.stderr,
            )
    else:
        # Build the parser without subparsers so a free-form `ayder -w "do X"`
        # command string is accepted as a plain positional.
        parser = _create_base_parser()
        args = parser.parse_args()
        args.subcommand = None
        plugin_verb = None

    # Apply the -c/--config override before anything reads the config file.
    if getattr(args, "config", None):
        from ayder_cli.core.config import set_config_path

        config_file = Path(args.config).expanduser()
        if not config_file.is_file():
            print(f"Error: Config file not found: {args.config}", file=sys.stderr)
            sys.exit(1)
        set_config_path(config_file)

    if args.subcommand == "agent":
        from ayder_cli.agents.catalog import AgentCatalog
        from ayder_cli.core.context import ProjectContext

        catalog = AgentCatalog(ProjectContext())
        if args.agent_verb == "import":
            from ayder_cli.agents.importer import import_agents

            sys.exit(import_agents(catalog, args.names, args.force))
        snapshot = catalog.scan()
        if snapshot.problem:
            print(snapshot.problem)
        elif not snapshot.present:
            print("No project agents.")
        for row in snapshot.rows():
            line = row.get("problem") or (
                "{name} | {description} | {provider} | {model}".format(**row)
            )
            print(f"{line} | {row['source']}" if row.get("source") else line)
        sys.exit(0)

    # First run: no config file before load_config writes the template. The TUI
    # then opens the config wizard. With -c the file must already exist.
    from ayder_cli.core import config as config_module

    first_run = not config_module.CONFIG_PATH.exists()

    from ayder_cli.core.config import load_config

    cfg = load_config(notify_migration=True, output=print)
    log_settings = build_logging_settings(args, cfg)
    setup_logging(log_settings)
    install_exception_hooks()
    set_log_dir(log_settings.file_path)

    # Imported only now: importing cli_runner runs tool discovery, which logs,
    # and a record logged before setup_logging() goes to Loguru's stderr default.
    from ayder_cli.cli_runner import (
        run_command,
        _run_tasks_cli,
        _run_implement_cli,
        _run_implement_all_cli,
    )

    # Handle `ayder plugin <verb>` and the old plugin commands
    if plugin_verb == "install":
        from ayder_cli.tools.plugin_manager import (
            install_plugin,
            install_plugin_dependencies,
            shadowed_folder_notice,
            uninstall_plugin,
            PluginError,
        )
        notice = shadowed_folder_notice(args.source)
        if notice:
            print(notice)
        try:
            manifest = install_plugin(
                args.source,
                project_local=args.project,
                project_path=Path.cwd() if args.project else None,
                force=args.force,
            )
            # Handle dependencies
            if manifest.dependencies:
                print(f"Plugin '{manifest.name}' requires dependencies:")
                for dep, version in manifest.dependencies.items():
                    print(f"  {dep} {version}")
                if getattr(args, "yes", False):
                    confirm = "y"
                else:
                    confirm = input("Install dependencies? [y/N] ")
                if confirm.lower() == "y":
                    try:
                        install_plugin_dependencies(manifest.dependencies)
                    except Exception as e:  # noqa: BLE001 - plugin install boundary: a failing dependency install must roll back, not traceback out of the CLI
                        logger.opt(exception=True).error(
                            "Dependency install failed for plugin {!r}; rolling back",
                            manifest.name,
                        )
                        # Rollback: remove the installed plugin
                        uninstall_plugin(
                            manifest.name,
                            project_path=Path.cwd() if args.project else None,
                        )
                        print(f"Error installing dependencies: {e}", file=sys.stderr)
                        print(f"Plugin '{manifest.name}' removed (rollback).", file=sys.stderr)
                        sys.exit(1)
            print(f"Plugin '{manifest.name}' v{manifest.version} installed.")
        except PluginError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if plugin_verb == "uninstall":
        from ayder_cli.tools.plugin_manager import uninstall_plugin, PluginError
        try:
            uninstall_plugin(args.name, project_path=Path.cwd())
            print(f"Plugin '{args.name}' uninstalled.")
        except PluginError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if plugin_verb == "list":
        from ayder_cli.tools.plugin_manager import list_installed_plugins
        plugins = list_installed_plugins(project_path=Path.cwd())
        if not plugins:
            print("No plugins installed.")
        else:
            print("Installed plugins:")
            for p in plugins:
                source_info = p.get("source", "unknown")
                scope = p.get("scope", "global")
                disabled = " (disabled)" if p.get("disabled") else ""
                print(f"  {p['name']:20s} v{p['version']:10s} ({scope}: {source_info}){disabled}")
        return

    if plugin_verb in ("disable", "enable"):
        from ayder_cli.tools.plugin_manager import set_plugin_disabled, PluginError
        disable = plugin_verb == "disable"
        try:
            changed = set_plugin_disabled(args.name, disable, project_path=Path.cwd())
        except PluginError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        if changed:
            effect = "not loaded" if disable else "loaded"
            print(f"Plugin '{args.name}' {plugin_verb}d. It is {effect} from the next start of ayder.")
        else:
            print(f"Plugin '{args.name}' is already {plugin_verb}d.")
        return

    if plugin_verb == "update":
        from ayder_cli.tools.plugin_manager import update_plugin, PluginError
        try:
            updated = update_plugin(args.name, project_path=Path.cwd())
            if updated:
                print(f"Updated: {', '.join(updated)}")
            else:
                print("No plugins to update.")
        except PluginError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    # --resume: restore a saved session and launch the TUI. It is mutually
    # exclusive with session-shaping options — the saved file already carries
    # the provider, model, permissions, agent mode, and any --system-prompt text; the
    # app rebuilds the rest of the system prompt for this session.
    if getattr(args, "resume", None):
        _conflicts: list[str] = []
        if getattr(args, "agent", False):
            _conflicts.append("--agent")
        if getattr(args, "system_prompt", None):
            _conflicts.append("--system-prompt")
        if getattr(args, "w", False):
            _conflicts.append("-w")
        if getattr(args, "x", False):
            _conflicts.append("-x")
        if getattr(args, "http", False):
            _conflicts.append("--http")
        if getattr(args, "file", None):
            _conflicts.append("--file/-f")
        if getattr(args, "stdin", False):
            _conflicts.append("--stdin")
        if getattr(args, "command", None):
            _conflicts.append("a command")
        if getattr(args, "implement", None):
            _conflicts.append("--implement")
        if getattr(args, "implement_all", False):
            _conflicts.append("--implement-all")
        if getattr(args, "tasks", False):
            _conflicts.append("--tasks")
        if _conflicts:
            print(
                "Error: --resume takes no other options — it restores the "
                "original session's settings. Usage: ayder --resume <id>",
                file=sys.stderr,
            )
            sys.exit(1)

        from ayder_cli.core.session import SessionError, load_session

        try:
            sess = load_session(args.resume)
        except SessionError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        from ayder_cli.core.config import list_provider_profiles
        from ayder_cli.tui import run_tui

        provider = sess.provider
        if provider and provider not in list_provider_profiles():
            print(
                f"Warning: provider '{provider}' from the saved session is not "
                "configured; using the default provider.",
                file=sys.stderr,
            )
            provider = None

        run_tui(
            model=sess.model or "default",
            provider=provider,
            safe_mode=sess.safe_mode,
            permissions=set(sess.permissions),
            agent_mode=sess.agent_mode,
            system_prompt_override=sess.system_prompt_override,
            initial_messages=sess.messages,
            resume_session_id=sess.session_id,
            resume_scratch_dir=sess.scratch_dir,
            resume_added_directories=sess.added_directories,
            agent_contexts=sess.agent_contexts,
            session_agents=sess.session_agents,
            session_name=getattr(args, "name", None),
            first_run=first_run,
            log_settings=log_settings,
        )
        return

    # Build granted permissions set from flags
    # Read tools are auto-approved by default (use --no-r to disable)
    granted = {"r"}
    if args.w:
        granted.add("w")
    if args.x:
        granted.add("x")
    if args.http:
        granted.add("http")
    # --agent runs an autonomous orchestrator whose agents must write code, run
    # commands, and fetch docs unattended — imply write+execute+http.
    if args.agent:
        granted.update({"w", "x", "http"})

    # --agent: warn early if the harness has nothing to orchestrate.
    if args.agent:
        from ayder_cli.agents.catalog import IMPORT_HINT, AgentCatalog
        from ayder_cli.core.context import ProjectContext

        snapshot = AgentCatalog(ProjectContext()).scan()
        if not snapshot.present:
            print(f"Warning: --agent: {snapshot.problem or IMPORT_HINT}", file=sys.stderr)

    # Handle task-related CLI options
    if args.tasks:
        sys.exit(_run_tasks_cli())
    if args.implement:
        sys.exit(
            _run_implement_cli(
                args.implement, permissions=granted, enable_agents=args.agent
            )
        )
    if args.implement_all:
        sys.exit(_run_implement_all_cli(permissions=granted, enable_agents=args.agent))

    # Read the --system-prompt override file (overrides prompts.py base prompt).
    system_prompt_override = None
    if args.system_prompt:
        sp_file = Path(args.system_prompt).expanduser()
        try:
            system_prompt_override = sp_file.read_text()
        except FileNotFoundError:
            print(
                f"Error: System prompt file not found: {args.system_prompt}",
                file=sys.stderr,
            )
            sys.exit(1)
        except Exception as e:  # noqa: BLE001 - CLI entry boundary: residual after FileNotFoundError; any read failure exits with a message, not a traceback
            logger.opt(exception=True).error("Failed to read system prompt file")
            print(
                f"Error reading system prompt file {args.system_prompt}: {e}",
                file=sys.stderr,
            )
            sys.exit(1)

    # Handle file/stdin input
    context = None
    question = args.command

    if args.file:
        try:
            context = Path(args.file).read_text()
        except FileNotFoundError:
            print(f"Error: File not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:  # noqa: BLE001 - CLI entry boundary: residual after FileNotFoundError; any read failure exits with a message, not a traceback
            logger.opt(exception=True).error("Failed to read --file input")
            print(f"Error reading file {args.file}: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.stdin:
        if sys.stdin.isatty():
            print("Error: --stdin requires piped input", file=sys.stderr)
            sys.exit(1)
        context = sys.stdin.read()

    if context is not None and question:
        prompt = f"Context:\n{context}\n\nQuestion: {question}"
    elif context is not None:
        prompt = context
    elif question:
        prompt = question
    else:
        # Default: TUI mode
        from ayder_cli.tui import run_tui

        run_tui(
            permissions=granted,
            agent_mode=args.agent,
            system_prompt_override=system_prompt_override,
            session_name=getattr(args, "name", None),
            log_settings=log_settings,
            first_run=first_run,
        )
        return

    sys.exit(
        run_command(
            prompt,
            permissions=granted,
            agent_mode=args.agent,
            system_prompt_override=system_prompt_override,
        )
    )


if __name__ == "__main__":
    main()

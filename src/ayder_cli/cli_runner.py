"""CLI command runners for single-command execution and task management.

This module contains the logic for running the CLI in different modes:
- Single command execution (run_command)
- Task management commands (_run_tasks_cli, _run_implement_cli, _run_implement_all_cli)

All CLI paths drive ChatLoop via CliCallbacks, sharing the same async
execution engine used by the TUI.
"""

import asyncio
import sys
from pathlib import Path

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.tool import register_agent_tool
from ayder_cli.application.runtime_factory import create_runtime
from ayder_cli.providers import ProviderUnavailableError
from ayder_cli.cli_callbacks import CliCallbacks
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig, new_session_id
from ayder_cli.diagnostics import install_asyncio_handler
from ayder_cli.log import get_logger

logger = get_logger("core")


def _warn_missing_plugin_dependencies(tool_registry) -> None:
    """Print the loaded plugins' missing dependencies, with their fixes, to stderr.

    stdout carries only the answer. Nothing is installed, and the turn runs.
    """
    from ayder_cli.tools import plugin_manager

    problems = plugin_manager.missing_dependencies(
        plugin_manager.global_plugins() + tool_registry.project_plugins
    )
    if not problems:
        return
    try:
        print(plugin_manager.dependency_message(problems), file=sys.stderr)
    except OSError:
        pass  # a stderr that can't take the write (a full pipe) must not stop the turn


def _run_loop(
    prompt: str,
    permissions: set | None = None,
    system_prompt_override: str | None = None,
) -> int:
    """Create a ChatLoop with CliCallbacks and run it.

    Shared helper used by CommandRunner, TaskRunner._execute_task, and
    TaskRunner.implement_all.

    Args:
        prompt: The user prompt to send to the loop.
        permissions: Granted permission categories.
        system_prompt_override: When set, use this text as the system prompt base
            instead of the built-in prompts.py prompt (ayder --system-prompt FILE).

    Returns:
        Exit code: 0 when the turn finished, 1 when it ended in an error (stream
        failure, empty response, reasoning-only limit, max_iterations), 130 on Ctrl+C.
    """
    session_id = new_session_id()
    agent_registry: AgentRegistry

    def prepare_session(cfg, project, processes, tools, tags):
        nonlocal agent_registry
        catalog = AgentCatalog(project)
        agent_registry = AgentRegistry(
            catalog=catalog,
            parent_config=cfg,
            project_ctx=project,
            process_manager=processes,
            permissions=set(permissions or {"r"}),
            read_config=lambda: rt.config,
            read_permissions=lambda: config.permissions,
            read_tags=lambda: config.tool_tags,
            read_inventory=lambda tags: tools.selected_names(tags),
            agent_timeout=cfg.agent_timeout,
            max_concurrent_agents=cfg.max_concurrent_agents,
            session_id=session_id,
        )
        register_agent_tool(tools, agent_registry)
        return tags

    rt = create_runtime(
        system_prompt_override=system_prompt_override,
        prepare_session=prepare_session,
    )
    _warn_missing_plugin_dependencies(rt.tool_registry)

    rt.conversation.ask(prompt)

    config = ChatLoopConfig(
        model=rt.config.model,
        provider=rt.config.provider,
        max_context_tokens=rt.config.max_context_tokens,
        max_output_tokens=rt.config.max_output_tokens,
        stop_sequences=list(rt.config.stop_sequences),
        permissions=set(permissions or {"r"}),
        tool_tags=rt.tool_tags,
        max_iterations=rt.config.max_iterations,
        session_id=session_id,
    )

    cb = CliCallbacks(verbose=rt.config.verbose)
    loop = ChatLoop(
        llm=rt.llm_provider,
        registry=rt.tool_registry,
        conversation=rt.conversation,
        config=config,
        callbacks=cb,
    )

    async def _drive() -> None:
        install_asyncio_handler(asyncio.get_running_loop())
        # AgentRegistry.dispatch needs a running loop to schedule agent runs
        # via run_coroutine_threadsafe. Wire it before entering the chat loop
        # so agent(action="call") works in single-shot CLI mode too.
        agent_registry.set_loop(asyncio.get_running_loop())
        async with loop.session_facts(rt.config):
            await loop.run()

    try:
        asyncio.run(_drive())
    except KeyboardInterrupt:
        print(file=sys.stderr)  # end the "^C" line
        print("Interrupted.", file=sys.stderr)
        return 130
    print()  # Ensure terminal prompt starts on a new line after streaming output
    outcome = loop.outcome
    if outcome is not None and outcome.status == "failed":
        if not outcome.reported:
            # The callbacks could not print it: say it here, once.
            print(outcome.message, file=sys.stderr)
        return 1
    if outcome is not None and outcome.status == "cancelled":
        return 130
    return 0


class CommandRunner:
    """Runner for single command execution mode."""

    def __init__(self, prompt: str, permissions=None,
                 system_prompt_override: str | None = None):
        self.prompt = prompt
        self.permissions = permissions
        self.system_prompt_override = system_prompt_override

    def run(self) -> int:
        """Execute the command and return exit code.

        Returns:
            Exit code (0 for success, 1 for error)
        """
        try:
            return _run_loop(
                self.prompt,
                permissions=self.permissions,
                system_prompt_override=self.system_prompt_override,
            )
        except ProviderUnavailableError as e:
            print(str(e), file=sys.stderr)   # message already starts with "Error:"
            return 1
        except Exception as e:  # noqa: BLE001 - CLI exit-code boundary: residual after ProviderUnavailableError; every failure becomes exit 1
            logger.opt(exception=True).error("Single-command run failed")
            print(f"Error: {e}", file=sys.stderr)
            return 1


def run_command(prompt: str, permissions=None,
                system_prompt_override: str | None = None) -> int:
    """Execute a single command and return exit code.

    Args:
        prompt: The command/prompt to execute
        permissions: Set of granted permission categories (e.g. {"r", "w", "x", "http"})
        system_prompt_override: When set, use this text as the system prompt base
            instead of the built-in prompts.py prompt (ayder --system-prompt FILE).

    Returns:
        Exit code (0 for success, 1 for error)
    """
    runner = CommandRunner(
        prompt, permissions=permissions,
        system_prompt_override=system_prompt_override,
    )
    return runner.run()


class TaskRunner:
    """Runner for task-related CLI commands."""

    @staticmethod
    def list_tasks() -> int:
        """List all tasks and return exit code.

        Returns:
            Exit code (0 for success, 1 for error)
        """
        try:
            from ayder_cli.core.context import ProjectContext
            from ayder_cli.tools.builtins.tasks import list_tasks

            result = list_tasks(ProjectContext("."))
            print(result)
            return 0
        except Exception as e:  # noqa: BLE001 - CLI exit-code boundary: task listing failure becomes exit 1, not a traceback
            logger.opt(exception=True).error("Task listing failed")
            print(f"Error: {e}", file=sys.stderr)
            return 1

    @staticmethod
    def implement_task(task_query: str, permissions=None) -> int:
        """Implement a specific task by ID or name.

        Args:
            task_query: Task ID or name pattern to search for
            permissions: Set of granted permission categories

        Returns:
            Exit code (0 for success, 1 for error/not found)
        """
        try:
            from ayder_cli.core.context import ProjectContext
            from ayder_cli.tools.builtins.tasks import (
                _get_tasks_dir,
                _get_task_path_by_id,
                _extract_id,
                _parse_title,
            )

            project_ctx = ProjectContext(".")
            tasks_dir = _get_tasks_dir(project_ctx)

            # Try to find by ID first
            try:
                task_id = int(task_query)
                task_path = _get_task_path_by_id(project_ctx, task_id)
                if task_path:
                    return TaskRunner._execute_task(task_path, project_ctx, permissions)
            except ValueError:
                pass

            # Search by name/pattern
            query_lower = task_query.lower()
            for task_file in sorted(tasks_dir.glob("*.md")):
                task_id = _extract_id(task_file.name)
                if task_id is None:
                    continue
                title = _parse_title(task_file)
                if query_lower in title.lower():
                    return TaskRunner._execute_task(task_file, project_ctx, permissions)

            print(f"No tasks found matching: {task_query}", file=sys.stderr)
            return 1
        except ProviderUnavailableError as e:
            print(str(e), file=sys.stderr)
            return 1
        except Exception as e:  # noqa: BLE001 - CLI exit-code boundary: task implementation failure becomes exit 1, not a traceback
            logger.opt(exception=True).error("Task implementation failed")
            print(f"Error: {e}", file=sys.stderr)
            return 1

    @staticmethod
    def _execute_task(
        task_path: Path,
        project_ctx,
        permissions,
    ) -> int:
        """Execute a single task file.

        Args:
            task_path: Path to the task markdown file
            project_ctx: ProjectContext instance
            permissions: Set of granted permission categories

        Returns:
            Exit code (0 for success, 1 for error)
        """
        from ayder_cli.prompts import TASK_EXECUTION_PROMPT_TEMPLATE

        rel_path = project_ctx.to_relative(task_path)
        prompt = TASK_EXECUTION_PROMPT_TEMPLATE.format(task_path=rel_path)
        return _run_loop(prompt, permissions=permissions)

    @staticmethod
    def implement_all(permissions=None) -> int:
        """Implement all pending tasks sequentially.

        Args:
            permissions: Set of granted permission categories

        Returns:
            Exit code (0 for success, 1 for error)
        """
        try:
            from ayder_cli.prompts import TASK_EXECUTION_ALL_PROMPT_TEMPLATE

            return _run_loop(
                TASK_EXECUTION_ALL_PROMPT_TEMPLATE,
                permissions=permissions,
            )
        except ProviderUnavailableError as e:
            print(str(e), file=sys.stderr)
            return 1
        except Exception as e:  # noqa: BLE001 - CLI exit-code boundary: implement-all failure becomes exit 1, not a traceback
            logger.opt(exception=True).error("Implement-all run failed")
            print(f"Error: {e}", file=sys.stderr)
            return 1


def _run_tasks_cli() -> int:
    """List all tasks and exit."""
    return TaskRunner.list_tasks()


def _run_implement_cli(task_query: str, permissions=None) -> int:
    """Implement a specific task by ID or name."""
    return TaskRunner.implement_task(task_query, permissions=permissions)


def _run_implement_all_cli(permissions=None) -> int:
    """Implement all pending tasks sequentially."""
    return TaskRunner.implement_all(permissions=permissions)

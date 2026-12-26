# Agent Guidelines for ayder-cli

This document provides coding standards, tool configurations, and workflows for AI agents working on the ayder-cli project.

## Project Overview

- **Language**: Python 3.12+
- **Package Manager**: `uv` (installed at `/opt/homebrew/bin/uv`)
- **Task Runner**: `poe` (Poe the Poet)
- **Virtual Environment**: `.venv` (already configured)
- **Project Structure**: Standard Python package in `src/ayder_cli/`

## Tech Stack

### Core Dependencies

| Package | Purpose | Version |
|---------|---------|---------|
| **openai** | OpenAI-compatible API client for LLM calls | latest |
| **ollama** | Native Ollama API client (Ollama provider) | >=0.6.2 |
| **loguru** | Logging backend (channel loggers, masking sinks) | >=0.7,<0.8 |
| **httpx** | Config wizard URL-error handling, Ollama retry classification, library log filtering, and mock transports and HTTP errors in tests | latest |
| **curl_cffi** | HTTP client for `fetch_web` | >=0.17,<1 |
| **mcp** | Model Context Protocol client (built-in MCP) | >=1.19,<2 |
| **rich** | Rich text and beautiful formatting | >=13.0.0 |
| **textual** | Terminal User Interface (TUI) framework | ==8.2.8 |
| **python-dotenv** | Environment variable management | >=1.0.0 |
| **tomlkit** | Comment-preserving `config.toml` edits (config wizard) | >=0.13 |

Optional extras: `anthropic`, `google` (google-genai), `glm` (zhipuai>=2, with pydantic<2.14 because zhipuai holds mcp at 1.19.0), `all` (the three provider extras); `mcp` is an empty compatibility extra.

### Development Dependencies

| Package | Purpose | Version |
|---------|---------|---------|
| **pytest** | Testing framework | >=9.0.3 |
| **pytest-cov** | Code coverage | >=7.1.0 |
| **pytest-xdist** | Parallel test execution | >=3.8.0 |
| **pytest-timeout** | Test timeout protection | >=2.4.0 |
| **pytest-instafail** | Show failures immediately | >=0.5.0 |
| **pytest-asyncio** | Async test support | >=1.3.0 |
| **poethepoet** | Task runner | >=0.44.0 |
| **ruff** | Fast Python linter | >=0.15.12 |
| **mypy** | Static type checker | >=1.20.2 |
| **pyright** | Static type checker (Microsoft) | >=1.1.409 |

The dev group also installs the optional provider SDKs (`anthropic`, `google-genai`, `zhipuai>=2`) so their tests run.

### Build System

- **Build Backend**: `hatchling`
- **Package Format**: PEP 621 compliant pyproject.toml

## Project Structure

```
ayder-cli/
├── src/ayder_cli/              # Main source code
│   ├── cli.py                  # Entry point (argparse)
│   ├── __main__.py             # `python -m ayder_cli`
│   ├── cli_runner.py           # Single-command (non-TUI) runs and task commands
│   ├── cli_callbacks.py        # CliCallbacks (ChatCallbacks for plain terminal runs)
│   ├── console.py              # Rich console instance
│   ├── version.py              # Version info
│   ├── log.py                  # Channel-scoped loguru accessors
│   ├── logging_config.py       # Loguru sinks + stdlib-logging bridge
│   ├── masking.py              # Credential masking for log text
│   ├── diagnostics.py          # Process-level exception capture
│   ├── parser.py               # Unified LLM output parser (ContentProcessor)
│   ├── process_manager.py      # Background processes (own process group, group kill)
│   ├── prompts.py              # System prompt templates + environment section
│   ├── ui.py                   # The line that says what a tool call will do (confirm dialog)
│   │
│   ├── core/                   # Core infrastructure
│   │   ├── config.py           # Pydantic config with validation
│   │   ├── config_migration.py # Config schema v2.0 migration
│   │   ├── config_editor.py    # Comment-preserving [llm.*] profile edits (config wizard)
│   │   ├── context.py          # ProjectContext (project, added directories and scratch)
│   │   ├── result.py           # ToolSuccess/ToolError types
│   │   ├── session.py          # TUI history, grants, added directories, roles and contexts
│   │   ├── skills.py           # Skill discovery, scope, load blocks, active set
│   │   ├── reasoning.py        # Reasoning settings (think / reasoning_effort)
│   │   └── tool_results.py     # Default cut of a tool result while the window is not known
│   │
│   ├── context/                # Context facts and policy (no imports from the rest of ayder)
│   │   ├── facts.py            # Usage, Limits, Stop, ContextOverflow: what a server reports
│   │   ├── conversation.py     # Conversation: raw messages, checkpoint, what the model is sent
│   │   ├── budget.py           # Budget: size of a request, limits, when to compact
│   │   ├── settlement.py       # Which tool results and skills fit in the context
│   │   ├── compaction.py       # Compactor: a summary takes the place of older messages
│   │   └── recovery.py         # Requests: checks before a request, one recovery from a refusal
│   │
│   ├── agents/                 # Multi-agent system
│   │   ├── definition.py       # AgentDefinition (files and session agents)
│   │   ├── catalog.py          # AgentCatalog (project, user-wide and session agents)
│   │   ├── importer.py         # Import legacy tables into user or project files
│   │   ├── contexts.py         # Preserved agent conversations and scratch
│   │   ├── registry.py         # AgentRegistry (dispatch, queue, lifecycle)
│   │   ├── run.py              # AgentRun (per-dispatch state the main LLM polls)
│   │   ├── runner.py           # AgentRunner (one isolated ChatLoop per dispatch)
│   │   ├── callbacks.py        # AgentCallbacks (ChatCallbacks for agents)
│   │   ├── worktree.py         # Git worktree isolation for agents
│   │   └── tool.py             # Main `agent`, `create_agent` and agent-only `report_outcome`
│   │
│   ├── application/            # Shared application layer (CLI + TUI)
│   │   ├── context_runtime.py  # ContextRuntime: the context engine over the model in use
│   │   ├── execution_policy.py # ExecutionPolicy, PermissionDeniedError
│   │   ├── message_contract.py # LLM message format contracts
│   │   ├── runtime_factory.py  # create_runtime() + create_agent_runtime()
│   │   └── validation.py       # ValidationAuthority, SchemaValidator
│   │
│   ├── loops/
│   │   └── chat_loop.py        # ChatLoop, ChatLoopConfig, ChatCallbacks (the only loop)
│   │
│   ├── providers/              # LLM provider implementations
│   │   ├── base.py             # AIProvider protocol, NormalizedStreamChunk
│   │   ├── orchestrator.py     # Factory: create(config) → provider
│   │   ├── retry.py            # Retry wrapper (backoff, mid-stream recovery, stall timeout)
│   │   ├── facts_session.py    # FactsSession (a session's limits lookups and last reply)
│   │   ├── evren.py            # evren gateway terms-of-use acceptance (/model)
│   │   └── impl/               # Individual provider drivers
│   │       ├── openai.py       # OpenAIProvider (base for most drivers)
│   │       ├── ollama.py       # OllamaProvider (routes through ollama_drivers/)
│   │       ├── ollama_inspector.py  # Model introspection + native tool-call probe
│   │       ├── ollama_drivers/ # Per-family Ollama chat drivers + resolution matrix
│   │       ├── claude.py       # ClaudeProvider (Anthropic SDK)
│   │       ├── gemini.py       # GeminiProvider (Google GenAI SDK)
│   │       ├── deepseek.py     # DeepSeekProvider (OpenAI-compatible)
│   │       └── glm.py          # GLMNativeProvider (ZhipuAI SDK)
│   │
│   ├── services/
│   │   ├── interactions.py     # InteractionSink protocol (LLM debug events)
│   │   └── messaging_inbox.py  # Unix-socket inbox for prompts from peer processes
│   │
│   ├── tools/                  # Tool framework + built-in tools
│   │   ├── definition.py       # ToolDefinition dataclass + auto-discovery
│   │   ├── registry.py         # ToolRegistry (schemas, dispatch, system prompts)
│   │   ├── schemas.py          # OpenAI-format JSON schemas
│   │   ├── execution.py        # Tool execution pipeline
│   │   ├── hooks.py            # Middleware and execution callbacks
│   │   ├── normalization.py    # Argument aliases, path resolution, coercion
│   │   ├── mcp.py              # Built-in MCP tools from .ayder/mcp.json
│   │   ├── mcp_client.py       # MCP sessions + synchronous dispatch bridge
│   │   ├── plugin_manager.py   # Install/update/load external plugins
│   │   ├── plugin_api.py       # Plugin API version checks
│   │   ├── plugin_github.py    # Plugin download from GitHub
│   │   ├── plugin_status.py    # Plugin status badges
│   │   └── builtins/           # Built-in tool implementations
│   │       ├── *_definitions.py       # Tool definitions, auto-discovered
│   │       ├── filesystem.py          # file_explorer, read_file, file_editor
│   │       ├── search.py              # search_codebase
│   │       ├── utils_tools.py         # get_project_structure, manage_environment_vars
│   │       ├── shell.py               # bash
│   │       ├── background_process_tool.py  # background_process
│   │       ├── context.py             # context (stats, save/load, compact)
│   │       ├── note_tool.py           # note
│   │       ├── notes.py               # Note storage (.ayder/notes/)
│   │       ├── task_tool.py           # task
│   │       ├── tasks.py               # Task files (.ayder/tasks/)
│   │       ├── skill.py               # skill
│   │       └── web.py                 # fetch_web
│   │
│   ├── tui/                    # Textual TUI (main interface)
│   │   ├── __init__.py         # run_tui() entry point
│   │   ├── app.py              # AyderApp main application
│   │   ├── commands.py         # Slash command handlers
│   │   ├── config_wizard.py    # Config wizard screens (/config, first run)
│   │   ├── keybindings.py      # Keybinding registry
│   │   ├── helpers.py          # TUI helper functions
│   │   ├── adapter.py          # TUIInteractionSink (verbose debug)
│   │   ├── parser.py           # Re-exports of the unified ContentProcessor
│   │   ├── rendering.py        # Safe render helpers
│   │   ├── screens.py          # Modal screens (confirm, select, permission, task edit, …)
│   │   ├── theme_manager.py    # Theme loading and CSS
│   │   ├── types.py            # MessageType, ConfirmResult
│   │   └── widgets.py          # ChatView (+ thinking/tool/agent items), CLIInputBar, StatusBar, …
│   │
│   ├── skills/                 # Packaged built-in skills
│   │   ├── development-workflow/
│   │   │   └── SKILL.md
│   │   └── agentic-usage/
│   │       └── SKILL.md
│   │
│   └── themes/                 # TUI themes
│       ├── claude.py           # Claude theme CSS (RGB)
│       └── ayder.py            # ayder tokenised layout + ANSI/RGB palette ([ui] palette)
│
├── tests/                      # Test suite, mirrors src/ (agents/, core/, loops/, tools/, tui/, …)
├── docs/                       # GATE.md, PROJECT_STRUCTURE.md, config.toml.example, guides
├── .ayder/                     # Project data (tasks, notes, sessions, skills); gitignored
├── pyproject.toml              # Project configuration
├── AGENTS.md                   # This file
└── README.md                   # Introduction; the user documentation is in docs/
```

### Key Files Reference

| File | Purpose |
|------|---------|
| `cli.py` | Entry point, argument parsing |
| `tui/app.py` | Main TUI application (AyderApp) |
| `tui/commands.py` | Slash command handlers |
| `loops/chat_loop.py` | Async LLM + tool execution loop (ChatLoop + ChatCallbacks protocol) |
| `cli_runner.py` | Single-command (non-TUI) runs |
| `application/runtime_factory.py` | `create_runtime()` — single composition root for CLI + TUI |
| `application/execution_policy.py` | Shared permission + tool execution policy |
| `application/validation.py` | ValidationAuthority + SchemaValidator (single validation path) |
| `tools/definition.py` | ToolDefinition dataclass + auto-discovery from `*_definitions.py` |
| `tools/registry.py` | ToolRegistry: schemas, execution, system prompts, tag filtering |
| `core/config.py` | Configuration with Pydantic validation |
| `core/context.py` | ProjectContext for path sandboxing |
| `core/session.py` | Save and restore TUI sessions in `.ayder/sessions/` |
| `agents/catalog.py` | Live file precedence and session roles |
| `agents/importer.py` | Explicit conversion of legacy agent tables |
| `docs/agents/` | Nine example agent files for the profiles in `docs/config.toml.example` |
| `providers/orchestrator.py` | Factory dispatching to correct driver |
| `providers/impl/ollama_drivers/` | Per-family Ollama chat-driver package (matrix, registry, drivers, error classifier) |
| `providers/impl/ollama_inspector.py` | `OllamaInspector` with `probe_native_tool_calling()` for empirical model verification |
| `docs/README_OLLAMA.md` | **Ollama tool-call compatibility guide.** Read before adding/changing any matrix routing for an Ollama model. Covers the `OllamaInspector.probe_native_tool_calling()` API, equivalent `curl` recipes, the markup-leak detection table, and the decision flow for new families. |
| `docs/PROVIDERS.md` | Supported providers and their setup, Alibaba Cloud and evren included |
| `docs/CONFIGURATION.md` | Config wizard, profiles, every setting, reasoning effort, logging, colours |
| `docs/USAGE.md` | Command line, permissions, slash commands (the wording of `/help`), shortcuts, tasks |
| `docs/GATE.md` | The gate procedure every PR's final SHA passes |

## Environment Setup

This project uses `uv` as the package manager with a pre-configured `.venv`:

```bash
# Install dependencies (uv uses .venv automatically)
/opt/homebrew/bin/uv pip install -e ".[dev]"
```

## Running Commands - Three Options

### Option 1: Using `poe` (RECOMMENDED - Default)

Poe the Poet is the preferred task runner. It automatically uses the `.venv`:

```bash
# Run tests (excludes slow TUI tests) - uses pytest-timeout
uv run --active poe test

# Run tests in parallel (fastest - uses pytest-xdist)
uv run poe test-fast

# Run tests with coverage report (uses pytest-cov)
uv run poe test-cov

# Run all tests including TUI
uv run poe test-all

# Run tests with verbose output
uv run poe test-verbose

# Lint code
uv run poe lint

# Lint and auto-fix
uv run poe lint-fix

# Type check
uv run poe typecheck

# Clean cache files
uv run poe clean

# Run all checks (lint + typecheck + test)
uv run poe check-all

# List all available tasks
uv run poe --help
```

**Pytest Plugins Used:**
- **pytest-timeout** (30s) - Prevents tests from hanging
- **pytest-instafail** - Shows failures immediately
- **pytest-asyncio** - Async test support
- **pytest-xdist** (-n auto) - Parallel execution (test-fast only)
- **pytest-cov** - Coverage reporting (test-cov only)

**Poe tasks are defined in `pyproject.toml` under `[tool.poe.tasks]`**

### Option 2: Using `uv run` (Fallback)

If poe is not available, use `uv run` directly:

```bash
# Run tests
uv run pytest tests/ -x --timeout=30 --ignore=tests/ui/test_tui_chat_loop.py

# Run with coverage
uv run pytest tests/ --cov=src/ayder_cli --cov-report=term-missing

# Run specific test file
uv run pytest tests/test_cli.py -v

# Run specific test
uv run pytest tests/test_cli.py::TestMainFunction -v

# Lint
uv run ruff check src/

# Type check
uv run mypy src/
```

**Note**: `uv run` automatically detects and uses the `.venv` virtual environment.

### Option 3: Manual venv activation (Last Resort)

If neither poe nor uv run work, activate the venv manually:

```bash
source .venv/bin/activate
python3 -m pytest tests/ -x --timeout=30 --ignore=tests/ui/test_tui_chat_loop.py
python3 -m ruff check src/
python3 -m mypy src/
deactivate
```

## Python Coding Standards

### Code Style

- **Line Length**: 88 characters (Black-compatible)
- **Quotes**: Use double quotes for strings
- **Imports**: Sort with `isort` style (standard lib > third-party > local)
- **Type Hints**: Use Python 3.12+ syntax (`str | None` instead of `Optional[str]`)
- **Docstrings**: Use Google-style docstrings

### Naming Conventions

| Element | Convention | Example |
|---------|------------|---------|
| Modules | `snake_case` | `cli_runner.py` |
| Classes | `PascalCase` | `ChatSession` |
| Functions | `snake_case` | `run_command()` |
| Constants | `UPPER_SNAKE_CASE` | `DEFAULT_TIMEOUT` |
| Private | `_leading_underscore` | `_internal_func()` |

### Import Guidelines

```python
# Correct order:
import json
import sys
from pathlib import Path

import openai
from rich.panel import Panel

from ayder_cli.core.config import Config
from ayder_cli.ui import console
```

**Never use bare `*` imports.**

## Linting with Ruff

```bash
# Using poe (Recommended)
uv run poe lint
uv run poe lint-fix

# Using uv run (Fallback)
uv run ruff check src/
uv run ruff check src/ --fix
```

### Ruff Standards

The rule set is `select` under `[tool.ruff.lint]` in pyproject.toml:

- **E4, E7, E9**: pycodestyle import, statement and runtime-error rules (no formatting rules)
- **F**: Pyflakes (undefined names, unused imports)
- **TRY400, TRY401**: tryceratops `error-instead-of-exception` and `verbose-log-message`
- **BLE001**: flake8-blind-except `blind-except`
- **LOG, G**: flake8-logging and flake8-logging-format

`tests/**/*.py` ignores `BLE001` and `G004`. `poe lint` checks `src/` only.

**Before committing, ensure:**
```bash
uv run poe lint  # Must pass with no errors
```

## Type Checking with Mypy

```bash
# Using poe (Recommended)
uv run poe typecheck

# Using uv run (Fallback)
uv run mypy src/
```

## Type Checking with Pyright

Use the **pyright-lsp LSP server** for Pyright diagnostics — do not run `pyright` as a CLI command. The LSP tool provides real-time type errors directly from the language server.

### Type Annotation Standards

```python
# Use modern Union syntax
def func(x: str | None) -> int: ...

# Use built-in generics
def process(items: list[str]) -> dict[str, int]: ...
```

## Testing with pytest

```bash
# Using poe (Recommended)
uv run poe test          # Excludes slow TUI tests
uv run poe test-all      # All tests including TUI
uv run poe test-fast     # Parallel execution
uv run poe test-verbose  # Verbose output
uv run poe test-cov      # With coverage report
```

### Test Standards

- **Framework**: pytest with pytest-timeout, pytest-cov
- **Structure**: Mirror source structure in `tests/`
- **Naming**: `test_*.py` files, `test_*` functions, `Test*` classes
- **Coverage**: Maintain existing coverage levels
- **Timeout**: Use `--timeout=30` to prevent hanging tests

### Test Definitions

Plans and reviews use these values.

- **Kinds**
  - `baseline regression` — fails on the parent commit for a named reason, passes on the fix.
  - `new interface` — fails at its assertion once a minimal callable version exists (never on an `ImportError`).
  - `preservation` — passes before and after the change; its assertion depends on the behaviour it preserves.
- **Layers**
  - `unit` — a function or class, without a Textual app.
  - `tui` — a Textual app driven under `App.run_test()`.
- **Environment**
  - `local-faked` — the only one. No network: HTTP is faked with `httpx.MockTransport` passed to the SDK client; other I/O uses `unittest.mock`. No test reaches a real provider: the autouse fixture `provider_guard` (`tests/offline_guard.py`) answers metadata requests of the SDKs' default clients (`httpx`, `httpx2`, `aiohttp`, `requests`) and fails the test on any other request.

The gate procedure lives in [docs/GATE.md](docs/GATE.md).

### Writing Tests

```python
import pytest
from unittest.mock import patch, Mock

from ayder_cli import some_module


class TestFeature:
    """Test suite for feature."""

    def test_basic_functionality(self):
        """Test normal operation."""
        result = some_module.function()
        assert result == expected

    @patch("ayder_cli.module.subprocess.run")
    def test_with_mocking(self, mock_run):
        """Test with external dependencies mocked."""
        mock_run.return_value = Mock(returncode=0)
        result = some_module.function()
        assert mock_run.called
```

## Architecture

### Runtime Factory

`application/runtime_factory.py` provides `create_runtime()` — the single composition root used by both CLI and TUI. It assembles a `RuntimeComponents` dataclass containing: `config`, `llm_provider`, `process_manager`, `project_ctx`, `tool_registry`, `system_prompt`, `conversation`, `environment_prompt`.

### Conversation

A session, a one-shot run and an agent context each have one `Conversation` (`context/conversation.py`), and everything that adds a message does it there, on the event loop. `ask()` appends what the user asked for, `note()` what the harness writes in the user's name, `append()` the rest. Messages are never rewritten or removed one by one:

- `snapshot.messages()` is the whole conversation. The session file (schema version 2, `core/session.py`) holds what `Conversation.capture()` returns: these messages, what the view leaves out of them, the checkpoint, the last count and the model it was for. Kept agent contexts are saved the same way, with the characters that the agent's tools add to a request (`added_chars`), so that their size is right before anything is sent after a resume. The agent's driver says how many at the end of each run and compaction; the list and the save do not ask it. The number holds only for the view it was counted for. Any other view shows the size of its messages alone. `Conversation.restore()` reads it back; what was counted is an estimate from then on. A version 1 file has the messages alone.
- `snapshot.view()` is what the model is sent. After a compaction one message with the summary stands for the messages before it.
- The `context` and `skill` tools run on worker threads and read a snapshot, which never changes.
- The results of a batch go in together, in the order of the calls (`context/settlement.py`). One that does not fit beside what every request carries is replaced by a notice that says whether the call ran; the chat shows it all the same. Until the server has counted a request and named a limit, `max_result_chars` and the default cut apply. A skill counts as loaded or unloaded from there on, and only then does a new generation of agent results begin.

Before each request the turn asks `Requests.prepare()` (`context/recovery.py`) whether it can go out. Once the server has counted a request and named a limit, a conversation that leaves too little room for the reply is compacted first. When the server refuses a request for its length, the turn compacts and sends it once more; if that is refused too, the prompt leaves the view and the turn ends. Summaries and the second request count towards `max_iterations`. What cannot be summarized for its length makes way for a note, once a count, a refusal or a reply cut off by the window has shown that there is no room for it.

Messages at the start may be shorter than any summary of them. If a count shows that a batch further on is too long even by itself, that batch makes way for a note, and the messages before it stay word for word in the checkpoint. If not, the compaction looks for a longer piece that still fits, by the counts or, without them, by what the server refuses. No note replaces messages that cannot be quoted, calls that cannot be named, or content that is neither text nor a list of parts, as a file from elsewhere may have.

A driver runs in a task of its own (`Target.stream`), so a cancelled turn ends as cancelled whatever the driver makes of it. A request counts once a driver has it. While it waits for a slot or for another attempt, only cancelling the turn's task ends the wait. Whether the reply is still wanted (`ContextRuntime.wanted`: not cancelled by the flag, same conversation, same model) is asked when the wait is over, before anything is sent. If that question itself fails, the turn does, and nothing is tried again. After each stream has closed the turn asks once more. Up to there nothing of the reply is stored, and no more of it is shown after the turn was cancelled or its conversation cleared; text that was on the screen before stays there. A reply that is still wanted then is complete and stays, whatever happens next.

`/compact` asks the model in use for the summary. It waits in the queue like a turn and can be cancelled like one. With `context(action="clear")` the model hands in its own summary, which takes effect once every call of the batch has its result. Neither touches the agents or their results.

In the TUI everything the user asks for goes through one queue (`AyderApp.request_turn`), in the order it came. Its `RequestKind` decides the two exceptions:

- `/clear` ends what runs, drops what was queued for the conversation, starts it over and drops the kept agent contexts. Queued switches and settings stay.
- A switch of the provider or model goes before queued prompts while the turn that runs waits for the model's limits and has sent nothing. That turn goes on with the new model.

Esc, Ctrl+C and Ctrl+X take back a prompt whose request is not out, because the limits or a summary come first: it stays in the conversation and leaves the view. Quitting does the same, and ends the turn before the session is saved.

The status bar shows the prompt of the last reply over the context window, as in `ctx: 15K/33K (46%)`. After a compaction, a switch or a resume the first figure is an estimate, marked `~`, until the next reply; an unknown figure is `—`. `/context` and the `context` tool's `stats` also say where the window and the room for a reply come from, how many compactions there were, and what the last summary request cost. Both show a `Reading` (`ContextRuntime.reading()`), whose figures are all of one moment.

### Context and Reply Caps

Two optional settings of an `[llm.<name>]` profile, which an agent file's header can override:

- `max_context_tokens`: the user's cap on the model's context. Ollama receives it as `num_ctx`.
- `max_output_tokens`: the cap on one reply. `[app]` may hold a default for all profiles.

Neither has a built-in value: an unset cap is left out of the request, and the provider's own limit applies. Claude's API requires a reply cap, so its driver then sends the model's reported maximum. A `num_ctx` in an old config or agent file is ignored, and so are a config's `[context_manager]` table and `[app] max_history_messages`, whatever their values.

The config wizard shows both caps as they stand in the profile. A field left blank removes only its own key, and saving a profile drops its old `num_ctx` line.

### Pluggable Tool System

ayder-cli features a **pluggable tool architecture** with dynamic auto-discovery:

**Adding a New Tool:**
1. Create `src/ayder_cli/tools/builtins/mytool_definitions.py` with `TOOL_DEFINITIONS` tuple
2. Implement the tool function in `src/ayder_cli/tools/builtins/mytool.py`
3. **Auto-discovery and validation handle the rest** — no manual registration needed

**Tool Definition Pattern:**
```python
# src/ayder_cli/tools/builtins/mytool_definitions.py
from ..definition import ToolDefinition

TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="my_tool",
        description="What it does",
        func_ref="ayder_cli.tools.builtins.mytool:my_function",
        parameters={...},
        permission="r",
        tags=("core",),           # Tag for plugin filtering
        system_prompt="",         # Optional prompt injected when tool is enabled
    ),
)
```

**Built-in Tools** (plugins and MCP servers add more at runtime; `tests/test_agents_md.py` keeps this table in step with the registry):

| Category | Tag | Tools |
|----------|-----|-------|
| **Filesystem** | `core` | `file_explorer`, `read_file`, `file_editor` |
| **Search** | `core` | `search_codebase`, `get_project_structure` |
| **Shell** | `core` | `bash` |
| **Session context** | `core` | `context` |
| **Skills** | `core` | `skill` |
| **Agents** | `agents` | `agent`, `create_agent` |
| **Notes** | `metadata` | `note` |
| **Tasks** | `metadata` | `task` |
| **Background Processes** | `background` | `background_process` |
| **Web** | `http` | `fetch_web` |
| **Environment** | `env` | `manage_environment_vars` |

[Dynamic Agents](docs/README_AGENTS.md) describes agent files and run results. `ayder agent import` reads legacy tables and writes to `~/.ayder/agents/` by default. The `--project` option writes to the project's `.ayder/agents/`. Lookup order is project, user, then session.

The main session can use `create_agent` to define an agent for this session (`r`) or save a new project file (`save=true`, `w`). Only session definitions can be replaced. Supplying `task` dispatches the agent immediately.

`agent(action="compact", name=…)` compacts the agent's kept contexts, or with `context_id` the one, as its next run would find them: with its own model, prompt, tools and limits. `AgentRegistry` reserves an idle context for that by its identity, so that no owner can run on it, destroy it or compact it meanwhile. The task ends with the main model's call, with `/clear` and with the session. `ToolRegistry.around` is what makes that call's lifetime known to the registry: the chat loop enters it in the turn's own task, which does not wait for the worker of a tool it cancels.

Each agent also has a private `report_outcome` tool to report `refused` or `error` before its final message. It is outside the main session's tool table.

**Tag System:** Tools are filtered by tags. Default enabled tags: `["core", "metadata"]`. Every main session offers `agent` and `create_agent` regardless of tags. Child agents cannot use either tool. Configure built-in tags in `tool_tags`. Use `/plugin` for installed plugins. The main-only `agentic-usage` skill follows the usual skill settings and `skill` tool visibility.

**Discovery Features:**
- Automatic detection of `*_definitions.py` files at import time
- Duplicate tool name validation
- Registry-backed input validation via `SchemaValidator`
- Tool-specific system prompts injected dynamically via `registry.get_system_prompts(tags)`

### Registry-Backed Validation

`SchemaValidator` (in `application/validation.py`) derives required-argument lists directly from `TOOL_DEFINITIONS_BY_NAME` — the same live registry the executor uses. There is **no hardcoded tool list** to keep in sync.

### Key Patterns

1. **Tool Results**: Use `ToolSuccess` and `ToolError` from `core.result`
2. **Project Context**: Always use `ProjectContext` for path operations
3. **Config**: Use `load_config()` for configuration access
4. **Console Output**: Use `console` from `ayder_cli.console` for Rich output

## Pre-Commit Checklist

```bash
# Run all checks (lint + typecheck + test)
uv run poe check-all

# Or individually:
uv run poe lint      # Must pass
uv run poe test      # Must pass
uv run poe typecheck # Review errors (pre-existing issues may exist)
```

## Quick Reference

| Task | Command |
|------|---------|
| Install dev deps | `/opt/homebrew/bin/uv pip install -e ".[dev]"` |
| Run tests | `uv run poe test` |
| Run tests (fast) | `uv run poe test-fast` |
| Run tests (coverage) | `uv run poe test-cov` |
| Lint | `uv run poe lint` |
| Lint & fix | `uv run poe lint-fix` |
| Type check | `uv run poe typecheck` |
| All checks | `uv run poe check-all` |
| Clean caches | `uv run poe clean` |

---

**Remember**: When in doubt, run `uv run poe check-all`.

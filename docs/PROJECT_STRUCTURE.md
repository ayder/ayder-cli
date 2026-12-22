# Project Structure & Architecture

This document provides detailed architecture notes for the ayder-cli project.

**For general coding standards and workflows, see [AGENTS.md](../AGENTS.md).**

---

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [Entry Points](#entry-points)
3. [Module Map](#module-map)
4. [TUI Architecture](#tui-architecture)
5. [Import Paths](#import-paths)
6. [Code Analysis Summaries](#code-analysis-summaries)
7. [Convergence History](#convergence-history)

---

## Architecture Overview

ayder-cli is an AI agent chat client with a modular, layered architecture:

```
┌─────────────────────────────────────────────────────────────────┐
│                         Entry Points                             │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────────┐  │
│  │   cli.py     │  │  __main__.py │  │   pyproject.toml     │  │
│  │  (argparse)  │  │  (python -m) │  │    (ayder script)    │  │
│  └──────┬───────┘  └──────┬───────┘  └──────────┬───────────┘  │
└─────────┼─────────────────┼─────────────────────┼──────────────┘
          │                 │                     │
          └─────────────────┴─────────────────────┘
                            │
                            ▼
┌─────────────────────────────────────────────────────────────────┐
│                    Application Layer                            │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │                  TUI Mode (Default)                       │  │
│  │  tui/app.py (AyderApp) → loops/chat_loop.py (ChatLoop)    │  │
│  │  AppCallbacks implements ChatCallbacks protocol           │  │
│  └───────────────────────────────────────────────────────────┘  │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │                   CLI Mode                                │  │
│  │  cli_runner.py → loops/chat_loop.py (ChatLoop)            │  │
│  │  CliCallbacks (cli_callbacks.py) implements ChatCallbacks │  │
│  └───────────────────────────────────────────────────────────┘  │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │            Shared Application Modules                     │  │
│  │  application/execution_policy.py   (ExecutionPolicy)      │  │
│  │  application/validation.py         (ValidationAuthority)  │  │
│  │  application/runtime_factory.py    (create_runtime())     │  │
│  │  application/context_runtime.py    (ContextRuntime)       │  │
│  │  loops/chat_loop.py                (ChatLoop)             │  │
│  └───────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌────────────────────────────────────────────────────────────────┐
│                  Service / Provider Layer                      │
│  services/interactions.py  (InteractionSink protocol)          │
│  process_manager.py        (ProcessManager — background procs) │
│  providers/base.py         (AIProvider, NormalizedStreamChunk) │
│  providers/orchestrator.py (driver → provider factory)         │
│  providers/impl/<driver>.py (ollama, openai, claude, gemini,   │
│                              deepseek, qwen, glm)              │
└────────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌────────────────────────────────────────────────────────────────┐
│                      Core Layer                                │
│  core/config.py              (Pydantic Config)                 │
│  core/context.py             (ProjectContext, sandboxing)      │
│  core/result.py              (ToolSuccess, ToolError)          │
│  core/skills.py              (skill discovery, delivery)       │
│  core/tool_results.py        (cut of a long tool result)       │
├────────────────────────────────────────────────────────────────┤
│  context/conversation.py     (Conversation, Snapshot)          │
│  context/budget.py           (Budget: size, limits, room)      │
│  context/compaction.py       (Compactor: summary, checkpoint)  │
│  context/recovery.py         (Requests: check, one recovery)   │
│  context/settlement.py       (results and skills that fit)     │
│  context/facts.py            (Usage, Limits, ContextOverflow)  │
└────────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌────────────────────────────────────────────────────────────────┐
│                     Tools Layer                                │
│  tools/definition.py  (ToolDefinition + auto-discovery)        │
│  tools/registry.py    (ToolRegistry + middleware + DI)         │
│  tools/execution.py / normalization.py / hooks.py              │
│  tools/schemas.py     (generated OpenAI schemas)               │
│  tools/plugin_*.py    (external plugin system)                 │
│  tools/builtins/<domain>.py + <domain>_definitions.py          │
└────────────────────────────────────────────────────────────────┘
```

### Key Architectural Principles

1. **Layered Architecture**: Clear separation between entry → app → service → core → tools
2. **Protocol-Based**: `ChatCallbacks` protocol decouples the chat loop from UI concerns; `InteractionSink` decouples LLM providers from UI for debug events
3. **Single Composition Root**: `application/runtime_factory.create_runtime()` assembles all dependencies — no duplicated wiring between CLI and TUI
4. **Single loop.** CLI, TUI and background agents use `ChatLoop` in `loops/chat_loop.py`. Each agent has its own loop and iteration budget. The file's `max_iterations` limits model calls per run, with zero or omission allowing unlimited calls.
5. **Single Execution Path**: `ExecutionPolicy.execute_with_registry()` is the sole tool execution entry point; validation → permission → execute, no inline policy in loop code
6. **Single Validation Path**: `ValidationAuthority → SchemaValidator` is the only validation stage; schema derived from live `TOOL_DEFINITIONS` registry (no hardcoded lists)
7. **Sandboxed Paths**: All file operations go through `ProjectContext` for security (project, session scratch and user-added directories for eligible tools). Only a path outside the sandbox (`PathOutsideSandboxError`) is reported as a security error; other bad input, such as a binary file or a non-numeric line number, is a validation error
8. **Single Execution Engine**: Both TUI and CLI drive `ChatLoop.run()` through the `ChatCallbacks` protocol (`AppCallbacks` and `CliCallbacks` respectively); CLI runs it via `asyncio.run`

---

## Entry Points

### 1. Console Script (Production)
```bash
ayder [args]
```
**Defined in**: `pyproject.toml`
```toml
[project.scripts]
ayder = "ayder_cli.cli:main"
```

### 2. Module Execution
```bash
python3 -m ayder_cli [args]
```
**File**: `src/ayder_cli/__main__.py`
```python
from ayder_cli.cli import main
main()
```

### 3. Direct Python
```bash
python3 src/ayder_cli/cli.py [args]
```

### Entry Point Flow

```
cli.py:main()
    ├── agent list / import → AgentCatalog / import_agents
    ├── --resume → load_session() → run_tui()
    ├── --tasks → TaskRunner.list_tasks()
    ├── --implement → TaskRunner.implement_task()
    ├── --implement-all → TaskRunner.implement_all()
    ├── --file/--stdin/command → run_command() (one-shot mode)
    └── (no args) → run_tui() (default TUI mode)
```

---

## Module Map

### Core Modules (Always Loaded)

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `core/config.py` | Configuration management | `Config`, `load_config()`, `load_config_for_provider()` |
| `core/config_migration.py` | TOML config migration helpers | migration routines for schema changes |
| `core/config_editor.py` | Comment-preserving edits of `[llm.<name>]` profiles (tomlkit) for the config wizard | `load_document()`, `save_document()`, `upsert_profile()`, `delete_profile()`, `set_default()`, `validate()`, `check_buildable()`, `PRESETS` |
| `core/context.py` | Project sandboxing | `ProjectContext` |
| `core/result.py` | Tool result types | `ToolSuccess`, `ToolError` |
| `core/skills.py` | Skill discovery (built-in, user, project and plugin skills), delivery, built-in sync and the session filter | `SkillInfo`, `SkillScope`, `LoadedPlugin`, `discover_all()`, `plugin_skills()`, `plugin_available()`, `render_skill_block()`, `conversation_of()`, `builtin_skills_root()`, `build_scope()`, `format_catalog()` |
| `core/session.py` | TUI conversation with its checkpoint and last count (schema version 2; version 1 still loads), provider, grants, added directories, session agents and preserved contexts | `save_session()`, `load_session()` |
| `skills/<name>/SKILL.md` | Packaged `development-workflow` and `agentic-usage` skills (data only, shipped in the wheel); synced to `~/.ayder/builtin/skills` when `~/.ayder/builtin/STAMP` (version + SHA-256) differs | - |
| `core/tool_results.py` | The cut of a tool result while the model's window is not known | `truncate_tool_result()`, `DEFAULT_TOOL_RESULT_MAX_CHARS` |
| `console.py` | Rich console singleton | `console` |
| `log.py` | Channel-scoped loguru facade; leaf module so `logging_config.py` and `core/config.py` can both depend on it | `get_logger()`, `LOG_LEVELS`, `CHANNELS`, `level_no()`, `flush()` |
| `logging_config.py` | Logger setup (loguru + stdlib bridge) | `setup_logging()`, `LoggingSettings` |
| `version.py` | Package version constant | `__version__` |

### Root-Level Application Modules

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `cli.py` | Entry point, argument parsing | `main()`, `create_parser()` |
| `cli_runner.py` | Command execution | `CommandRunner`, `TaskRunner`, `run_command()` |
| `cli_callbacks.py` | `ChatCallbacks` adapter for one-shot CLI mode | `CliCallbacks` |
| `ui.py` | The line that says what a tool call will do, for the confirmation dialog | `describe_tool_action()` |
| `__main__.py` | `python -m ayder_cli` entry | delegates to `cli.main()` |

### Context Modules (`context/`)

The package imports nothing from the rest of ayder. It knows no provider, no UI and no
message format of a skill; its callers hand those in.

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `context/facts.py` | What a server reports about a request and a model; "not reported" is `None` | `Usage`, `Limits`, `Stop`, `ContextOverflow` |
| `context/conversation.py` | Every message since the conversation began, and the view of them the model is sent: system prompt, checkpoint, the messages after it | `Conversation`, `Snapshot`, `Checkpoint`, `Measurement` |
| `context/budget.py` | The size of the next request from the server's own counts, the limits, the room for a reply, and whether to compact | `Budget`, `Caps`, `Reading`, `Trigger` |
| `context/compaction.py` | A compaction: the model in use writes a summary, and a checkpoint takes the place of the messages before it | `Compactor`, `Compaction`, `Summary`, `Status` |
| `context/recovery.py` | One request from the check before it to the last word on a refusal for its length | `Requests`, `Verdict`, `Next` |
| `context/settlement.py` | Which results of a batch and which skills fit in what is left | `settle()`, `load_refusal()`, `drop_unfitting()`, `ToolResult` |

The rules are described in [AGENTS.md](../AGENTS.md), "Conversation" and "Context and
Reply Caps".

### Agent System Modules (`agents/`)

| Module | Purpose |
|--------|---------|
| `agents/definition.py` | `AgentDefinition` parses Markdown files and validates role settings and tool patterns |
| `agents/catalog.py` | `AgentCatalog` resolves project, user and session definitions, including broken files and missing owners |
| `agents/importer.py` | `import_agents` converts legacy tables on explicit CLI request |
| `agents/contexts.py` | `AgentContext` stores a conversation with its checkpoint, owners and scratch location. `LiveContext` adds the lock and checkout |
| `agents/registry.py` | `AgentRegistry` admits runs on the event loop, queues work, owns branch claims and settles results |
| `agents/run.py` | `AgentRun` tracks one dispatch, denied operations, assignment and unread result |
| `agents/runner.py` | `AgentRunner` builds an isolated runtime and runs one `ChatLoop`, or compacts an idle context |
| `agents/callbacks.py` | `AgentCallbacks` forwards progress, tool events and token usage to the TUI |
| `agents/worktree.py` | Checks Git branches, manages checkouts and measures changes |
| `agents/tool.py` | Binds the main `agent` and `create_agent` handlers and the private child `report_outcome` handler |

**Dispatch and collection**

1. CLI and TUI pass a session preparation callback to `create_runtime`. It binds both main tools before skill selection and prompt freezing. The TUI restores session definitions and kept contexts here.
2. A model call or `/agent <name> <task>` reaches `AgentRegistry.create_run`. Admission resolves the current role and assigns a run ID. A shared conversation serializes its calls.
3. `create_agent_runtime` selects the profile and freezes the permitted child inventory. The runner supplies the current role and any kept history to its loop.
4. The registry stores the final response and outcome. The main model reads it through `agent(action="read_result", run_id=...)`. The TUI can remind it of unread results.

See [Dynamic Agents](README_AGENTS.md) for the file format and lifecycle.

### Shared Application Modules (`application/`)

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `application/execution_policy.py` | Shared tool permission + execution policy | `ExecutionPolicy`, `PermissionDeniedError`, `ToolRequest`, `ConfirmationRequirement` |
| `application/validation.py` | Single validation path (schema only) | `ValidationAuthority`, `SchemaValidator`, `ToolRequest` |
| `application/runtime_factory.py` | Single composition root | `create_runtime()`, `create_agent_runtime()`, `RuntimeComponents` |
| `application/context_runtime.py` | The context engine in a running session: the request sizes and summaries of the driver in use, its limits, and the notices of a compaction | `ContextRuntime`, `Target`, `Allowance` |
| `application/message_contract.py` | LLM message format contracts | DTOs for message interchange |

### Loop Module (`loops/`)

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `loops/chat_loop.py` | Async agent chat loop — LLM + tool execution driver | `ChatLoop`, `ChatCallbacks` (Protocol), `ChatLoopConfig` |

> Note: earlier refactors split out `loops/base.py` (`AgentLoopBase`) and `loops/config.py` (`LoopConfig`); both were merged back into `loops/chat_loop.py`. `ChatLoopConfig` now lives at the top of `chat_loop.py`, and iteration/tool-routing helpers are private methods on `ChatLoop`.

### TUI Modules (Textual-based)

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `tui/app.py` | Main TUI application | `AyderApp`, `AppCallbacks` |
| `tui/adapter.py` | Adapter glue between `AyderApp` and `ChatLoop` | callback wiring helpers |
| `tui/commands.py` | Slash command handlers | `COMMAND_MAP`, `handle_*()`, `open_config_wizard()` |
| `tui/config_wizard.py` | Config wizard (`/config`, first run) | `ConfigWizardScreen`, `ProviderTypeScreen`, `ModelPickerScreen`, `ProfileFormScreen`, `ConfirmDeleteScreen` |
| `tui/widgets.py` | Custom widgets | `ChatView` (with `ThinkingItem`, `ToolBox`, `AgentBox`), `ActivityBar`, `CLIInputBar`, `StatusBar` |
| `tui/screens.py` | Modal screens | `AnswerOnceScreen` (base: dismisses with the first answer only), `AgentListScreen`, `CLIConfirmScreen`, `CLIHelpScreen`, `CLIMultiSelectScreen`, `CLIPermissionScreen`, `CLISelectScreen`, `EvrenTermsScreen`, `TaskEditScreen` |
| `tui/parser.py` | TUI-specific parsing | `content_processor()` |
| `tui/helpers.py` | UI helpers | `create_tui_banner()` |
| `tui/keybindings.py` | Keybinding declarations | `BINDINGS` |
| `tui/theme_manager.py` | Theme/CSS management | `get_theme_css()` |
| `tui/types.py` | Shared TUI enums/dataclasses | `MessageType`, `ConfirmResult` |

### Service Modules

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `services/interactions.py` | LLM debug event protocol | `InteractionSink` |

### Provider Modules (`providers/`)

All LLM provider implementations live here. Previously some sat under `services/`; the `services/llm.py` module was retired in favor of per-provider modules.

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `providers/__init__.py` | Re-exports | `AIProvider`, `NormalizedStreamChunk`, `ToolCallDef`, `provider_orchestrator` |
| `providers/base.py` | Provider protocol + shared DTOs | `AIProvider`, `NormalizedStreamChunk`, `ToolCallDef`, `_ToolCall`, `_FunctionCall` |
| `providers/orchestrator.py` | Driver-keyed provider factory | `ProviderOrchestrator`, `provider_orchestrator` |
| `providers/retry.py` | Retry wrapper: backoff with jitter, mid-stream recovery, the server's `Retry-After`, the stall timeout (`request_timeout_seconds`, which also bounds one whole lookup of the model's limits; when it runs out they stay unknown, without a retry) and a slot per attempt from the profile's pool | `RetryingProvider`, `RetryConfig`, `ProviderStallTimeout`, `classify_error` |
| `providers/facts_session.py` | One session's limits lookups, ordered so that a late answer never replaces a newer one, and its last reply's facts | `FactsSession`, `FactsSnapshot` |
| `providers/request_slots.py` | Per-profile pools of request slots shared by the main chat and its agents (`max_concurrent_requests`) | `RequestSlots`, `slots_for` |
| `providers/evren.py` | evren gateway: terms-of-use acceptance (used by `/model`), concurrency refusals (read by the request pool) and the quota (`/quota`) | `EVREN_HOST`, `EvrenTerms`, `is_evren_url`, `is_evren_terms_error`, `fetch_terms`, `accept_terms`, `concurrency_limit_from`, `fetch_quota`, `format_quota` |
| `providers/impl/ollama.py` | Native Ollama provider (ollama SDK) | `OllamaProvider` |
| `providers/impl/ollama_inspector.py` | Ollama model introspection | `OllamaInspector`, `ModelInfo` |
| `providers/impl/openai.py` | OpenAI / OpenAI-compatible backend | `OpenAIProvider` |
| `providers/impl/claude.py` | Anthropic Claude backend | `ClaudeProvider` |
| `providers/impl/gemini.py` | Google Gemini backend | `GeminiProvider` |
| `providers/impl/deepseek.py` | DeepSeek backend | `DeepseekProvider` |
| `providers/impl/qwen.py` | Qwen backend | `QwenProvider` |
| `providers/impl/glm.py` | GLM backend | `GLMProvider` |

#### `providers/impl/ollama_drivers/` — Per-family Ollama chat drivers

Each driver owns one model family's prompt template, parser, and detection.
Adding a new family is one file plus its paired test in
`tests/providers/ollama_drivers/test_<family>.py`. No edits to existing
drivers, the registry, or `OllamaProvider` are required.

| File | Purpose |
|------|---------|
| `base.py` | `ChatDriver` ABC, `DriverMode` enum |
| `matrix.py` | `RESOLUTION_MATRIX` data table with add/remove rules in the module docstring |
| `registry.py` | `DriverRegistry` with auto-discovery and matrix-first resolution |
| `_errors.py` | `OllamaServerToolBug` and `classify_ollama_error` |
| `generic_native.py` | Trusts Ollama's native `tools=[...]` extraction |
| `generic_xml.py` | Universal `IN_CONTENT` XML fallback |
| `qwen3.py` | qwen2/qwen3 trained format |
| `deepseek.py` | deepseek-r1/v3/coder `<function_calls><invoke>` format |
| `minimax.py` | MiniMax-M1 namespaced `<minimax:tool_call>` format |

### Tool Modules

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `tools/definition.py` | Tool definitions + auto-discovery | `ToolDefinition`, `TOOL_DEFINITIONS`, `TOOL_DEFINITIONS_BY_NAME`, `_discover_definitions()` |
| `tools/registry.py` | Tool registry with middleware + DI | `ToolRegistry`, `create_default_registry()` |
| `tools/execution.py` | Low-level tool execution primitives | argument normalization + invocation |
| `tools/normalization.py` | Parameter aliasing + path resolution | normalization helpers shared by registry |
| `tools/hooks.py` | Pre/post execution callback scaffolding | hook registration + invocation |
| `tools/schemas.py` | Generated OpenAI schemas | `tools_schema`, `TOOL_PERMISSIONS` |
| `tools/plugin_api.py` | Public plugin entry-point contract | Plugin protocol |
| `tools/plugin_manager.py` | Plugin discovery + lifecycle; records loaded global plugins and rejects skill-name clashes | `discover_global_plugins()`, `global_plugins()`, `skill_clash()`, `loaded_plugin()`, `load_plugin_definitions()`, `install_plugin()`, `resolve_plugin_source()` (official names, `name@ref`) |
| `tools/plugin_updates.py` | Startup check for newer versions of installed plugins at their sources (local folder, or GitHub at the recorded ref, else the default branch), cached 24 h | `check_plugin_updates()`, `update_message()`, `PluginUpdate`, `raw_plugin_toml_url()` |
| `tools/plugin_github.py` | GitHub-sourced plugin fetcher; resolves the ref in a `/tree/<ref>/` URL and downloads at one commit | `parse_github_url()`, `download_plugin()`, `ResolvedPlugin` |
| `tools/builtins/filesystem.py` | File system tool impls | `file_explorer()`, `read_file()`, `file_editor()` |
| `tools/builtins/search.py` | Search tool impls | `search_codebase()`, `get_project_structure()` |
| `tools/builtins/shell.py` | Shell execution impl: own session, closed stdin, prompts/pagers off (`GIT_TERMINAL_PROMPT=0`, `PAGER`/`GIT_PAGER=cat`; `environment` overrides), process-group kill on timeout with partial output, per-stream output bounds | `bash()` |
| `tools/builtins/context.py` | Session context snapshots | `context` |
| `tools/builtins/note_tool.py` | `note` tool (`action`: create / read / update / list / delete) | `note()` |
| `tools/builtins/notes.py` | Note file helpers used by the `note` tool | `write_note_file()`, `read_note_file()`, `update_note_file()`, `list_note_ids()`, `delete_note_file()` |
| `tools/builtins/task_tool.py` | `task` tool (`action`: create / list / show / status / update_status / update / update_dependencies) | `task()` |
| `tools/builtins/tasks.py` | Task file helpers used by the `task` tool and `TaskRunner` | `create_task()`, `list_tasks()`, `show_task()`, `resolve_task_path()` |
| `tools/builtins/skill.py` | Skill tool impl | `skill()`, `discover_skills()` |
| `tools/builtins/web.py` | HTTP fetch tool using `curl_cffi` with Chrome impersonation and HTML text extraction; per-agent or session cookie jars (`WebState`, injected as `web_state`); `save_to` and over-cap bodies saved to scratch | `fetch_web()`, `WebState`, `CookieJar` |
| `tools/builtins/utils_tools.py` | Misc utility tools | `manage_environment_vars()` |
| `tools/builtins/*_definitions.py` | Per-domain tool definitions (10 files) | `TOOL_DEFINITIONS` tuples auto-discovered at import |

### Feature Modules

| Module | Purpose | Key Classes/Functions |
|--------|---------|----------------------|
| `process_manager.py` | Background processes (closed stdin; `stop` and exit cleanup kill the whole process group, also after the leader exited) | `ProcessManager`, `background_process()` |
| `prompts.py` | System prompts | `SYSTEM_PROMPT`, `PLANNING_PROMPT_TEMPLATE`, `get_system_prompt()` |
| `parser.py` | XML tool-call parsing | `parse_custom_tool_calls()` |

### Theme Modules

| Module | Purpose |
|--------|---------|
| `themes/__init__.py` | Theme registry |
| `themes/claude.py` | Claude theme CSS (default, RGB) |
| `themes/ayder.py` | ayder tokenised layout + ANSI/RGB palettes; `[ui] palette` overlay (terminal passthrough by default) |

---

## TUI Architecture

### Component Hierarchy

```
AyderApp (Textual App)
├── CSS (from theme_manager.py)
├── Compose:
│   ├── Banner (Static)
│   ├── ChatView (custom widget) ← Messages displayed here, and the thinking, tool and agent items in order (ThinkingItem: a bordered box that grows to 8 tail rows; ToolBox and AgentBox: one line until Ctrl+O / Ctrl+G expand them to the full output); assistant replies are AssistantReply widgets (Textual Markdown, selectable with the mouse, streamed through Markdown.append; code-block colours follow the Textual theme, `[ui] palette`)
│   ├── ActivityBar (custom widget) ← Status indicators
│   ├── CLIInputBar (custom widget) ← User input
│   └── StatusBar (custom widget) ← Working directory (~ for home, shortened from the left), model, effort, mode, context usage, files
│
├── Screens (Modal):
│   ├── CLIConfirmScreen ← Tool confirmation with diff
│   ├── CLISelectScreen ← Model/task selection
│   ├── CLIPermissionScreen ← Permission toggles
│   └── TaskEditScreen ← In-app task editor
│
└── Workers:
    └── _process_message_worker() ← Runs ChatLoop.run()
```

### TUI Data Flow

```
User Input → CLIInputBar
                │
                ▼
         AyderApp._handle_command() ──→ COMMAND_MAP[cmd]
                │                              │
                │ (regular message)            │ (slash command)
                ▼                              ▼
         AyderApp._process_message()    handle_*(app, args, chat_view)
                │
                ▼
         ChatLoop.run()                 (loops/chat_loop.py)
                │
                ├── LLM Call ──→ providers/impl/<driver>.py
                │
                ├── Tool Parse ──→ parser.py
                │
                └── Tool Exec ──→ ExecutionPolicy.execute_with_registry()
                        │
                        ▼
                ToolRegistry.execute()  (validate → permission → execute)
                        │
                        ▼
                tools/builtins/<domain>.py (actual tool)
```

### ChatCallbacks Protocol

The `ChatCallbacks` protocol lives in `loops/chat_loop.py` and decouples `ChatLoop` from all UI concerns:

```python
@runtime_checkable
class ChatCallbacks(Protocol):
    def on_thinking_start(self) -> None: ...
    def on_thinking_stop(self) -> None: ...
    def on_assistant_content(self, text: str) -> None: ...
    def on_thinking_content(self, text: str) -> None: ...
    def on_token_usage(self, total_tokens: int) -> None: ...
    def on_tool_start(self, call_id: str, name: str, arguments: dict) -> None: ...
    def on_tool_complete(self, call_id: str, result: str) -> None: ...
    def on_tools_cleanup(self) -> None: ...
    def on_system_message(self, text: str) -> None: ...
    async def request_confirmation(self, name: str, arguments: dict) -> object | None: ...
    def is_cancelled(self) -> bool: ...
```

Implementations:
- **`AppCallbacks`** (in `tui/app.py`) updates Textual widgets.
- **`CliCallbacks`** (in `cli_callbacks.py`) prints to the Rich console for one-shot CLI mode.

Because the protocol is `@runtime_checkable`, `isinstance(cb, ChatCallbacks)` verifies any adapter at construction time.

### Command Dispatch

Commands are defined in `tui/commands.py` and registered in `COMMAND_MAP`:

```python
COMMAND_MAP: dict[str, Callable] = {
    "/help": handle_help,
    "/model": handle_model,
    "/tasks": handle_tasks,
    "/implement": handle_implement,
    "/compact": handle_compact,
    # ... etc
}
```

Each handler receives `(app: AyderApp, args: str, chat_view: ChatView)`.

---

## Import Paths

### Standard Import Patterns

```python
# Core imports
from ayder_cli.core.config import load_config, Config
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolSuccess, ToolError

# Context engine (imports nothing from the rest of ayder)
from ayder_cli.context.budget import Budget, Caps
from ayder_cli.context.conversation import Conversation

# Console + logging
from ayder_cli.console import console
from ayder_cli.logging_config import setup_logging

# Services + providers
from ayder_cli.services.interactions import InteractionSink
from ayder_cli.providers import AIProvider, provider_orchestrator

# Loop
from ayder_cli.loops.chat_loop import ChatLoop, ChatCallbacks, ChatLoopConfig

# Application layer
from ayder_cli.application.runtime_factory import create_runtime, RuntimeComponents
from ayder_cli.application.execution_policy import ExecutionPolicy, ToolRequest

# Tools
from ayder_cli.tools.registry import ToolRegistry, create_default_registry
from ayder_cli.tools.schemas import tools_schema, TOOL_PERMISSIONS
from ayder_cli.tools.definition import TOOL_DEFINITIONS, TOOL_DEFINITIONS_BY_NAME
from ayder_cli.tools.builtins.filesystem import read_file, file_editor

# TUI
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.commands import COMMAND_MAP
from ayder_cli.tui.widgets import ChatView, CLIInputBar
from ayder_cli.tui.screens import CLIConfirmScreen
```

### Import Order Convention

```python
# 1. Standard library
import json
import sys
from pathlib import Path

# 2. Third-party
import openai
from rich.panel import Panel
from textual.app import App

# 3. Local (ayder_cli)
from ayder_cli.core.config import Config
from ayder_cli.tools.registry import ToolRegistry
```

### Circular Import Avoidance

Use `TYPE_CHECKING` for type-only imports:

```python
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ayder_cli.core.context import ProjectContext
```

### Protocol-Based Imports

The TUI uses protocols to avoid circular imports:

```python
# loops/chat_loop.py
from typing import Protocol, runtime_checkable

@runtime_checkable
class ChatCallbacks(Protocol):
    ...

# tui/app.py
class AppCallbacks:
    """Implements ChatCallbacks for the Textual TUI."""
    ...

# cli_callbacks.py
class CliCallbacks:
    """Implements ChatCallbacks for one-shot CLI mode."""
    ...
```

---

## Common Patterns

### Building Services

```python
from ayder_cli.application.runtime_factory import create_runtime

# CLI and TUI supply their own prepare_session callback.
runtime = create_runtime(prepare_session=prepare_session)
schemas = runtime.tool_registry.get_schemas(runtime.tool_tags)
```

### Path Security Pattern

```python
# All file operations MUST use ProjectContext
project_ctx = ProjectContext(".")
file_path = project_ctx.validate_path("src/main.py")  # Sanitizes path
```

### Tool Registration

```python
# Tools are auto-registered via create_default_registry()
registry = create_default_registry(project_ctx, process_manager)
registry.execute("read_file", {"file_path": "main.py"})
```

---

## File Organization Tips

1. **New Tools**: Create `tools/builtins/<domain>_definitions.py` with a `TOOL_DEFINITIONS` tuple + implement in `tools/builtins/<domain>.py`. Auto-discovery handles the rest — no edits to `definition.py` needed.
2. **New Application-Layer Shared Logic**: Add to `application/` and import from `loops/chat_loop.py`.
3. **New TUI Commands**: Add to `tui/commands.py`, add to `COMMAND_MAP`.
4. **New Widgets**: Add to `tui/widgets.py`, import in `tui/app.py`.
5. **New Screens**: Add to `tui/screens.py`, push via `app.push_screen()`. A screen that answers from a key or message handler (`on_key`, `OptionList.OptionSelected`, `Input.Submitted`) derives from `AnswerOnceScreen` and answers with `self._answer(...)`: two keys queued together reach the handler before the pop, and a second `dismiss` raises ScreenStackError or pops the screen underneath.
6. **New Themes**: Add to `themes/<name>.py`, import in `themes/__init__.py`.

---

## Code Analysis Summaries

### CLI Entry Point Summary (src/ayder_cli/cli.py)

The main CLI entry point handles argument parsing and delegates to different execution modes:
- **Task-related operations**: --tasks, --implement, --implement-all
- **Input methods**: --file, --stdin, or positional command argument
- **Permission system**: -r (read), -w (write), -x (execute) flags
- **Default behavior**: Launches TUI mode when no arguments provided
- **One-shot mode**: Executes single commands when provided

The CLI builds granted permissions, resolves iterations count, and routes to appropriate handlers based on arguments.

### Default TUI Implementation Summary (src/ayder_cli/tui/__init__.py)

The TUI module provides a clean, terminal-like interface with:
- Simple text output with prefixes
- Minimal borders and chrome design
- Slash command auto-completion
- Status bar with contextual information, starting with the working directory (home shown as `~`; a long path is shortened from the left to at most a third of the bar, never below `…/<last component>`, regardless of the other items, which may overflow the bar's right edge). `ctx:` is the last reply's prompt as the server counted it, over the context window; `~` marks an estimate, as after a compaction, a switch or a resume, and `—` a figure that is not known, as after a start or `/clear`
- Keyboard-first operation, with mouse support enabled

It exposes key components like AyderApp, widgets (ChatView, CLIInputBar), and screens (CLIConfirmScreen) for building the terminal interface.

### TUI Application File Summary (src/ayder_cli/tui/app.py)

AyderApp is the main Textual application implementing a chat-style interface:
- **Layout**: ChatView (messages plus the thinking, tool and agent items, so the chat never shrinks while a turn runs), ActivityBar, CLIInputBar, StatusBar. The app runs full-screen (`app.run(inline=False)`).
- **Keybindings**: Ctrl+Q (quit), Ctrl+C (copy the mouse selection, else cancel), Ctrl+X (cancel), Esc (clear the selection, else cancel a compaction or a turn that waits for the model's limits), Ctrl+L (redraw the screen; `/clear` starts the conversation over), Ctrl+O (expand tool and agent items), Ctrl+T (expand thinking), Ctrl+G (expand agent items)
- **Stray output**: `run_tui` always captures fds 1 and 2 into `<log dir>/stderr.log` and gives Textual a private dup of the terminal (`_StderrCapture`), restored before the exit path; a stdio MCP server's stderr goes to `<log dir>/mcp-<server>.log`. A crash leaves a one-line notice pointing at `stderr.log`.
- **Features**:
  - Async processing with worker threads
  - Tool confirmation with diff previews
  - Activity animations and status updates
  - Safe mode with middleware checks
- **Architecture**: Uses `AppCallbacks` to implement the `ChatCallbacks` protocol, decoupling business logic from UI

The application manages:
- LLM provider setup and configuration
- Tool registry initialization with middleware
- System prompt construction (base prompt + environment section + tool prompts + skill catalog; no project tree). The environment section (`prompts.build_environment_prompt`) gives the absolute working directory and the session start date and time (ISO 8601, local time with UTC offset). It also tells the model that replies render as Markdown (paragraphs separated by a blank line, no fixed-width wrapping). It is built once per session and reused on `/model` rebuilds. A resumed session (`--resume`) restores the provider it last used (the session file stores it; a provider no longer configured falls back to the default with a warning) and its `--system-prompt` text, keeps its history, and rebuilds the system prompt for the current session, so the scratch directory, start time, tool prompts and skill catalog are current. `/model` rebuilds keep both agent tools.
- Process manager for background operations

### Chat Loop Summary (src/ayder_cli/loops/chat_loop.py)

`ChatLoop.run()` drives one turn in the CLI, TUI or a background agent.

- Repeats model calls and tool execution until the turn settles
- Handles native tool calls and parsed XML or JSON calls
- Tracks the turn's final text, errors and cancellations through `TurnOutcome`
- Communicates with UI exclusively through the `ChatCallbacks` protocol; no Textual imports
- Extracts and emits `<think>` blocks separately from display content
- Asks `Requests.prepare()` (`context/recovery.py`) before each request, which compacts the conversation first when it leaves too little room for the reply, and records what the server counted after it. A refusal for the request's length is answered with one compaction and one more request. The results of a batch go into the conversation together (`context/settlement.py`), and no message changes afterwards, so the prompt prefix stays the same

Key features:
- Tool calls run in emission order. Consecutive calls that are parallel-safe (`ToolDefinition.parallel_safe`, default False) and auto-approved run concurrently (`asyncio.as_completed`). Every other call runs alone, after confirmation if required. Once the user answers a confirmation with instructions, no later call in the batch runs. MCP tools default to parallel-safe; `.ayder/mcp.json` `"parallel"` and the tools' annotations override that
- Confirmation gate applies to **both** OpenAI-format and XML/JSON custom tool calls
- `ExecutionPolicy.execute_with_registry()` is the single execution entry (object check → `canonicalize_arguments()` → validate → permission → execute). Canonicalization applies aliases and `"123"`/`"true"`/`"false"` coercion; the loop's required-argument gate uses the same function
- Argument integrity: `_ParsedCall` (through `_parse_arguments()`) reports `ok`, `repaired` or `invalid`. Non-object arguments never run. Arguments repaired after being cut off (output token limit) run only for tools registered explicitly as `r`; other tools get an error asking the model to resend in smaller calls
- Cancellation: each batch owns a `_ToolBatch`. Workers refuse to start once the batch is cancelled and record their own result and `tool_call` event. When a batch ends early (Ctrl+C or a raising callback), a `finally` appends exactly one tool message per unanswered call: its result, an "interrupted, may have partially applied" notice, or a "cancelled before it ran" notice. Running workers are not awaited, so Ctrl+C returns at once
- Token usage tracking and iteration limiting
- The loop exposes the turn outcome to the caller. Agent result collection uses ordinary tool calls.
- Graceful cancellation via `is_cancelled()`

### Tool Registry Summary (src/ayder_cli/tools/registry.py)

The tool registry provides a comprehensive tool execution system:
- **Registration**: Auto-discovers tools from TOOL_DEFINITIONS via func_ref
- **Middleware system**: Pre-execution checks (e.g., safe mode blocking)
- **Callbacks**: Pre/Post execution hooks for monitoring
- **Normalization**: Parameter aliasing, path resolution, type coercion
- **Validation**: Schema-based argument validation

Execution pipeline:
1. Argument normalization (aliases, paths, types)
2. Schema validation
3. Middleware checks (permissions, safe mode)
4. Dependency injection (project_ctx, process_manager)
5. Tool function execution with timing
6. Callback notifications

Supports both synchronous tool execution and integrated with asyncio for TUI.

### Tool Definitions Summary (src/ayder_cli/tools/definition.py)

Schema-driven tool definitions with auto-discovery:
- **Auto-discovery**: `_discover_definitions()` scans all `*_definitions.py` files in `tools/builtins/` at import time — no manual registration
- **Duplicate detection**: Tracks `(definition, source_module)` pairs; raises `ValueError` with accurate module names if a tool name appears twice
- **Required-tool validation**: Raises `ImportError` if core tools (`file_explorer`, `read_file`, `file_editor`, `bash`) are absent
- **Permissions**: `"r"` (read), `"w"` (write), `"x"` (execute), `"http"` (network)
- **Safety flags**: `safe_mode_blocked`, `is_terminal` per definition
- **Scheduling**: `parallel_safe` per definition: a bool, or a predicate over the call's arguments (`parallel_safe_when("action", ...)`); unknown tools are never parallel-safe
- **Path parameters**: Names listed in `path_parameters` are automatically resolved via `ProjectContext`
- **Aliases**: `parameter_aliases` tuples for common name normalisation
- **Schema generation**: `to_openai_schema()` returns the OpenAI function-calling dict
- **Plugin loading**: `tools/plugin_manager.py` can augment `TOOL_DEFINITIONS` at runtime from local or GitHub-sourced plugins

13 built-in tools across 10 definition files:
- Filesystem (3): `file_explorer`, `read_file`, `file_editor`
- Search (2): `search_codebase`, `get_project_structure`
- Shell (1): `bash`
- Context (1): `context` (action=save|load|list|stats|clear)
- Notes (1): `note` (action=create|read|update|list|delete)
- Background Process (1): `background_process` (action=start|logs|stop|list|info)
- Tasks (1): `task` (action=create|list|show|status|update_status|update|update_dependencies)
- Skills (1): `skill` (action=list|load|read|unload)
- Environment (1): `manage_environment_vars`
- Web (1): `fetch_web`

Runtime additions include `agent` and `create_agent` in main sessions, `report_outcome` in child runs, and tools from configured MCP servers.

> The authoritative count comes from `len(_BUILTIN_DEFINITIONS)` (`TOOL_DEFINITIONS` also includes installed plugins); run `python -c "from ayder_cli.tools.definition import _BUILTIN_DEFINITIONS; print(len(_BUILTIN_DEFINITIONS))"` to verify.

---

**For coding standards, testing, and workflows, see [AGENTS.md](../AGENTS.md).**

---

## Convergence History

### Phase 05 — Single Execution / Validation / Checkpoint Paths

- **`ExecutionPolicy.execute_with_registry()`** became the sole tool-execution entry point. Both CLI and TUI call it; no parallel paths remain.
- **`CheckpointOrchestrator.orchestrate_checkpoint()`** became the only checkpoint transition method; previous per-interface variants removed.
- **`ValidationAuthority → SchemaValidator`** became the only validation stage (schema-derived from live `TOOL_DEFINITIONS`, no hardcoded lists).
- **`create_runtime()`** became the single composition root for all runtime dependencies.

### Phase 06 — Scaffolding Removal

| Removed | Reason |
|---------|--------|
| `tui_theme_manager.py` | Empty shim, real code in `tui/theme_manager.py` |
| `tui_helpers.py` | Backward-compat shim, real code in `tui/helpers.py` |
| `PermissionValidator` class | Always returned `True`, no real logic |
| `ValidationStage.PERMISSION` | No real permission validation stage |
| `CheckpointOrchestrator.get_transition_source()` | Introspection scaffolding |
| `CheckpointOrchestrator.supports_context()` | Always returned `True`, scaffolding |
| `chat_loop._extract_think_blocks` wrapper | Delegated to `tui.parser` content_processor |
| `chat_loop._strip_tool_markup` wrapper | Delegated to `tui.parser` content_processor |

### Phase — Shared Agent Loop Base (reverted)

`AgentLoopBase` was briefly extracted to `loops/base.py` with `LoopConfig` in `loops/config.py`, then flattened back into `loops/chat_loop.py` (the indirection was paying no rent). `ChatLoopConfig` and `TurnOutcome` now live in the same file as `ChatLoop`.

### Phase — Validation Unification (Phase 4)

- `validate_tool_call()` removed from `execution.py` — double-validation eliminated. Single path: `ExecutionPolicy → ValidationAuthority → SchemaValidator → registry.execute()`.
- `validate_args()` removed from `ToolRegistry` — all validation goes through `ValidationAuthority`.
- `SchemaValidator` gained type checking (integer/string) derived from tool definition schemas.

### Architecture Bug Fixes

| Bug | Fix |
|-----|-----|
| Double `on_thinking_stop()` on LLM exception | Removed from `except` blocks in `run()`; kept only in `finally` |
| Stale loop variable in `_discover_definitions()` | Collect `(definition, source_module)` tuples; unpack in duplicate-check loop |
| XML tool calls bypass confirmation gate | `_execute_custom_tool_calls()` now calls `_tool_needs_confirmation()` before `execute_with_registry()` |
| Silent post-execute callback failure | Added `logger.warning()` in `registry.py` post-execute exception handler |
| Dead `FileDiffConfirmation` + `confirm_file_diff()` | Removed from `execution_policy.py`; real confirmation goes through `ChatCallbacks.request_confirmation()` |
| Agents mishandling raw JSON tool calls | Fixed in `chat_loop.py` — raw_json path now normalizes through the same tool-call routing as OpenAI / XML |

### Phase — Provider Orchestration

`services/llm.py` retired. All provider implementations moved to `providers/impl/*.py`, with a shared base at `providers/base.py` and a driver-keyed factory at `providers/orchestrator.py` (singleton `provider_orchestrator`). Adding a new provider is a one-file drop plus a factory registration.

### Phase — One Context Manager

The two managers that trimmed and rewrote the history by estimates, one for Ollama and one for the other drivers, were replaced by the `context/` package, which every driver, the CLI, the TUI and the agents share. It counts with the figures the servers report, sends the conversation unchanged until the window is full, and then lets the model write a summary. `max_context_tokens` and `max_output_tokens` are the only settings.

### Phase — Ollama usage on an empty last chunk (2026-04-16)

`providers/impl/ollama.py` yields the last chunk of a stream even when it is empty, because it carries the token counts.

### Phase — Plugin System

`tools/plugin_api.py`, `tools/plugin_manager.py`, `tools/plugin_github.py` introduced an extension mechanism for additional tools sourced from local files or GitHub-hosted packages. Loaded plugins feed into the same `TOOL_DEFINITIONS` auto-discovery pipeline.

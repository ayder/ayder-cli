# ayder-cli

A multi-provider AI agent chat client for your terminal. ayder supports Ollama, Anthropic Claude, OpenAI, Gemini,
or any OpenAI-compatible API and provides an autonomous coding assistant with file system tools and shell access.

![ayder](docs/cc.png)

## What's New in 2.0

Provider SDKs are now **optional**. The core install ships only OpenAI + Ollama (plus DeepSeek, which reuses the OpenAI SDK); Anthropic, Google, Qwen, and GLM are opt-in extras -- install only what you use. Selecting a driver whose package isn't installed fails fast with the exact `pip install` command and a list of the drivers available in your install. See [CHANGELOG.md](CHANGELOG.md) and [Installation](#installation).

> **Upgrading from 1.x (breaking):** `anthropic` and `google` are no longer installed by default. Run `pip install ayder-cli[anthropic]` / `[google]` (or `[all]`) if you use them.

## Supported LLM providers

- [Ollama](https://ollama.com) (local or cloud)
- [Anthropic Claude](https://www.anthropic.com)
- [OpenAI](https://openai.com/)
- [Gemini](https://gemini.google.com/)
- [DeepSeek](https://deepseek.com/) (via OpenAI-compatible driver)
- [Qwen](https://qwen.ai/) (via DashScope native driver)
- [GLM / ChatGLM](https://open.bigmodel.cn/) (via ZhipuAI native driver)

## Why ayder-cli?

Most AI coding assistants require cloud APIs, subscriptions, or heavy IDE plugins. ayder-cli takes a different approach:

- **Multi-provider** -- switch between Ollama, Anthropic Claude, Gemini, or any OpenAI-compatible API with a single `/provider` command. Each provider has its own config profile.
- **7 native drivers** -- Ollama, OpenAI, Anthropic, Gemini, DeepSeek, Qwen (DashScope), and GLM (ZhipuAI). Each driver guarantees native tool calling and streaming support.
- **Fully local or cloud** -- run locally with Ollama, or connect to any cloud provider.
- **Agentic workflow** -- the LLM reads files, edits code, runs shell commands, and iterates autonomously with configurable iteration limits per message.
- **Multi-agent** -- define specialized sub-agents in `config.toml`. Each agent runs independently with its own LLM, model, and context. Results are injected back into the main conversation when complete.
- **Textual TUI** -- a full-screen terminal interface whose chat view shows the model's reasoning, tool calls and agent runs as items, in order, next to the conversation (one line each until you expand them), with slash command auto-completion, permission toggles, and tool confirmation modals with diff previews.
- **Batteries included** -- the OpenAI and Ollama SDKs ship with ayder-cli core. Anthropic, Google, Qwen, and GLM are optional extras (install only what you need). The terminal UI is built on Rich and Textual.

### Tools

LLMs on their own can only generate text. To be a useful coding assistant, the model needs to *act* on your codebase. ayder-cli ships 16 built-in tools that the model can call, plus optional plugin toolsets (see [Plugins](#plugins)):

Each tool has an OpenAI-compatible JSON schema so models that support function calling can use them natively. For models that don't, ayder-cli also parses a custom XML-like syntax (`<function=name><parameter=key>value</parameter></function>`) as a fallback.

- **Path sandboxing**: All file operations are confined to the project root via `ProjectContext`. Path traversal attacks (`../`) and absolute paths outside the project are blocked. The one exception is the session scratch directory, `/tmp/ayder-<uid>/<project>-<hash>/<session>/` (mode 0700, one subdirectory per agent run), which the system prompt names as the place for temporary files and which the file tools accept. It is not cleaned up; the OS clears `/tmp`.
- **Safe mode** (TUI): Blocks `file_editor`, `bash`, `background_process`, and `fetch_web`.
- Every tool call requires your confirmation before it runs -- you always stay in control. Use `-r`, `-w`, `-x` flags to auto-approve tool categories.
- You may also prefer to run ayder-cli in a container for additional security.

## Installation

Requires Python 3.12+.
Works best with uv. If you don't have uv in your path, get it from
[Astral uv](https://docs.astral.sh/uv/#highlights).

Core install (OpenAI + Ollama, plus DeepSeek which reuses the OpenAI SDK):

    pip install ayder-cli

Optional providers (install only what you use):

    pip install ayder-cli[anthropic]   # Claude
    pip install ayder-cli[google]      # Gemini
    pip install ayder-cli[qwen]        # Qwen (dashscope)
    pip install ayder-cli[glm]         # GLM (zhipuai)
    pip install ayder-cli[all]         # everything

If you select a driver whose package isn't installed, ayder prints the exact
install command and lists the drivers available in your install.

```bash
# Install to user environment (uv tool)
uv tool install ayder-cli

# Or for nightly / development builds:
git clone https://github.com/ayder/ayder-cli.git
cd ayder-cli

# Install in development mode
python3.12 -m venv .venv
source .venv/bin/activate
uv pip install -e .

# Or as a uv tool (always on the path)
uv tool install -e .
```

### Ollama setup (default provider)

```bash
# Make sure Ollama is running with a model
ollama pull qwen3-coder
ollama serve

# Optional: optimize Ollama for your model
export OLLAMA_CONTEXT_LENGTH=65536
export OLLAMA_FLASH_ATTENTION=true
export OLLAMA_MAX_LOADED_MODELS=1
```

### Cloud providers

Add an API key to a profile with `/config` (or edit `~/.ayder/config.toml`,
see Configuration below) and switch provider in the TUI:

```bash
/provider anthropic   # or: openai, google, deepseek, qwen, glm
```

Note: `anthropic` and `google` require the corresponding optional extra
(see Installation above). `openai`, `ollama`, and `deepseek` are included
in the core install.

### Configuration: Profiles and Drivers

ayder-cli uses a flexible profile-based configuration system. On the first run, it creates a config file at `~/.ayder/config.toml`. When that first run opens the TUI, the config wizard opens over it so you can set up a provider right away; a first run without the TUI (`ayder "..."`, piped input, task commands) only writes the file.

The generated file includes an `[llm.evren]` profile for the evren gateway (`https://evren-llmapi.ssyz.org.tr/v1`) with an empty `api_key`. Fill in your key with `/config` and make it the default, or switch to it with `/provider evren`.

### The Config Wizard (`/config`)

`/config` opens the config wizard at any time; it is the same screen the first run shows. It lists the `[llm.<name>]` profiles (★ marks the default, "(in use)" the session's profile) and edits them in place:

- **`a` add:** pick Claude, Gemini, Evren, Ollama, or any OpenAI-compatible endpoint; each comes with its default settings. A provider whose SDK extra is not installed is greyed out with the command to install it (e.g. `pip install ayder-cli[anthropic]`). Picking a preset whose seeded profile still has an empty API key (`anthropic`, `gemini`, `evren`) edits that profile instead of adding a copy.
- **`e` / Enter edit:** the form shows only the keys the profile's driver reads: base URL as Host, Port and Path (with a preview), a masked API key, the model, and an Advanced section (`num_ctx`, `max_output_tokens`, `reasoning_effort`, `think`, `stop_sequences`, depending on the driver, and for every driver `max_concurrent_requests` and `request_timeout_seconds`). Empty advanced fields are not written. For OpenAI-compatible and Ollama profiles, **Fetch models** lists the endpoint's models in a picker: type to filter, ↑↓ to move, Enter to fill the Model field, Esc to keep it (the evren terms are shown first when the gateway asks for them).
- **`s` set default:** writes `provider` under `[app]` and switches the session to it. A profile becomes the default only if its provider can be built, so a missing SDK or a bad URL can never stop the next start.
- **`d` delete:** asks first; the default profile, the session's profile, a profile an agent uses, and the last profile cannot be deleted.

Saving the session's profile applies the change to the running session. The wizard rewrites only the edited `[llm.<name>]` table and the `provider` line: comments, ordering and every other section of `config.toml` stay as they are.

**Key Concepts:**
- **Profile Name:** A custom named section (e.g., `[llm.my_ollama]`). You can define as many profiles as you want.
- **Driver:** The underlying native SDK or adapter used by the profile (`ollama`, `openai`, `anthropic`, `google`, `deepseek`, `qwen`, or `glm`). Each driver guarantees full support for native tool calling and streaming.
- **Active Provider:** The `provider` setting under `[app]` determines which profile is currently active.
- **Chat Protocol:** By default, all drivers use native tool calling (`chat_protocol = "ollama"`). If you encounter a model that fails to trigger tools natively, you can set `chat_protocol = "xml"` in that profile to force an XML-based fallback.

#### Example: Running the Same Model via Different Drivers

Because profiles are just names, you can configure the same model to run through different drivers:

```toml
config_version = "2.0"

[app]
provider = "qwen_local" # <--- Currently using the local Ollama version

# --- Profiles ---

# 1. Local Qwen via Ollama driver
[llm.qwen_local]
driver = "ollama"
base_url = "http://localhost:11434"
model = "qwen2.5-coder:latest"
num_ctx = 65536

# 2. Cloud Qwen via OpenAI driver (e.g., DeepInfra, Together)
[llm.qwen_cloud]
driver = "openai"
base_url = "https://api.deepinfra.com/v1/openai"
api_key = "sk-..."
model = "Qwen/Qwen2.5-Coder-32B-Instruct"
num_ctx = 65536
```

In the TUI, typing `/provider qwen_cloud` seamlessly switches from your local GPU to the cloud endpoint.

#### Full Configuration Reference

```toml
config_version = "2.0"

[app]
provider = "openai"           # Active provider profile name
editor = "vim"                # Editor for /task-edit command
verbose = false               # Show file contents after write + LLM debug
max_background_processes = 5  # Max concurrent background processes (1-20)
max_iterations = 0            # LLM calls per message before the loop stops (default 0 = unlimited)
max_output_tokens = 32768     # Max tokens in LLM response
max_history_messages = 0      # Messages kept in history (default 0 = unlimited)
prompt = "STANDARD"           # System prompt tier: MINIMAL, STANDARD, EXTENDED
tool_tags = ["core", "metadata"]  # Enabled tool tags (see /plugin)
# skills = ["development-workflow"]    # or "none"; default: the built-in skills
agent_timeout = 300           # Seconds before a background agent is cancelled

[logging]
file_enabled  = true                     # master switch for ALL file logging
file_path     = ".ayder/log/ayder.log"
error_path    = ".ayder/log/errors.log"  # always written unless file_enabled = false
trace_enabled = false
trace_path    = ".ayder/log/trace.jsonl"
rotation      = "10 MB"
retention     = "7 days"
# level = "INFO"   # optional; omitted entirely when unset, which means NONE.
                   # NONE, ERROR, WARNING, INFO, DEBUG, TRACE

[logging.channels]
# Per-channel level overrides. Unlisted channels inherit the global level.
# Channels: llm, tool, agent, context, plugin, ui, core, external
#   llm      = "TRACE"     # verbose LLM traffic
#   plugin   = "WARNING"   # quiet plugin discovery
#   external = "ERROR"     # throttle third-party libraries
#   ui       = "NONE"      # disable this channel entirely

[context_manager]
enabled = true
max_context_tokens = 8192

# --- Provider Profiles ---

[llm.my_local_ollama]
driver = "ollama"
base_url = "http://localhost:11434"
model = "qwen3-coder:latest"
num_ctx = 65536

[llm.openai_cloud]
driver = "openai"
api_key = "sk-..."
model = "gpt-4o"
num_ctx = 128000

[llm.anthropic]
driver = "anthropic"
api_key = "sk-ant-..."
model = "claude-sonnet-5-5"
num_ctx = 200000

[llm.gemini]
driver = "google"
api_key = "AIza..."
model = "gemini-3-pro"
num_ctx = 1000000
request_timeout_seconds = 0   # seconds the stream may stay silent before the attempt is retried; 0 = no timeout (default)
max_concurrent_requests = 0   # requests this profile may have in flight at once, main chat and agents together; 0 = unlimited (default)
```

Please adjust `num_ctx` context size window according to your local computer RAM. If Ollama crashes, decrease the value.

### Reasoning Effort (`/effort`)

Use `/effort` to open a picker, or `/effort high` to change the active session.
Changes apply between turns and are inherited by future agents that use the
session's profile; explicit agent settings take precedence. They do not change
`config.toml`. `/effort default` restores the provider's default behavior
(omits OpenAI effort and Ollama's `think` parameter).

| Driver | Runtime values |
|--------|----------------|
| `openai` | `default`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` |
| `ollama` | `default`, `on`, `off`, `low`, `medium`, `high` (`true`/`false` and `none` are also accepted) |

Support varies by model. OpenAI values follow its
[Chat Completions API](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
Ollama uses the installed Python SDK's boolean and three-level `think` options;
its SDK does not yet accept the server API's newer `max` value. GPT-OSS expects
`low`, `medium`, or `high`, and cannot disable thinking. See
[Ollama thinking](https://docs.ollama.com/capabilities/thinking).

Set persistent defaults per LLM profile and agent:

```toml
[llm.openai]
driver = "openai"
reasoning_effort = "medium"

[llm.ollama]
driver = "ollama"
reasoning_effort = "high"

[agents.reviewer]
provider = "openai"
reasoning_effort = "high"
system_prompt = "Review code and report findings."
```

Omit an agent's `reasoning_effort` to inherit its profile, or set it to
`"default"` to clear an inherited effort. On Ollama, `"none"` maps to
`think = false`; an explicit effort overrides the legacy `think` setting.
Existing `think = true/false/"low"/"medium"/"high"` profile and agent settings
remain supported. OpenAI omits reasoning effort by default, preserving
compatibility with models and endpoints that do not support it.

### Changing Models on the Fly (`/model`)

You do **not** need a separate profile for every model. The profile defines the *connection* (driver, base URL, API key).

Once a profile is active, use `/model` in the TUI to swap models on the fly:

- **Interactive Picker:** `/model` with no arguments queries the active driver for available models and opens a picker.
- **Direct Switch:** `/model <model-name>` immediately switches to that model.

If the provider rejects the listing request, `/model` shows the server's error.

For the evren gateway (`evren-llmapi.ssyz.org.tr`), if your account has not accepted the current terms of use, `/model` shows them and asks you to Approve or Deny; Approve accepts them on the server.

evren limits how many requests an account may have in flight. When it refuses one, ayder waits as long as evren's `Retry-After` asks, shows the wait in the chat, and lowers the evren profile's request pool to the limit evren reported; the pool grows back by one each time that many requests, started after the refusal, have completed, up to `max_concurrent_requests` (0 = no ceiling). The main chat and its agents share the pool; separate ayder sessions on one account do not. `/quota` shows the account's concurrent requests and token quota.

Changes made with `/model` apply to the current session only. To make a model the permanent default, update `model = "..."` in your `config.toml`.

## Usage

```bash
# Start (launches TUI by default)
ayder

# Or run as a module
python3 -m ayder_cli
```

### Command Mode (Non-Interactive)

```bash
# Execute a single command and exit
ayder "create a hello.py script"

# Pipe input (auto-detected, no flag needed)
echo "create a test.py file" | ayder

# Read from file
ayder -f instructions.txt

# Explicit stdin mode
ayder --stdin < prompt.txt

# Override the main LLM system prompt with a file
# (the environment section with working directory and start time,
#  and the tool instructions, are still appended)
ayder --system-prompt prompt-file.md "refactor this code"
```

Exit codes, for scripts:

| Code | Meaning |
| ---- | ------- |
| `0` | The turn finished. |
| `1` | The turn ended in an error: the provider call failed (the API error body is shown), the model returned an empty response or only reasoning, or `max_iterations` was reached. |
| `130` | Interrupted with Ctrl+C. |

### Task Commands (CLI Mode)

Execute task-related commands directly without entering the TUI:

```bash
# List all tasks
ayder --tasks

# Implement a specific task by ID or name
ayder --implement 1
ayder --implement auth

# Implement all pending tasks sequentially
ayder --implement-all
```

### Tool Permissions (-r/-w/-x/--http)

By default, every tool call requires user confirmation. Use permission flags to auto-approve tool categories:

| Flag | Category | Built-in tools |
| ---- | -------- | -------------- |
| `-r` | Read | `file_explorer`, `read_file`, `search_codebase`, `get_project_structure`, `skill`, `agent` (when agents are configured) |
| `-w` | Write | `file_editor`, `context`, `note`, `task`, `manage_environment_vars` |
| `-x` | Execute | `bash`, `background_process` |
| `--http` | Web/Network | `fetch_web` |

Installed plugins extend these categories (e.g. `python_editor` → write, virtualenv tools → execute, `dbs_tool` → web).

```bash
# Auto-approve read-only tools
ayder -r

# Auto-approve read and write tools
ayder -r -w

# Auto-approve everything (fully autonomous)
ayder -r -w -x

# Allow web tools without prompts
ayder -r --http

# Combine with other flags
ayder -r -w "refactor the login module"
echo "fix the bug" | ayder -r -w -x
```

### Context Management

ayder-cli includes a context manager that automatically keeps your conversation within the model's token budget. The implementation is **driver-aware** — Ollama gets a specialized KV-cache-optimized manager, while cloud providers (Anthropic, OpenAI, Gemini) use a general-purpose tiered manager.

**Ollama-specific optimizations** (automatic when `driver = "ollama"`):

- **KV-cache-aware**: Messages are append-only and never reordered. The system prompt is frozen at session start. This preserves Ollama's KV-cache prefix between calls — subsequent prompts process only new tokens instead of recomputing everything.
- **Real token counts**: Uses Ollama's `prompt_eval_count` and `eval_count` from native API responses instead of estimates. Compaction decisions are based on actual usage, not heuristics.
- **Cache monitoring**: Tracks `prompt_eval_duration / prompt_eval_count` ratio to detect KV-cache hits (hot/warm/miss). When the cache is hot, compaction is delayed (threshold raised from 70% to 90%) to avoid invalidating it.
- **Auto-detected context length**: On startup, queries `/api/show` to get the model's real context length instead of relying on `num_ctx`. Falls back to `num_ctx` if detection fails.
- **Heuristic compaction**: When the context fills up, the oldest half of the message units is replaced with a text summary — no LLM call needed. The newest unit is never folded. The summary persists: every later request reuses the same summary message, so each request extends the previous one until the next compaction. A new compaction folds the previous summary into one capped summary (8,000 characters).
- **Prefix contract**: Message-level prefix stability holds while the model, tools and `max_history = 0` stay unchanged and the history is append-only. Rewriting history (`/clear`, a compact, loading a session) starts a new generation: the summary is dropped and compaction waits for a fresh token count. This guarantees a stable message prefix; whether the server reuses its cache is up to the server.
- **Native SDK**: Uses `ollama.AsyncClient` directly (not the OpenAI compatibility layer) for full timing data, native thinking support, and `keep_alive=-1` to prevent model unloading.

**General-purpose manager** (Anthropic, OpenAI, Gemini, and other drivers):

Every message is assigned an importance tier (system > recent user > recent assistant > tool results > old history). When the conversation approaches the token budget, old tool results are compressed (JSON structurally summarized, large text head/tail truncated) and the lowest-priority messages are pruned. Tool call + result pairs are kept as atomic units. The newest unit is always kept, even when it alone exceeds the budget, so the model always sees the request it is answering.

The context manager is configured under `[context_manager]` in `config.toml`:

| Setting | Default | Description |
|---------|---------|-------------|
| `enabled` | `true` | Master switch. |
| `max_context_tokens` | `8192` | Fallback token budget (Ollama auto-detects from model). |
| `reserve_ratio` | `0.30` | Fraction reserved for the LLM response. |
| `compaction_threshold` | `0.70` | Utilization ratio that triggers compaction. |
| `tool_result_compress_age` | `5` | Tool results older than N messages are eligible for compression. |
| `max_tool_result_length` | `2048` | Maximum character length for a compressed tool result. |
| `compress_tool_results` | `true` | Enable automatic tool result compression. |

You can also manually manage context with the `context` tool and its slash commands: `/context` (`stats`, `list`, `save <name>`, `load <name>`) and `/compact`.

### Slash Commands

| Command | Description |
| ------- | ----------- |
| `/help` | List the slash commands (Ctrl+H for keyboard shortcuts) |
| `/provider` | Switch LLM provider (interactive selector or direct name) |
| `/config` | Config wizard: add, edit or delete provider profiles and set the default |
| `/model` | List available models or switch model (e.g., `/model qwen3-coder`) |
| `/effort` | Pick reasoning effort or set it directly (e.g., `/effort high`) |
| `/plugin` | Toggle tool plugins by tag (e.g., venv, http, background, python, dbs) |
| `/tools` | Table of the enabled tools and their descriptions |
| `/permission` | Toggle permission levels (r/w/x/http) interactively |
| `/ask` | Ask a general question without using tools |
| `/plan` | Analyze request and create implementation tasks |
| `/tasks` | Browse and implement tasks from `.ayder/tasks/` |
| `/implement [id]` | Interactive task picker, or implement by ID (e.g., `/implement 1`) |
| `/notes` | Browse and edit markdown notes |
| `/skill` | Load a skill as a user message: `/skill <name> [request]`, or pick one |
| `/verbose` | Toggle verbose mode |
| `/logging` | Set log level for current session (NONE, ERROR, WARNING, INFO, DEBUG, TRACE) |
| `/clear` | Clear the conversation (same as Ctrl+L); it is saved first as the `latest-context-before-clear` context slot |
| `/compact` | Summarize conversation, save a context snapshot, clear, and reload |
| `/context [stats]` | Show current token and cache usage |
| `/context list` | List saved context slots |
| `/context save <name>` | Summarize conversation and save it to a named context slot (no clear) |
| `/context load <name>` | Load a saved context slot and restore it |
| `/quota` | evren profiles only (listed only there): show concurrent requests and the token quota |
| `/archive-completed-tasks` | Move completed tasks to `.ayder/task_archive/` |
| `/agent list` | List configured agents and their current status |
| `/agent <name> <task>` | Dispatch an agent to run a task in the background |
| `/agent cancel <name>` | Cancel a running agent |
| `/rename <name>` | Rename this session's messaging handle |

### Skills

A skill is a directory with a `SKILL.md` file, optionally starting with
`name:` and `description:` frontmatter. ayder looks in three places, and a
later one overrides an earlier one with the same name:

1. built-in skills in `~/.ayder/builtin/skills/`, managed by ayder and
   replaced on upgrade; to customize one, copy it to `~/.ayder/skills/<name>/`
2. your skills in `~/.ayder/skills/<name>/`
3. project skills in `<project>/.ayder/skills/<name>/`

Installed plugins add their own skills (see [Plugins](#plugins)): a plugin's
`skills/<name>/` folder is the skill `plugin:<name>`, listed with the source
`plugin:<plugin-name>`. The `plugin:` prefix is reserved for them: a user or
project skill folder named `plugin:…` is listed with a problem and never read.
A plugin's skills are offered while one of its tags is enabled (`/plugin`); a
plugin that has skills but no tools offers them always.

ayder ships a `development-workflow` skill for multi-step software work: a plan
note and tasks, approval before any project file changes, then execution with
per-task status. Small edits and questions skip it. The system prompt is a general assistant;
when a skill fits the request, the model loads it itself.

The skills enabled for a session are listed in the system prompt under
"### Skills" (name and description), and only those can be loaded by the
model. The `skills` setting chooses them:

| `skills` | Enabled skills |
|---|---|
| not set | the built-in skills (`development-workflow`), including your or the project's copy of the same name, and the skills of enabled plugins |
| `"none"` or `[]` | none: no skill tool, no catalog |
| `["a", "b"]` | exactly these names, from any layer; a plugin skill is named `plugin:<name>` |

The main session reads `[llm.<provider>].skills`, then `[app].skills`. An
agent reads `[agents.<name>].skills`, then its provider profile's; never
`[app]`. The `/skill` command loads any discovered skill, including project
skills that are not in the catalog.

The model loads one with `skill(action="load", name=...)`; the instructions
come back as the tool result, so the conversation's earlier messages (and the
provider's KV cache) are unchanged. Several skills can be active; other files
in a skill's directory are read on demand with `skill(action="read")`.
A skill directory or `SKILL.md` that links outside its skills directory is
listed but never read or loaded; copy the skill instead of symlinking it.
A loaded skill stays in context for the whole session: when trimming or
compaction removes it, ayder adds it back right after the system prompt, or
inside the Ollama summary.

### Logging

- Errors are always captured to `.ayder/log/errors.log`, even when
  `logging_level` is `NONE`. Set `file_enabled = false` under `[logging]` to
  turn off all file logging including errors.
- Unhandled exceptions, SIGTERM and SIGINT are captured to
  `.ayder/log/errors.log`. Records in flight are lost on `SIGKILL` (`kill -9`),
  which no process can intercept.
- Narrative logs go to `.ayder/log/ayder.log` when a level is set.
- Beside `file_path`, the TUI writes `stderr.log` (anything that writes to the
  terminal's stdout or stderr while the UI runs, and a crash traceback) so it
  cannot draw over the screen, and each stdio MCP server writes its stderr to
  `mcp-<server>.log`.
- `--trace` writes structured events to `.ayder/log/trace.jsonl`. It is not a
  log level.
- `--log-channel llm,tool` limits console and narrative output to those
  subsystems. It never filters the error log.
- TUI `/logging` changes are session-only and do not modify `config.toml`.
- CLI `--verbose` enables stdout logging for that run; it does not narrow
  channels.

### Keyboard Shortcuts

ayder runs full-screen. When you quit, the terminal is restored and the session
is saved; continue it later with `ayder --resume <id>`.

| Shortcut | Action |
| -------- | ------ |
| `Ctrl+Q` | Quit |
| `Ctrl+X` | Cancel current operation |
| `Ctrl+C` | Copy selected text; cancel the current operation when nothing is selected |
| `Ctrl+L` | Clear chat |
| `Ctrl+O` | Expand or collapse every tool and agent item in the chat |
| `Ctrl+T` | Show the full reasoning in every thinking box, or the last few lines |
| `Ctrl+G` | Expand or collapse every agent item |
| Drag | Select text in the chat, including assistant replies; `Ctrl+C` copies it through OSC 52, which needs the terminal's clipboard access (Terminal.app has none) |
| `Esc` | Clear the selection |
| `Shift` + drag | The terminal's own selection (Option in iTerm2 and Terminal.app) |
| `Ctrl+P` | Command palette; **Theme** switches the colour scheme for this session |
| `PageUp` / `PageDown` | Scroll chat view |
| `Tab` | Auto-complete slash commands |

### Colour Scheme

The TUI's colours, including the syntax colours of code blocks in replies, come from a
Textual theme. Set it in `~/.ayder/config.toml`:

```toml
[ui]
theme = "ayder"     # layout: ayder (default), ayder-dark, ayder-light or claude
palette = "auto"    # colour scheme of the ayder layout
```

- `auto`, the default, keeps your terminal's own colours; code uses its ANSI palette.
- Any Textual theme (`monokai`, `dracula`, `nord`, `gruvbox`, `tokyo-night`,
  `catppuccin-mocha`, `solarized-light`, …) paints its own colours, code included,
  and its own background.
- `Ctrl+P` → **Theme** lists every theme and switches for the current session only.
- An unknown name falls back to the layout's own palette and says so in the chat.
- The `claude` layout keeps its fixed colours and ignores `palette`.

## Efficiency & Optimization

ayder-cli is optimized for both large and small (local) LLMs:

- **Dynamic Tool Loading**: Only `core` and `metadata` tools are loaded by default. Use `/plugin` to enable specialized toolsets (venv, python, http, background, dbs, env) only when needed.
- **Tiered Prompts**: Use `prompt = "MINIMAL"` in config for smaller models (7B-14B) to strip complex reasoning frameworks and improve follow-through.
- **Automatic Context Bounding**: Conversation history is bounded based on `max_history_messages` to prevent context rot.
- **Tool System Prompts**: Tool-specific prompt blocks (e.g., DBS instructions) are only injected when their tag is enabled, keeping the system prompt lean.

## Operational Modes

### Default Mode

The standard mode for general coding and chat. Uses the system prompt.

```
> create a fibonacci function
```

Available tools: file read/write, shell commands, search, context, notes, tasks.

### Planning Mode (`/plan`)

Activated with `/plan`. The AI breaks down requirements into tasks stored in `.ayder/tasks/`.

```
> /plan add user authentication to the app
```

### Task Mode (`/implement`)

Activated with `/implement`. The AI implements tasks from the task list.

```
> /implement        # Interactive task picker
> /implement 1      # Implement TASK-001 directly
```

### Task Management

ayder-cli includes a built-in task system:

1. **Plan** (`/plan`) -- Break down requirements into tasks
2. **Implement** (`/implement`) -- Work through tasks one by one
3. **Archive** (`/archive-completed-tasks`) -- Move done tasks to archive

Tasks are stored as markdown files in `.ayder/tasks/` using slug-based filenames (e.g., `TASK-001-add-auth-middleware.md`).

The `task` tool holds a lock on `.ayder/tasks/.lock` while it creates or edits a task, so two ayder sessions, or a session and an agent, editing the same task do not overwrite each other. Do not delete that file while ayder is running. On Windows the lock is not available, and only edits within one ayder process are serialized.

The `task` tool resolves identifiers (a path, filename, ID or slug) only to files inside `.ayder/tasks/`. An identifier that points elsewhere, including through a symlink, is not resolved. If `.ayder/tasks/`, `.ayder/context/` or `.ayder/notes/` itself resolves outside the project, those tools return a security error. An ID (`7`, `007`, `TASK-007`) matches only that task. A slug must match one task (an exact slug wins); if several match, the tool lists them and asks for the ID. `section` names a `##` heading; the `#` title is never a section.

```
> /tasks            # Interactive task browser
> /task-edit 1      # Open TASK-001 in the in-app editor
> /implement 1      # Implement TASK-001
```

### Pluggable Tool Architecture

Adding a new tool is as simple as:

1. **Create a definition file**: `src/ayder_cli/tools/builtins/mytool_definitions.py`
2. **Implement the tool function**: Add your logic in a corresponding `.py` file
3. **Done!** Auto-discovery registers the tool automatically

The tool system:
- Discovers all `*_definitions.py` files automatically
- Validates for duplicate names and required tools
- Registers tools with the LLM via OpenAI-compatible schemas
- Supports tag-based filtering for dynamic enable/disable
- Injects tool-specific system prompts when enabled

**Built-in tools (13):**

| Category | Tools |
|----------|-------|
| **Filesystem** | `file_explorer`, `read_file`, `file_editor` |
| **Search** | `search_codebase`, `get_project_structure` |
| **Shell** | `bash` |
| **Context** | `context` (save / load / list / stats / clear session context slots) |
| **Notes** | `note` (create / read / update / list / delete) |
| **Background Processes** | `background_process` (start / logs / stop / list / info) |
| **Tasks** | `task` (create / list / show / status / update_status / update / update_dependencies) |
| **Skills** | `skill` (list / load / read / unload) |
| **Environment** | `manage_environment_vars` |
| **Web** | `fetch_web` |

By default, `fetch_web` uses the Chrome profile via `curl_cffi` and accepts `impersonate=none` to opt out.
HTML is returned as text by default, with `parse=false` for the raw body and `links=true` to include link URLs.
Cookies: `cookies=private` (the default) keeps a cookie jar per agent, `cookies=session` shares one jar between the main agent and its sub-agents, and `cookies=none` sends no stored cookies and keeps none.
A body over `max_content_chars` (or over the 65,535-character result limit) is saved to the session's scratch directory instead of being cut: the result gives the file and its size. `save_to` writes any body to a file there (relative to the agent's own scratch directory, or an absolute path inside the session's), with `overwrite` and `preview_chars`. Extracted text is saved as UTF-8 and other bodies as their bytes. `timeout_seconds` defaults to 60, and results show the elapsed time.
Pages rendered by JavaScript require a browser MCP server.

When agents are configured, the `agent` tool is also registered so the main LLM can dispatch them (see [Multi-Agent System](#multi-agent-system)).

**Plugin tools** — `python_editor`, `dbs_tool`, virtualenv tools, and MCP integrations ship as optional plugins in the [ayder/ayder-plugins](https://github.com/ayder/ayder-plugins) repo (see [Plugins](#plugins)). Once installed they are auto-discovered exactly like built-ins.

## Multi-Agent System

ayder-cli supports user-defined **specialized agents**: each agent is an independent AI loop with its own LLM provider, model, system prompt, and context window. Agents run as background tasks — they never block the main conversation and their results are automatically injected back when they complete.

### How Agents Work

```
Main LLM (your conversation)
    │
    ├─ calls `agent` tool  ──────────────────────────────────────┐
    │   OR you type `/agent <name> <task>`                       │
    │                                                            ▼
    │                                            AgentRunner (background asyncio task)
    │                                            ┌─────────────────────────────────┐
    │                                            │  Isolated ChatLoop              │
    │                                            │  • own LLM provider + model     │
    │                                            │  • own context window           │
    │                                            │  • own ToolRegistry             │
    │                                            │  • auto-approves all tools      │
    │                                            │  • produces <agent-summary>     │
    │                                            └────────────────┬────────────────┘
    │                                                             │ completes
    │                                                             ▼
    │                                            AgentSummary → _summary_queue
    │
    ▼ (next main LLM turn)
pre_iteration_hook drains queue
    └─ injects AgentSummary as system message into main context
         └─ main LLM sees: "[Agent 'reviewer' completed] FINDINGS: ..."
```

Key properties:
- **Separate context** — agents have no access to the main conversation history. They receive only their system prompt and the task description.
- **Non-blocking** — dispatching an agent returns immediately. Both `/agent` and the `agent` tool are fire-and-forget.
- **Concurrent** — multiple agents can run simultaneously, each in its own async task.
- **Summary injection** — when an agent finishes, its structured `<agent-summary>` block is injected as a system message into the main LLM's context at the start of the next turn.
- **Timeout** — agents are automatically cancelled after `agent_timeout` seconds (default: 600).

### Configuring Agents

Add `[agents.<name>]` sections to your `~/.ayder/config.toml`:

```toml
[app]
provider = "ollama"
agent_timeout = 300           # Global timeout for all agents (seconds)

[llm.ollama]
driver = "ollama"
model = "qwen3-coder:latest"
num_ctx = 65536

[llm.anthropic]
driver = "anthropic"
api_key = "sk-ant-..."
model = "claude-sonnet-5-5"
num_ctx = 200000

# --- Agents ---

[agents.code-reviewer]
description = "Reviews diffs for bugs, security and style"
system_prompt = """You are a senior code reviewer. Review the code for bugs,
security issues, and style violations. Be concise and actionable."""
provider = "anthropic"         # Optional: use a different provider than main
model = "claude-sonnet-5-5"  # Optional: use a different model

[agents.test-writer]
system_prompt = """You are a test engineer. Write comprehensive pytest tests
for the code provided. Follow existing test patterns in the codebase."""
# No provider/model → inherits from [app] provider

[agents.doc-writer]
system_prompt = """You are a technical writer. Write clear, concise docstrings
and inline comments for the code provided."""
```

Each agent field:

| Field | Required | Description |
|-------|----------|-------------|
| `system_prompt` | Yes | The agent's role and instructions |
| `description` | No | One line shown by `agent(action="list")` (default: the start of `system_prompt`) |
| `provider` | No | LLM provider profile name (inherits from `[app]` if omitted) |
| `model` | No | Model name override (inherits from provider profile if omitted) |
| `skills` | No | `"none"` or a list of skill names (inherits from the provider profile; default: the built-in skills) |

### Using Agents

**From the TUI (slash commands):**

```
# List configured agents and their status
/agent list

# Dispatch an agent to review your authentication module
/agent code-reviewer Review src/auth.py for security issues

# Dispatch the test writer for a specific module
/agent test-writer Write tests for src/api/users.py

# Cancel a running agent
/agent cancel code-reviewer
```

**Via the main LLM (automatic):**

When agents are configured, the main LLM is told about them via its system prompt and can call the `agent` tool autonomously:

```
You: Review the authentication module and write tests for it.

LLM: I'll dispatch two agents to handle this in parallel.
     [calls agent: action="call", name="code-reviewer", task="Review src/auth.py..."]
     [calls agent: action="call", name="test-writer", task="Write tests for src/auth.py..."]

     Both agents are running in the background. I'll incorporate
     their findings when they complete.

... (agents run independently) ...

LLM: [next turn, after agents complete]
     The code-reviewer found 2 issues: ...
     The test-writer produced 8 new tests: ...
```

**Agent summary format:**

Agents end their final response with a structured block that ayder-cli parses:

```
<agent-summary>
FINDINGS: Found a SQL injection vulnerability in login() and missing input validation in register()
FILES_CHANGED: none
RECOMMENDATIONS: Parameterize all DB queries; add Pydantic validators to all endpoints
</agent-summary>
```

This summary is injected into the main LLM's context as a system message so the main agent can act on it, summarize it for you, or chain it to further work.

## MCP servers

MCP support is built in and installed with Ayder. Add `.ayder/mcp.json` in your
project root, then start Ayder:

```json
{
  "mcpServers": {
    "local-tools": {
      "command": "python",
      "args": ["server.py"],
      "env": {"EXAMPLE_SETTING": "value"},
      "parallel": false
    },
    "remote-tools": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

Local servers use stdio and run from the project root; remote servers use
Streamable HTTP. Their tools automatically join the standard `core` toolset in
the CLI, TUI, and delegated agents. No plugin installation or `/plugin` toggle
is needed. Tool calls retain the usual permissions: `x` for stdio servers and
`http` for HTTP servers. Configure only servers you intend Ayder to connect to:
local server commands start during runtime initialization to discover tools.

Calls to MCP tools in one response run at the same time by default. Set
`"parallel": false` on a server to run its calls one at a time, in the order the
model sent them. Do this for servers that write local files, so a read sent in
the same response cannot see the file before the write. `"parallel": true` runs
all of a server's tools concurrently, whatever the server declares. Without the
key, the server's own tool annotations decide: a tool marked `readOnlyHint`
runs concurrently, and one marked `readOnlyHint: false` or `destructiveHint`
runs alone. MCP calls always wait for built-in tools that change things
(`file_editor`, `bash`, ...) sent before them.

Tools keep their server-provided names unless they conflict with an existing
tool; conflicting names receive a `server__` prefix (and a numeric suffix if
needed). Unreachable servers are skipped so other tools remain available.
Connections are shared by agents in the same project and closed on process
exit. Restart Ayder after changing `mcp.json`.

Existing `mcp-tool` plugin installations are automatically skipped in favor of
built-in support; your existing `.ayder/mcp.json` continues to work. The legacy
`ayder-cli[mcp]` installation extra is still accepted.

## Plugins

Official plugins (venv-tools, python-tools, zendriver-tools) are maintained in the **[ayder/ayder-plugins](https://github.com/ayder/ayder-plugins)** repository. Install one by its name:

```bash
ayder plugin install venv-tools
ayder plugin install python-tools
ayder plugin install zendriver-tools@<branch>     # at a branch, tag or commit
ayder plugin install zendriver-tools@v1.2.0       # a release: tag zendriver-tools-v1.2.0
```

Manage installed plugins with the other `ayder plugin` verbs (`ayder plugin -h`
lists them):

```bash
ayder plugin list                  # installed plugins, global and project
ayder plugin update [<name>]       # re-install from the recorded source (all when no name)
ayder plugin uninstall <name>
ayder plugin disable <name>        # keep it installed but don't load it (from the next start)
ayder plugin enable <name>
ayder plugin install <source> --project   # into this project's .ayder/plugins/
```

ayder's own options go before `plugin`: `ayder -c x.toml plugin list`. After the
verb, only that verb's options are accepted.

The old commands `install-plugin`, `uninstall-plugin`, `update-plugin` and
`list-plugins` still work in 2.5.x and print the new form; they are removed in 2.6.0.

How sources, refs and tags are resolved, and the naming rules a plugin repository should follow, are in [docs/PLUGIN_GITHUB_SOURCES.md](docs/PLUGIN_GITHUB_SOURCES.md).

A name that is also a folder in the current directory installs that local folder; write `./name` or a path to be explicit.

Plugins can also be hosted in any public GitHub repository — point `ayder plugin install` at any repo or subdirectory containing a `plugin.toml`, or at a `/tree/<branch-or-tag>/<path>` URL to install from that branch or tag:

```bash
ayder plugin install https://github.com/<owner>/<repo>/tree/<ref>/<plugin-dir>
```

An install copies the plugin's folder without links, its top-level `tests/`, `.git/`, `.venv/` and Python or tool caches; a GitHub install downloads one archive of the commit. A plugin holds no links (see [docs/PLUGIN_GITHUB_SOURCES.md](docs/PLUGIN_GITHUB_SOURCES.md)).

When the TUI starts, ayder checks in the background whether any installed
plugin has a higher `version` at the source it was installed from (a local
folder, or on GitHub the branch, tag or commit its `/tree/<ref>/` URL names,
else the default branch), and shows one message
naming them with the `ayder plugin update` command to run. Nothing is updated
automatically. A GitHub source is checked at most once a day; the result is
kept in `~/.ayder/plugins/update-check.json`. When the check cannot reach a
source, it says nothing.

`ayder plugin install` installs a plugin's `[dependencies]` into ayder's
environment, but `uv tool install` does not record them, so reinstalling or
upgrading ayder drops them. When ayder starts, it checks each loaded plugin's
declared dependencies and names any that are missing or outside their version
range: in the TUI as one message, and in a one-shot run on stderr. For each
plugin it gives the fixes: the command that reinstalls it from the source it
was installed from (`ayder plugin install <source> --force`, with `--project`
and the folder to run it in for a project plugin), or `--with "<requirement>"`
on your `uv tool install` command so they survive reinstalls. Nothing is
installed automatically.

An installed plugin's tools are enabled at startup. `/plugin <tag>` switches a
plugin's capability tag off and on for the session (`/plugin` alone opens a
picker); the system prompt is rebuilt, so the plugin's tool prompts and skills
follow the switch, and switching a plugin off unloads its active skills.
Project plugins in `<project>/.ayder/plugins/` behave the same way.

A plugin can ship skills that teach the model its tools: each
`skills/<name>/SKILL.md` in the plugin folder becomes the skill
`plugin:<name>` (see [Skills](#skills)); `plugin.toml` declares nothing for
them. A plugin with a `skills/` folder may omit `[tools]` and ship skills only.
Two plugins may not ship a skill of the same name: the plugin loaded later
(global plugins before project plugins, each in folder-name order) is not
loaded, and a warning names both.

## License

MIT

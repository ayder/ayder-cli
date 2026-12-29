# Configuration

ayder-cli uses a flexible profile-based configuration system. On the first run, it creates a config file at `~/.ayder/config.toml`. When that first run opens the TUI, the config wizard opens over it so you can set up a provider right away; a first run without the TUI (`ayder "..."`, piped input, task commands) only writes the file.

## The Config Wizard (`/config`)

`/config` opens the config wizard at any time; it is the same screen the first run shows. It lists the `[llm.<name>]` profiles (★ marks the default, "(in use)" the session's profile) and edits them in place:

- **`a` add:** pick Claude, Gemini, Evren, Ollama, or any OpenAI-compatible endpoint; each comes with its default settings. A provider whose SDK extra is not installed is greyed out with the command to install it (e.g. `pip install ayder-cli[anthropic]`). Picking a preset whose seeded profile still has an empty API key (`anthropic`, `gemini`, `evren`) edits that profile instead of adding a copy.
- **`e` / Enter edit:** the form shows only the keys the profile's driver reads: base URL as Host, Port and Path (with a preview), a masked API key, the model, and an Advanced section (`max_context_tokens`, `max_concurrent_requests` and `request_timeout_seconds`, and depending on the driver `max_output_tokens`, `reasoning_effort`, `think` and `stop_sequences`). A field left blank is removed from the profile, so the provider's own value applies again. For OpenAI-compatible and Ollama profiles, **Fetch models** lists the endpoint's models in a picker: type to filter, ↑↓ to move, Enter to fill the Model field, Esc to keep it (the evren terms are shown first when the gateway asks for them).
- **`s` set default:** writes `provider` under `[app]` and switches the session to it. A profile becomes the default only if its provider can be built, so a missing SDK or a bad URL can never stop the next start.
- **`d` delete:** asks first; the default profile, the session's profile, a profile referenced by a project or user agent file, and the last profile cannot be deleted.

Saving the session's profile applies the change to the running session. The wizard rewrites only the edited `[llm.<name>]` table and the `provider` line: comments, ordering and every other section of `config.toml` stay as they are.

## Profiles and drivers

- **Profile Name:** A custom named section (e.g., `[llm.my_ollama]`). You can define as many profiles as you want.
- **Driver:** The underlying native SDK or adapter used by the profile (`ollama`, `openai`, `anthropic`, `google`, `deepseek`, or `glm`), see [Providers](PROVIDERS.md). Each driver guarantees full support for native tool calling and streaming.
- **Active Provider:** The `provider` setting under `[app]` determines which profile is currently active.
- **Chat Protocol:** Every driver uses native tool calling. For a model on Ollama that fails to trigger tools natively, `chat_protocol = "xml"` in its profile forces an XML-based fallback. The other drivers ignore this setting.

### Example: Running the Same Model via Different Drivers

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
max_context_tokens = 65536    # optional

# 2. Cloud Qwen via OpenAI driver (e.g., DeepInfra, Together)
[llm.qwen_cloud]
driver = "openai"
base_url = "https://api.deepinfra.com/v1/openai"
api_key = "sk-..."
model = "Qwen/Qwen2.5-Coder-32B-Instruct"
```

In the TUI, typing `/provider qwen_cloud` seamlessly switches from your local GPU to the cloud endpoint.

## Full Configuration Reference

```toml
config_version = "2.0"

[app]
provider = "my_local_ollama"  # Active provider profile name
verbose = false               # Show file contents after write + LLM debug
max_background_processes = 5  # Max concurrent background processes (1-20)
max_iterations = 0            # LLM calls per message before the loop stops (default 0 = unlimited)
# max_output_tokens = 8192    # Longest reply, for profiles without their own (default: the provider's limit)
prompt = "STANDARD"           # System prompt tier: MINIMAL, STANDARD, EXTENDED
tool_tags = ["core", "metadata"]  # Built-in tool tags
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

# --- Provider Profiles ---

[llm.my_local_ollama]
driver = "ollama"
base_url = "http://localhost:11434"
model = "qwen3-coder:latest"
max_context_tokens = 65536    # optional: sent as num_ctx, the context the model is loaded with
max_output_tokens = 8192      # optional: longest reply, sent as num_predict

[llm.openai_cloud]
driver = "openai"
base_url = "https://api.openai.com/v1"  # without it, the openai driver uses http://localhost:11434/v1
api_key = "sk-..."
model = "gpt-4o"

[llm.anthropic]
driver = "anthropic"
api_key = "sk-ant-..."
model = "claude-sonnet-5-5"

[llm.gemini]
driver = "google"
api_key = "AIza..."
model = "gemini-3.5-flash-lite"
request_timeout_seconds = 0   # seconds the stream may stay silent before the attempt is retried, and the most a lookup of the model's limits may take; 0 = no timeout (default)
max_concurrent_requests = 0   # requests this profile may have in flight at once, main chat and agents together; 0 = unlimited (default)

[llm.alibaba]                 # Qwen and others, see PROVIDERS.md for the addresses
driver = "openai"
base_url = "https://<workspace>.eu-central-1.maas.aliyuncs.com/compatible-mode/v1"
api_key = "sk-..."
model = "qwen4-max"
```

Both token limits are optional, and a profile without them runs with what its
provider allows, see [Context Management](CONTEXT_MANAGEMENT.md). For a local model,
choose `max_context_tokens` by the memory you have: if Ollama runs out of it,
lower the value.

## Reasoning Effort (`/effort`)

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

Set persistent defaults in LLM profiles. Individual [agent files](README_AGENTS.md) can override them.

```toml
[llm.openai]
driver = "openai"
reasoning_effort = "medium"

[llm.ollama]
driver = "ollama"
reasoning_effort = "high"
```

Omit an agent's `reasoning_effort` to inherit its profile, or set it to
`"default"` to clear an inherited effort. On Ollama, `"none"` maps to
`think = false`; an explicit effort overrides the legacy `think` setting.
Existing `think = true/false/"low"/"medium"/"high"` profile and agent settings
remain supported. OpenAI omits reasoning effort by default, preserving
compatibility with models and endpoints that do not support it.

## Logging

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

## Colour Scheme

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

## Small models and long prompts

ayder-cli is optimized for both large and small (local) LLMs:

- **Dynamic Tool Loading** — `tool_tags` defaults to `core` and `metadata`. Set additional built-in tags in config. `/plugin` controls installed plugins. The main session always has `agent` and `create_agent`.
- **Tiered Prompts**: Use `prompt = "MINIMAL"` in config for smaller models (7B-14B) to strip complex reasoning frameworks and improve follow-through.
- **Stable prompt prefix**: Between two summaries each request only adds to the one before, so a local server can reuse its prompt cache. See [Context Management](CONTEXT_MANAGEMENT.md).
- **Tool System Prompts**: Tool-specific prompt blocks (e.g., DBS instructions) are only injected when their tag is enabled, keeping the system prompt lean.

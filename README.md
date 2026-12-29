# ayder-cli

A multi-provider AI agent chat client for your terminal. ayder supports Ollama, Anthropic Claude, OpenAI, Gemini,
or any OpenAI-compatible API and provides an autonomous coding assistant with file system tools and shell access.

![ayder](https://raw.githubusercontent.com/ayder/ayder-cli/main/docs/cc.png)

## Why ayder-cli?

ayder-cli is a light, portable agent for your terminal. You choose the model, on your own machine or in the cloud, and it needs no IDE and no account of its own:

- **Multi-provider** -- switch between Ollama, Anthropic Claude, Gemini, or any OpenAI-compatible API with a single `/provider` command. Each provider has its own config profile. See [Providers](docs/PROVIDERS.md).
- **Fully local or cloud** -- run locally with Ollama, or connect to any cloud provider.
- **Agentic workflow** -- the LLM reads files, edits code, runs shell commands, and iterates autonomously with configurable iteration limits per message.
- **Multi-agent** -- [Dynamic Agents](docs/README_AGENTS.md) run background tasks with their own models and conversations. The main session collects results by run ID.
- **Long conversations** -- when a conversation reaches the model's limit, the model summarizes it and the task goes on. See [Context management](docs/CONTEXT_MANAGEMENT.md).
- **Textual TUI** -- a full-screen terminal interface whose chat view shows the model's reasoning, tool calls and agent runs as items, in order, next to the conversation (one line each until you expand them), with slash command auto-completion, permission toggles, and tool confirmation modals with diff previews.
- **Extensible** -- [plugins](docs/PLUGINS.md), [MCP servers](docs/MCP.md) and [skills](docs/SKILLS.md) add tools and instructions.

## Installation

Requires Python 3.12+. Works best with [uv](https://docs.astral.sh/uv/#highlights).

```bash
uv tool install ayder-cli        # or: pip install ayder-cli
```

This includes the OpenAI, Ollama and DeepSeek drivers. Claude, Gemini and GLM are optional
extras, for example `uv tool install "ayder-cli[anthropic]"`, or `[all]` for all three. See
[Supported providers](docs/PROVIDERS.md#supported-providers).

For a development build:

```bash
git clone https://github.com/ayder/ayder-cli.git
cd ayder-cli

# Install in development mode
python3.12 -m venv .venv
source .venv/bin/activate
uv pip install -e .

# Or as a uv tool (always on the path)
uv tool install -e .
```

## Quick start

With a local model on Ollama:

```bash
# Ollama's own default context can be too small for ayder's first prompt
OLLAMA_CONTEXT_LENGTH=65536 ollama serve

# in another terminal
ollama pull qwen3-coder
```

Then start ayder in your project:

```bash
ayder
```

On the first run a wizard opens in which you set up a provider, local or cloud. `/config`
opens it again at any time, `/provider` switches between your profiles, `/model` between the
models of one, and `/help` lists every command.

ayder also runs without the TUI:

```bash
# Execute a single command and exit
ayder "create a hello.py script"

# Pipe input, and let the tools write files (-w) and run commands (-x) without asking
echo "fix the failing test" | ayder --stdin -w -x
```

Reading tools run without asking. Every other tool call needs your confirmation, unless a
[permission flag](docs/USAGE.md#tool-permissions--r-w-x--http) approves its category. File
tools are limited to your project, the session's scratch directory and the directories you
add. You may also prefer to run ayder-cli in a container for additional security.

## Documentation

Online: [github.com/ayder/ayder-cli/tree/main/docs](https://github.com/ayder/ayder-cli/tree/main/docs)

| Page | What is in it |
|------|---------------|
| [Providers](docs/PROVIDERS.md) | Supported providers and extras; setup of Ollama, cloud providers, Alibaba Cloud (Qwen) and evren; `/model` |
| [Configuration](docs/CONFIGURATION.md) | The config wizard, profiles, every setting, reasoning effort, logging, colours |
| [Usage](docs/USAGE.md) | Command line, exit codes, permissions, slash commands, shortcuts, tasks |
| [Context management](docs/CONTEXT_MANAGEMENT.md) | How long conversations are summarized, and your own limits |
| [Tools](docs/TOOLS.md) | The built-in tools, their sandbox, `fetch_web`, adding a tool |
| [Agents](docs/README_AGENTS.md) | Agent files, delegation, worktrees, and an [example with nine roles](docs/README_AGENTS.md#optional-workflow-example) |
| [Skills](docs/SKILLS.md) | Instructions the model loads on demand |
| [MCP servers](docs/MCP.md) | Connecting tools over the Model Context Protocol |
| [Plugins](docs/PLUGINS.md) | Installing, updating and writing plugins |
| [Ollama guide](docs/README_OLLAMA.md) | Tool-call compatibility of Ollama models |

## License

MIT

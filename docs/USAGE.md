# Usage

```bash
# Start (launches TUI by default)
ayder

# Or run as a module
python3 -m ayder_cli
```

## Command Mode (Non-Interactive)

```bash
# Execute a single command and exit
ayder "create a hello.py script"

# Read from file
ayder -f instructions.txt

# Read the prompt from a pipe
echo "create a test.py file" | ayder --stdin

# Read context from a pipe, with a question about it
git diff | ayder --stdin "review this change"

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

## Task Commands (CLI Mode)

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

## Tool Permissions (-r/-w/-x/--http)

Read tools are approved by default. Permission flags grant additional access for the session.

| Flag | Category | Built-in tools |
| ---- | -------- | -------------- |
| `-r` | Read | `file_explorer`, `read_file`, `search_codebase`, `get_project_structure`, `skill`, `agent`, `create_agent` (session) |
| `-w` | Write | `file_editor`, `create_agent` (save), `context`, `note`, `task`, `manage_environment_vars` |
| `-x` | Execute | `bash`, `background_process` |
| `--http` | Web/Network | `fetch_web` |

Installed plugins extend these categories (e.g. `python_editor` → write, virtualenv tools → execute, `dbs_tool` → web).

```bash
# Auto-approve read-only tools
ayder -r

# Auto-approve read and write tools
ayder -r -w

# Auto-approve reads, writes and command execution
ayder -r -w -x

# Allow web tools without prompts
ayder -r --http

# Combine with other flags
ayder -r -w "refactor the login module"
echo "fix the bug" | ayder --stdin -r -w -x
```

## Slash Commands

| Command | Description |
| ------- | ----------- |
| `/help` | List the slash commands (Ctrl+H for keyboard shortcuts) |
| `/provider` | Switch LLM provider (interactive selector or direct name) |
| `/config` | Config wizard: add, edit or delete provider profiles and set the default |
| `/model` | List available models or switch model (e.g., `/model qwen3-coder`) |
| `/effort` | Pick reasoning effort or set it directly (e.g., `/effort high`) |
| `/plugin` | List installed plugins or toggle a plugin for this session |
| `/addir [path]` | List [additional directories](USAGE.md#additional-directories) or add one |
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
| `/clear` | Start over: end what runs, drop queued prompts and the agents' conversations, and clear the conversation. It is saved first as the `latest-context-before-clear` context slot |
| `/compact` | Replace what the model is sent of the conversation with a summary. Agents and their results are not affected. |
| `/context [stats]` | Show the last reply as the server counted it, the limits and who named them, and the summaries so far |
| `/context list` | List saved context slots |
| `/context save <name>` | Summarize conversation and save it to a named context slot (no clear) |
| `/context load <name>` | Load a saved context slot and restore it |
| `/quota` | evren profiles only (listed only there): show concurrent requests and the token quota |
| `/archive-completed-tasks` | Move completed tasks to `.ayder/task_archive/` |
| `/agent` or `/agent list` | Open the picker or list agents, sources and kept conversations |
| `/agent <name> <task>` | Start a background run |
| `/agent stop <name>` | Stop that agent's runs (`cancel` is an alias) |
| `/agent destroy <name>` | Stop runs, release the agent's contexts and remove its session definition |
| `/rename <name>` | Rename this session's messaging handle |

## Keyboard Shortcuts

ayder runs full-screen. When you quit, the terminal is restored and the session
is saved; continue it later with `ayder --resume <id>`.

| Shortcut | Action |
| -------- | ------ |
| `Ctrl+Q` | Quit |
| `Ctrl+X` | Cancel current operation |
| `Ctrl+C` | Copy selected text; cancel the current operation when nothing is selected |
| `Ctrl+L` | Redraw the screen; `/clear` starts the conversation over |
| `Ctrl+O` | Expand or collapse every tool and agent item in the chat |
| `Ctrl+T` | Show the full reasoning in every thinking box, or the last few lines |
| `Ctrl+G` | Expand or collapse every agent item |
| Drag | Select text in the chat, including assistant replies; `Ctrl+C` copies it through OSC 52, which needs the terminal's clipboard access (Terminal.app has none) |
| `Esc` | Clear the selection; cancel a summary, or a turn that still waits for the model's limits, so its prompt is never sent |
| `Shift` + drag | The terminal's own selection (Option in iTerm2 and Terminal.app) |
| `Ctrl+P` | Command palette; **Theme** switches the colour scheme for this session |
| `PageUp` / `PageDown` | Scroll chat view |
| `Tab` | Auto-complete slash commands |

## Additional directories

Only you can use `/addir` in the TUI. For example, `/addir ../shared` adds an
existing directory and its descendants to the session's file tools. The project
root stays the same. The same read and write permissions apply throughout.
A link cannot grant access to a target outside the allowed trees.

`/addir` alone lists the added paths. `ayder --resume <id>` restores the
saved directories that are still available and reports any it cannot restore.

## Modes

### Default mode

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
> /implement 1      # Implement TASK-001
```

# Tools

Each tool has an OpenAI-compatible JSON schema so models that support function calling can use them natively. For models that don't, ayder-cli also parses a custom XML-like syntax (`<function=name><parameter=key>value</parameter></function>`) as a fallback.

- **Path sandboxing** — `ProjectContext` limits file tools to the project, session scratch space and [directories you add](USAGE.md#additional-directories). The system prompt identifies the session's private scratch directory under `/tmp/ayder-<uid>/`. Agent runs have their own scratch subdirectories.
- **Safe mode** (TUI): Blocks `file_editor`, `bash`, `background_process`, and `fetch_web`.
- **Confirmation** — reading tools run without asking; every other call needs your confirmation before it runs. The [permission flags](USAGE.md#tool-permissions--r-w-x--http) approve whole categories.

## Built-in tools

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

The main session also has the two [agent tools](README_AGENTS.md), `agent` and `create_agent`.

### `fetch_web`

By default, `fetch_web` uses the Chrome profile via `curl_cffi` and accepts `impersonate=none` to opt out.
HTML is returned as text by default, with `parse=false` for the raw body and `links=true` to include link URLs.
Cookies: `cookies=private` (the default) keeps a cookie jar per agent, `cookies=session` shares one jar between the main agent and its sub-agents, and `cookies=none` sends no stored cookies and keeps none.
A body over `max_content_chars` (or over the 65,535-character result limit) is saved to the session's scratch directory instead of being cut: the result gives the file and its size. `save_to` writes any body to a file there (relative to the agent's own scratch directory, or an absolute path inside the session's), with `overwrite` and `preview_chars`. Extracted text is saved as UTF-8 and other bodies as their bytes. `timeout_seconds` defaults to 60, and results show the elapsed time.
Pages rendered by JavaScript require a browser MCP server.

## Plugin tools

`python_editor`, `dbs_tool`, virtualenv tools, and MCP integrations ship as optional plugins in the [ayder/ayder-plugins](https://github.com/ayder/ayder-plugins) repo (see [Plugins](PLUGINS.md)). Once installed they are auto-discovered exactly like built-ins.

## Adding a tool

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

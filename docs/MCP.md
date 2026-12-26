# MCP servers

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

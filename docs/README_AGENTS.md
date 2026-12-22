# Dynamic Agents

An agent is a named role that can take a task in the background. Every main
session has two tools, `agent` and `create_agent`, even in an empty project
or with restrictive `tool_tags`. They work in the TUI, one-shot commands and
task runs. Child agents have neither tool, so delegation stops one level down.

## Try a read-only reviewer

Save this as `.ayder/agents/reviewer.md` in your project.

```markdown
---
description = "Review a change for regressions"
tools = ["read_file", "file_explorer", "search_codebase"]
---
Review the named files. Explain each regression with a path, a line number
and an input that would trigger it. List any assumptions you could not check.
```

Run `ayder agent list` from the project, then start `ayder`. In the TUI,
`/agent` opens a picker and `/agent list` shows roles, problems and kept
conversations. Try `/agent reviewer Check src/parser.py for empty-input bugs`.
The run appears in the chat. Ctrl+G expands agent items.

To delegate through the main model, ask it to have the reviewer check a file
and summarize the findings. The built-in `agentic-usage` skill explains how
to combine calls. It follows the main session's ordinary skill settings.
An explicit list must include it, and filtering out `skill` hides its catalog.
Even a customized copy is unavailable to child agents.

## Which definition runs?

The filename without `.md` is the name. It can contain ASCII letters, digits,
underscores and hyphens. The commands `list`, `stop`, `cancel` and `destroy`
are reserved. ayder looks directly in each folder, without recursing.

| Priority | Source | Where it lives |
| --- | --- | --- |
| 1 | `project` | `.ayder/agents/` under the project root |
| 2 | `user` | `~/.ayder/agents/` across projects |
| 3 | `session` | A role created in the current conversation or restored on resume |

Listings and new calls reread the files. Only the first definition of each
name appears. Even a malformed file or a missing profile claims the name.
Fixing or removing that file changes the next lookup. A queued run keeps
the definition accepted at dispatch. A kept conversation whose role has
disappeared still shows its owner with a missing-file problem and no source.

A missing folder is normal. An inaccessible user folder produces a warning
and leaves project and session roles usable. An inaccessible project folder
blocks calls and creation. A shared directory counts once as project.
Directory links must stay inside their respective roots, and file links must
stay inside the agents folder.

### File format

A plain Markdown file is a role prompt. An optional TOML header starts and
ends with `---` on separate lines, starting at line one. The body supplies
the system prompt. The header accepts the following fields.

| Field | Meaning |
| --- | --- |
| `description` | Short listing text. Omission displays `(no description)` and keeps the role prompt private. |
| `provider` | Profile name from the active config, including a config selected with `-c`. Defaults to the session provider. |
| `model` | Overrides the selected model for this role. |
| `tools`, `deny_tools` | Tool name patterns, applied in that order. |
| `context` | `"temp"` by default, or `"preserved"` for follow-ups. |
| `max_context_tokens` | The longest context to use. Ollama loads the model with it. Defaults to the profile's setting, or else the model's own context. |
| `max_output_tokens` | The longest reply. Defaults to the profile's setting, then to `[app]`, or else the provider's limit. |
| `temperature` | Accepted, but no driver sends it yet. |
| `max_iterations` | Model calls per run. Omitted or zero means unlimited, independent of `[app]`. |
| `think` | Boolean or thinking level. `thinking` is an alias. |
| `reasoning_effort` | Provider-specific effort. `"default"` clears an inherited effort. |
| `skills` | List of names or `"none"`. Otherwise the provider profile's setting applies, independent of `[app].skills`. |

An older file's `num_ctx` is ignored. Two agents that use one Ollama model with
different `max_context_tokens` make the server load it again for each other.

Keep `driver`, `base_url` and `api_key` in the provider profile. The wizard
protects profiles referenced by readable headers in either folder, even
under a shadowing project file. Session roles do not prevent deletion.

### Tool access

Omitting `tools` allows the available inventory and shows `"all"` in the
model's list. A list restricts access to matches, and `[]` selects no ordinary
tools. Names are case-sensitive. Only `*` is a wildcard. For example,
`tools = ["read_*", "search_codebase"]` includes matching read tools.
`deny_tools` removes matches even when allowed. An unmatched allow pattern
can produce a warning. An explicit list of built-in names also excludes plugin tools.

At run start ayder takes the enabled tools and session grants into account.
An agent cannot open a confirmation dialog to obtain a missing grant.
Agents can reach [directories you added](../README.md#additional-directories)
under the same session permissions.

### Create a role during a session

The main model can create a role and send its first assignment in one call.

```text
create_agent(name="reader", description="Trace imports",
             system_prompt="Trace the import path and cite files.",
             tools=["read_file", "search_codebase"], task="Trace cli.py")
```

The role inherits the session profile and model. The optional `provider`
and `model` fields override those defaults. Its default context is `temp`.

`replace=true` redefines a visible session role. With write permission,
`save=true` creates a new project file. It cannot write to a shared project and user folder. Neither
option overwrites an existing file or takes a name reserved by a missing
owner. The optional task runs after creation, so a refused dispatch can
still leave a usable role.

## Runs and conversations

`agent(action="list")` includes the available profiles, permission flags
and roles. A call needs the exact name and either a task description or a
`task_id`. A task ID embeds the matching file from `.ayder/tasks/`. A
missing task stops dispatch. With both arguments, `task` adds instructions.

```text
agent(action="call", name="reviewer", task="Check the parser", context="preserved")
agent(action="status")
agent(action="read_result", run_id=1, wait=true)
```

The **run ID** identifies one assignment. Use the ID from the reply.
`status` shows runs in the current conversation generation. `/clear` starts a
new one, and so does a change of the skills or plugins in use. A summary of the
chat does not: the agents go on, and their results stay to be read.

`read_result` collects the final answer, assignment details and any error or saved
`note_path`. It returns immediately unless `wait=true`. The default wait
is 60 seconds. An expired wait can return `queued` or `working` while the
run continues. On `call`, `timeout_s` instead overrides `[app].agent_timeout`
(default 600 seconds). `[app].max_concurrent_agents` defaults to five.
Extra work queues.

The **context ID** identifies a kept conversation. A fresh preserved call
returns one. A temporary run discards its conversation when it ends.
Passing `context_id` resumes that history with the same agent or lets a
different agent join it. Each call uses the current role prompt. When the
author changes, the new agent sees who wrote the previous assistant turns.
Calls on one context run in order. Separate contexts can run concurrently.

### When a conversation gets long

An agent's conversation follows the [same rules](../README.md#context-management)
as the main one, with the limits of its own model. When the next request would not
fit, the agent's model writes a summary, and the run goes on from it. Its summaries
count towards `max_iterations`.

`agent(action="list")` and the picker show the size of each kept conversation in
tokens. `~` marks an estimate, and `—` stands until the server has counted one. The
main model can have idle conversations summarized between two runs.

```text
agent(action="compact", name="reviewer", context_id="a1b2-c3d4")
agent(action="compact", name="reviewer")
```

The first form names one conversation, the second takes every one the agent has a
share in. The agent's own model writes the summary, as it would in its next run.
The reply names the size before and after for each. One that is in use is left as
it is and listed under `failures` with the reason, and so is one whose first
summary fails or whose checkout is gone. A long conversation is summarized in
pieces. When a later one fails, those before it stay, and `failures` says how far
it came and why it stopped. The next `compact` goes on from there. The summary is
made while the call waits: cancelling the turn cancels it.

### Reading an outcome

| Observation | Meaning |
| --- | --- |
| `done` | The run finished. Check the deliverable against `task_id` and `task_preview` for relevance. |
| `refused` | The agent declined the assignment. |
| `permission_denied` | The result lists blocked operations and the missing grants. |
| `error_kind="provider"` | A provider failure blocks new calls to that name until the next user input. |
| `error_kind="run"` | A run failure leaves the name available for another assignment. |
| `timeout` or `cancelled` | The run reached its limit or was stopped. Earlier tool calls may have made changes. |

Every child has a private `report_outcome` tool for recording `refused` or
`error` with a reason before its final message. This tool and the two
main-session tools are reserved names in allow and deny lists.

## Branch work and cleanup

Without a branch, runs share the project directory. In a Git repository,
`branch_name` selects a separate worktree. A missing branch starts at
`base_branch` or the detected default branch. An existing branch keeps
its tip. A checkout elsewhere can prevent dispatch. One context owns a
branch at a time. A context stays where it began, so a follow-up inherits
its location and rejects a conflicting branch. Worktree runs exclude
project skills, project plugins and project MCP servers.

A branch result can include `commits` (count), `uncommitted` (paths) and
`worktree_path`. A preserved context keeps its checkout. A clean temporary
checkout is removed. A temporary branch run with no new commit
can report `error` even when edits succeeded. If edits remain, the folder is
kept for recovery. In the reported folder, `git status` lists changed and
untracked paths. Check the edits with `git diff` and `git diff --cached`.

A `worktree_state` of `pending` means a tool is still settling. `unknown`
means Git could not measure the changes. `not_started` means the run never
entered the checkout. Missing measurements give no assurance of a clean tree.

**Save outstanding work before releasing the last owner or quitting.**
Both operations can remove the checkout and its uncommitted files.
Committed changes remain on the branch.

- `agent(action="stop", run_id=1)` interrupts one run. Using `name` instead
  stops all runs for that role, as does `/agent stop <name>`. Queued runs
  cancel immediately. Running tools can finish after the stop request.
- `agent(action="destroy", name="reviewer", context_id="a1b2-c3d4")`
  stops that owner's runs in the conversation and releases its share.
  Other owners keep the history. The last release removes it and its scratch.
- Omitting the ID, or using `/agent destroy <name>`, releases every share
  for that name and removes its session definition. Agent files survive.

On TUI exit, ayder settles runs and saves kept conversations, with their
summaries, and session roles with the session. `ayder --resume <id>` restores
them. A restored branch claim gets a fresh checkout on the next call.

## Moving from 2.5.x

The `--agent` flag and built-in pipeline are gone. Ordinary sessions have
both tools. Older saves keep their grants and custom system prompt, but the
old mode flag is ignored. The retired `AGENTIC` setting falls back to
`STANDARD`. Read access is the default. Grant write, command execution and
HTTP access explicitly with `-w`, `-x` and `--http` as needed.

Legacy `[agents.*]` tables are ignored at runtime. Import once from the
selected config. These commands are alternatives.

```sh
ayder agent import                       # all roles, user-wide
ayder agent import reviewer              # one role, user-wide
ayder -c ./old.toml agent import --project  # all roles, this project
```

Import leaves the config unchanged. It writes to `~/.ayder/agents/` by default
or `.ayder/agents/` under the project with `--project`. Existing files are skipped
unless `--force` replaces them. Only the selected folder is changed.
Legacy tool selections are dropped, so review the files before dispatch.
Move connection settings to profiles and correct any reported invalid
entries. `ayder agent list` shows the files visible from this project.

`/plugin` now lists installed plugins only. `/compact` leaves the agents alone,
whether they are idle, working or queued.

## Optional workflow example

This is one way to build a delivery workflow. You choose the roles, order,
review criteria and who may merge. ayder enforces no pipeline.

From the ayder-cli repository root, copy the [nine role files](agents/)
to a project. The commands leave existing files alone.

```sh
project=/path/to/project
mkdir -p "$project/.ayder/agents"
cp -n docs/agents/*.md "$project/.ayder/agents/"
cd "$project"
ayder agent list
ayder -w -x
```

The [example config](config.toml.example) defines `ollama_cloud` for eight
roles and `ollama_local` for `junior_coder`. Change each file's `provider`
to a profile you have and adjust or remove the pinned `model` to suit it.
In the TUI, `/agent list` confirms the winning sources and models.

1. **Specify.** `pm_spec` turns the request into acceptance criteria.
   `pm_review` checks them for gaps. The main session records the approved
   specification and passes it to `architect`.
2. **Plan.** `architect` proposes interfaces and a task breakdown.
   `architect_review` checks dependencies and coverage. These roles are
   read-only. The main session creates task files with the `task` tool
   and tracks their status in `/tasks`.
3. **Build.** Two independent tasks can start on separate branches from
   the same base. Here `main` already exists. The IDs below illustrate
   one session. Substitute the IDs returned by each call. The junior role suits a
   small change that fits the local model.

   ```text
   agent(action="call", name="senior_coder", task_id="TASK-003",
         branch_name="agent/parser", base_branch="main", context="preserved")
   agent(action="call", name="junior_coder", task_id="TASK-004",
         branch_name="agent/help", base_branch="main", context="preserved")
   agent(action="read_result", run_id=1, wait=true)
   agent(action="read_result", run_id=2, wait=true)
   ```

4. **Test and review.** Suppose the parser call returned context ID
   `a1b2-c3d4`. The QA engineer can add tests in that checkout and the
   reviewer can read the changed files. The main session handles task
   updates because `qa_engineer` excludes `task`.

   ```text
   agent(action="call", name="qa_engineer", context_id="a1b2-c3d4",
         task_id="TASK-003", task="Add regression tests and commit them")
   agent(action="read_result", run_id=3, wait=true)
   agent(action="call", name="code_reviewer", context_id="a1b2-c3d4",
         task="Review the parser and its regression tests against TASK-003")
   agent(action="read_result", run_id=4, wait=true)
   ```

5. **Accept.** After the same checks on the help branch, the authorized
   integrator combines the approved commits in dependency order and runs
   the suite. `acceptance_gate` compares the evidence with each criterion
   and returns a verdict. This read-only role cannot merge or run tests.
   Any failed criterion can go back to its owner.

Once the commits and any remaining edits are safe, each owner can release
its share. For the parser checkout that means `senior_coder`, `qa_engineer`
and `code_reviewer`, each with the parser context ID. The final release
frees the branch for another checkout.

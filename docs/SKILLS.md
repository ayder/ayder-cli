# Skills

A skill is a directory with a `SKILL.md` file, optionally starting with
`name:` and `description:` frontmatter. ayder looks in three places, and a
later one overrides an earlier one with the same name:

1. built-in skills in `~/.ayder/builtin/skills/`, managed by ayder and
   replaced on upgrade; to customize one, copy it to `~/.ayder/skills/<name>/`
2. your skills in `~/.ayder/skills/<name>/`
3. project skills in `<project>/.ayder/skills/<name>/`

Installed plugins add their own skills (see [Plugins](PLUGINS.md)): a plugin's
`skills/<name>/` folder is the skill `plugin:<name>`, listed with the source
`plugin:<plugin-name>`. The `plugin:` prefix is reserved for them: a user or
project skill folder named `plugin:…` is listed with a problem and never read.
A plugin's skills are offered while one of its tags is enabled (`/plugin`); a
plugin that has skills but no tools offers them always.

`development-workflow` covers plans, approval and task tracking.
`agentic-usage` covers delegation, shared conversations and branch worktrees
in the main session. A tag filter that hides `skill` also hides its catalog.
When available, the tool lists enabled skills in the system prompt under
`### Skills`. The `skills` setting controls that selection.

| `skills` | Enabled skills |
|---|---|
| not set | the built-in skills, including your or the project's copy of the same name, and the skills of enabled plugins |
| `"none"` or `[]` | none: no skill tool, no catalog |
| `["a", "b"]` | exactly these names, from any layer; a plugin skill is named `plugin:<name>` |

The main session reads `[llm.<provider>].skills`, then `[app].skills`. An
agent reads `skills` from its file, then its provider profile. It ignores
`[app].skills`. The `/skill` command loads any discovered skill, including project
skills that are not in the catalog.

The model loads one with `skill(action="load", name=...)`; the instructions
come back as the tool result, so the conversation's earlier messages (and the
provider's KV cache) are unchanged. Several skills can be active; other files
in a skill's directory are read on demand with `skill(action="read")`.
A skill directory or `SKILL.md` that links outside its skills directory is
listed but never read or loaded; copy the skill instead of symlinking it.
A loaded skill stays active until it is unloaded: a summary carries its text as it
was loaded. A skill that would leave no room for a prompt is not loaded, and the
chat says why.

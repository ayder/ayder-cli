# Plugins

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

How sources, refs and tags are resolved, and the naming rules a plugin repository should follow, are in [PLUGIN_GITHUB_SOURCES.md](PLUGIN_GITHUB_SOURCES.md).

A name that is also a folder in the current directory installs that local folder; write `./name` or a path to be explicit.

Plugins can also be hosted in any public GitHub repository — point `ayder plugin install` at any repo or subdirectory containing a `plugin.toml`, or at a `/tree/<branch-or-tag>/<path>` URL to install from that branch or tag:

```bash
ayder plugin install https://github.com/<owner>/<repo>/tree/<ref>/<plugin-dir>
```

An install copies the plugin's folder without links, its top-level `tests/`, `.git/`, `.venv/` and Python or tool caches; a GitHub install downloads one archive of the commit. A plugin holds no links (see [PLUGIN_GITHUB_SOURCES.md](PLUGIN_GITHUB_SOURCES.md)).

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
`plugin:<name>` (see [Skills](SKILLS.md)); `plugin.toml` declares nothing for
them. A plugin with a `skills/` folder may omit `[tools]` and ship skills only.
Two plugins may not ship a skill of the same name: the plugin loaded later
(global plugins before project plugins, each in folder-name order) is not
loaded, and a warning names both.

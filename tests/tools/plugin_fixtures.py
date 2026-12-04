"""Real plugin folders for plugin-skill tests (GitHub #20).

``write_plugin`` writes what ``ayder plugin install`` leaves on disk: a
``plugin.toml``, a definitions module with one tool (or none), an
implementation module and ``skills/<name>/SKILL.md`` folders.
"""

from __future__ import annotations

from pathlib import Path


def module_stem(name: str) -> str:
    """The Python-safe stem a plugin's modules and tool are named after."""
    return name.replace("-", "_")


def tool_name(name: str) -> str:
    """Name of the one tool ``write_plugin`` gives the plugin ``name``."""
    return f"{module_stem(name)}_tool"


def skill_description(plugin: str, skill: str) -> str:
    return f"{skill} from {plugin}"


def write_plugin(
    root: Path,
    name: str,
    *,
    tags: tuple[str, ...] = (),
    skills: tuple[str, ...] = (),
    system_prompt: str | None = None,
    tools: bool = True,
    raises: bool = False,
    version: str = "1.0.0",
    dependencies: dict[str, str] | None = None,
) -> Path:
    """Write the plugin ``name`` under ``root`` and return its folder.

    ``tools`` False omits ``[tools]`` (a skills-only plugin). ``raises`` makes
    the definitions module raise on import, as a broken plugin does.
    ``dependencies`` writes a ``[dependencies]`` table; the tool's module is
    imported only when the tool is called, as a lazy plugin's dependency is.
    """
    plugin_dir = Path(root) / name
    plugin_dir.mkdir(parents=True)
    stem = module_stem(name)
    toml = (
        "[plugin]\n"
        f'name = "{name}"\n'
        f'version = "{version}"\n'
        "api_version = 1\n"
        f'description = "{name} plugin"\n'
        'author = "test"\n'
    )
    if dependencies:
        toml += "\n[dependencies]\n" + "".join(
            f'"{dist}" = "{spec}"\n' for dist, spec in dependencies.items()
        )
    if tools:
        toml += f'\n[tools]\ndefinitions = "{stem}_defs.py"\n'
        body = "raise RuntimeError('broken plugin')\n" if raises else ""
        prompt = f"    system_prompt={system_prompt!r},\n" if system_prompt else ""
        (plugin_dir / f"{stem}_defs.py").write_text(
            "from ayder_cli.tools.definition import ToolDefinition\n"
            f"{body}\n"
            "TOOL_DEFINITIONS = (\n"
            "  ToolDefinition(\n"
            f"    name={tool_name(name)!r},\n"
            f"    description='Tool of {name}',\n"
            "    parameters={'type': 'object', 'properties': {}},\n"
            f"    tags={tuple(tags)!r},\n"
            f"    func_ref='{stem}_impl:run',\n"
            f"{prompt}"
            "  ),\n"
            ")\n",
            encoding="utf-8",
        )
        (plugin_dir / f"{stem}_impl.py").write_text(
            "from ayder_cli.core.result import ToolSuccess\n\n"
            f"def run():\n    return ToolSuccess('ran {name}')\n",
            encoding="utf-8",
        )
    (plugin_dir / "plugin.toml").write_text(toml, encoding="utf-8")
    for skill in skills:
        skill_dir = plugin_dir / "skills" / skill
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\ndescription: {skill_description(name, skill)}\n---\n"
            f"Use the tools of {name}.\n",
            encoding="utf-8",
        )
    return plugin_dir


def record_install(plugins_dir: Path, name: str, *, version: str, source: str,
                   source_type: str = "local", **extra) -> None:
    """Add ``name`` to ``plugins_dir/plugins.json`` as ``ayder plugin install`` does.

    ``extra`` adds fields such as ``ref``; without it the entry has the shape
    installs had before 2.5.12.
    """
    import json

    manifest = Path(plugins_dir) / "plugins.json"
    data = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {"plugins": {}}
    data["plugins"][name] = {
        "version": version,
        "api_version": 1,
        "source": source,
        "source_type": source_type,
        "installed_at": "2026-12-01T00:00:00+00:00",
        "commit_sha": None,
        **extra,
    }
    Path(plugins_dir).mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(data, indent=2), encoding="utf-8")

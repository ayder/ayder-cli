"""Plugin manager — install, uninstall, update, list, and load external plugins."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
from typing import Any, Callable
from urllib.parse import quote

from ayder_cli.core.skills import LoadedPlugin, SkillInfo, plugin_skills
from ayder_cli.log import get_logger
from ayder_cli.tools.plugin_api import check_api_compatibility
from ayder_cli.tools.plugin_github import (
    parse_github_url,
    download_plugin,
)

logger = get_logger("plugin")

# Plugin directories
GLOBAL_PLUGINS_DIR = Path.home() / ".ayder" / "plugins"
PROJECT_PLUGINS_DIR_NAME = ".ayder/plugins"
OFFICIAL_PLUGIN_REPO = "https://github.com/ayder/ayder-plugins"
# Left out of every install: ayder loads only the definitions module
# plugin.toml names, what it imports, and skills/. Links are left out too:
# a plugin holds none (docs/PLUGIN_GITHUB_SOURCES.md §1).
PLUGIN_INSTALL_EXCLUDES = (  # at any depth
    ".git", ".venv", "__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache",
)
PLUGIN_INSTALL_TOP_EXCLUDES = ("tests",)  # in the plugin's own folder only
# MCP is built in; the old plugin of this name loads nothing.
LEGACY_MCP_PLUGIN = "mcp-tool"


class PluginError(Exception):
    """Raised for plugin-related errors."""


class RefNotFoundError(PluginError):
    """No branch, tag or commit matches the ref a GitHub URL names."""


@dataclass(frozen=True)
class PluginManifest:
    """Parsed plugin.toml manifest."""

    name: str
    version: str
    api_version: int
    description: str
    author: str
    definitions_file: str
    dependencies: dict[str, str] = field(default_factory=dict)
    source_dir: Path | None = field(default=None)


def parse_plugin_toml(plugin_dir: Path) -> PluginManifest:
    """Parse and validate a plugin.toml file."""
    toml_path = plugin_dir / "plugin.toml"
    if not toml_path.exists():
        raise PluginError(f"plugin.toml not found in {plugin_dir}")

    with open(toml_path, "rb") as f:
        data = tomllib.load(f)

    plugin = data.get("plugin", {})

    # Validate required fields
    required = ("name", "version", "api_version", "description", "author")
    for field_name in required:
        if field_name not in plugin:
            raise PluginError(
                f"Missing required field '{field_name}' in plugin.toml"
            )

    if not isinstance(plugin["api_version"], int):
        raise PluginError(
            "api_version must be an integer in plugin.toml, "
            f"got {type(plugin['api_version']).__name__}"
        )

    tools = data.get("tools", {})
    # A plugin that ships skills/ may have no tools (definitions_file "").
    definitions_file = tools.get("definitions") or ""
    if not definitions_file and not (plugin_dir / "skills").is_dir():
        raise PluginError("Missing [tools] definitions in plugin.toml")

    dependencies = {
        str(k): str(v) for k, v in data.get("dependencies", {}).items()
    }

    return PluginManifest(
        name=plugin["name"],
        version=plugin["version"],
        api_version=plugin["api_version"],
        description=plugin["description"],
        author=plugin["author"],
        definitions_file=definitions_file,
        dependencies=dependencies,
        source_dir=plugin_dir,
    )


def read_plugins_json(plugins_dir: Path) -> dict[str, Any]:
    """Read the plugins.json manifest from a plugins directory."""
    manifest_path = plugins_dir / "plugins.json"
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    return {"plugins": {}}


def _write_plugins_json(plugins_dir: Path, data: dict[str, Any]) -> None:
    """Write the plugins.json manifest."""
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "plugins.json").write_text(
        json.dumps(data, indent=2), encoding="utf-8"
    )


def _refuse_linked_entry_points(source_dir: Path, manifest: PluginManifest) -> None:
    """An install leaves links out, so a linked plugin.toml or definitions
    module would install a plugin that cannot load: refuse it instead."""
    for name in ("plugin.toml", manifest.definitions_file):
        if name and (source_dir / name).is_symlink():
            raise PluginError(
                f"'{name}' is a link; a plugin holds no links. Put the file itself in the plugin's folder."
            )


def _keep_disabled(previous: dict[str, Any] | None, entry: dict[str, Any]) -> dict[str, Any]:
    """A reinstall keeps a plugin disabled."""
    if previous and previous.get("disabled"):
        entry["disabled"] = True
    return entry


def _get_plugins_dir(project_local: bool, project_path: Path | None = None) -> Path:
    """Get the appropriate plugins directory."""
    if project_local:
        if project_path is None:
            raise PluginError("project_path required for project-local install")
        return project_path / PROJECT_PLUGINS_DIR_NAME
    return GLOBAL_PLUGINS_DIR


def _validate_manifest(manifest: PluginManifest) -> None:
    """Validate API compatibility and builtin tag conflicts."""
    err = check_api_compatibility(manifest.api_version)
    if err:
        raise PluginError(err)
    builtin_tags = _get_builtin_tags()
    if manifest.name in builtin_tags:
        raise PluginError(
            f"Plugin name '{manifest.name}' conflicts with builtin tag"
        )


def _copy_plugin(source_dir: Path, target_dir: Path) -> None:
    """Copy a plugin folder to ``target_dir``, replacing what is there, without
    the excluded names and links.

    The copy goes to ``.installing/<name>`` beside it first, so a copy that
    fails leaves the installed version as it was. Discovery skips that folder:
    it holds no plugin.toml of its own.
    """
    any_depth = shutil.ignore_patterns(*PLUGIN_INSTALL_EXCLUDES)
    top = os.fspath(source_dir)

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(any_depth(directory, names))
        if directory == top:
            ignored.update(n for n in names if n in PLUGIN_INSTALL_TOP_EXCLUDES)
        ignored.update(n for n in names if os.path.islink(os.path.join(directory, n)))
        return ignored

    staging = target_dir.parent / ".installing" / target_dir.name
    shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(source_dir, staging, ignore=ignore)
    except OSError:  # shutil.Error too; a leftover from anything else is cleared above next time
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if target_dir.exists():
        shutil.rmtree(target_dir)
    staging.rename(target_dir)


def install_plugin_from_local(
    source_dir: Path,
    project_local: bool = False,
    project_path: Path | None = None,
    force: bool = False,
) -> PluginManifest:
    """Install a plugin from a local directory by copying."""
    manifest = parse_plugin_toml(source_dir)
    _validate_manifest(manifest)
    _refuse_linked_entry_points(source_dir, manifest)

    plugins_dir = _get_plugins_dir(project_local, project_path)
    target_dir = plugins_dir / manifest.name

    if target_dir.exists() and not force:
        raise PluginError(
            f"Plugin '{manifest.name}' already installed at {target_dir}. "
            "Use --force to overwrite."
        )

    # Copy plugin files. When the source IS the install target — e.g. reinstalling
    # an already-installed plugin from its own directory with --force, which the
    # missing-dependency warning recommends when no source is recorded — the files are
    # already in place. Skip the copy so we don't rmtree the source out from under
    # ourselves (the dependency reinstall + registry refresh below still run).
    if source_dir.resolve() != target_dir.resolve():
        _copy_plugin(source_dir, target_dir)

    # Update plugins.json
    data = read_plugins_json(plugins_dir)
    data["plugins"][manifest.name] = _keep_disabled(data["plugins"].get(manifest.name), {
        "version": manifest.version,
        "api_version": manifest.api_version,
        "source": str(source_dir.resolve()),
        "source_type": "local",
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "commit_sha": None,
    })
    _write_plugins_json(plugins_dir, data)

    logger.info("Installed plugin '{}' v{}", manifest.name, manifest.version)
    return manifest


UNREADABLE_REQUIREMENT = "unreadable requirement"


@dataclass(frozen=True)
class DependencyProblem:
    """A loaded plugin's declared dependency that the environment doesn't satisfy."""

    plugin: str
    requirement: str  # as declared, e.g. "zendriver>=0.18,<0.19"
    found: str  # "not installed", "installed <version>" or "unreadable requirement"
    root: Path  # the plugin's installed folder


def missing_dependencies(plugins: list[LoadedPlugin]) -> list[DependencyProblem]:
    """The declared dependencies of ``plugins`` that ayder's environment lacks.

    Reads each plugin's ``[dependencies]`` and checks the installed version of
    each distribution against its range. Installs nothing.
    """
    from importlib.metadata import PackageNotFoundError, version

    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    problems: list[DependencyProblem] = []
    for plugin in plugins:
        try:
            declared = parse_plugin_toml(plugin.root).dependencies
        except (PluginError, OSError, tomllib.TOMLDecodeError):
            continue  # it loaded, so its manifest was readable; nothing to check now
        for dist, spec in declared.items():
            requirement = f"{dist}{spec}"
            try:
                allowed = SpecifierSet(spec)
            except InvalidSpecifier:
                problems.append(
                    DependencyProblem(plugin.name, requirement, UNREADABLE_REQUIREMENT, plugin.root)
                )
                continue
            try:
                installed = version(dist)
            except PackageNotFoundError:
                problems.append(
                    DependencyProblem(plugin.name, requirement, "not installed", plugin.root)
                )
                continue
            if not allowed.contains(installed, prereleases=True):
                problems.append(
                    DependencyProblem(
                        plugin.name, requirement, f"installed {installed}", plugin.root
                    )
                )
    return problems


def recorded_source(plugin_dir: Path) -> str | None:
    """The source ``plugin_dir`` was installed from, as the ``plugins.json``
    beside it records; None when there's no readable record."""
    try:
        entry = read_plugins_json(plugin_dir.parent)["plugins"][plugin_dir.name]
        source = entry["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return None  # no record, or a file that isn't the manifest's shape
    return source if isinstance(source, str) and source else None


def reinstall_command(plugin_dir: Path) -> str:
    """The command that reinstalls ``plugin_dir`` from its recorded source.

    A project plugin's command takes ``--project`` and names the folder to run
    it in. Without a record the source is the placeholder ``<source>``.
    """
    source = recorded_source(plugin_dir)
    command = f"ayder plugin install {shlex.quote(source) if source else '<source>'} --force"
    plugins_dir = plugin_dir.parent
    if plugins_dir.resolve() == GLOBAL_PLUGINS_DIR.resolve():
        return f"`{command}`"
    project = plugins_dir.parent.parent  # <project>/.ayder/plugins
    return f"`{command} --project` (run in {shlex.quote(str(project))})"


def dependency_message(problems: list[DependencyProblem]) -> str:
    """One chat message naming each problem and, per plugin, the fixes."""
    lines = [
        "Plugin dependencies missing from ayder's environment — their tools "
        "will fail when called:"
    ]
    by_plugin: dict[Path, list[DependencyProblem]] = {}
    for problem in problems:
        by_plugin.setdefault(problem.root, []).append(problem)
    for root, found in by_plugin.items():
        lines += [f"- {p.plugin}: {p.requirement} ({p.found})" for p in found]
        requirements = " ".join(
            # uv would reject a requirement that doesn't parse: keep the placeholder
            '--with "<requirement>"' if p.found == UNREADABLE_REQUIREMENT
            else f'--with "{p.requirement}"'
            for p in found
        )
        lines.append(
            f"Fix: {reinstall_command(root)}, or keep them across ayder "
            f"reinstalls by adding `{requirements}` to the `uv tool install` "
            "command you use for ayder."
        )
    return "\n".join(lines)


def install_plugin_dependencies(dependencies: dict[str, str]) -> None:
    """Install a plugin's declared pip dependencies into ayder's OWN environment.

    Targets ``sys.executable`` explicitly so the packages land in the
    interpreter ayder actually runs from — including a uv-managed tool env
    (``~/.local/share/uv/tools/...``) — rather than whatever venv ``uv``/``pip``
    would otherwise auto-detect from the current working directory. That
    auto-detection is the bug that left the ``mcp`` dependency installed in the
    wrong place, so the ``mcp-tool`` plugin failed to import at startup.

    Strategy, in order:
      1. ``uv pip install --python <sys.executable> ...`` — targets the exact
         interpreter and works even when that env ships no ``pip`` (uv tool
         envs don't include pip).
      2. ``<sys.executable> -m pip install ...`` — fallback when the ``uv``
         binary isn't on PATH.

    A binary that isn't found (``FileNotFoundError``) falls through to the next
    strategy. A binary that runs and *fails* (non-zero exit) is a real install
    failure: it raises ``PluginError`` instead of silently retrying with pip.
    """
    if not dependencies:
        return

    import subprocess

    pkgs = [f"{name}{ver}" for name, ver in dependencies.items()]
    attempts = (
        ["uv", "pip", "install", "--python", sys.executable, *pkgs],
        [sys.executable, "-m", "pip", "install", *pkgs],
    )
    last_error: Exception | None = None
    for cmd in attempts:
        try:
            subprocess.run(cmd, check=True)
            return
        except FileNotFoundError:
            # Binary (e.g. uv) not on PATH — try the next strategy.
            continue
        except subprocess.CalledProcessError as exc:
            # The installer ran and failed — a genuine failure, not a missing
            # tool. Do not fall through to pip.
            last_error = exc
            break

    if last_error is not None:
        raise PluginError(
            f"Failed to install plugin dependencies {pkgs}: {last_error}"
        )
    raise PluginError(
        "Could not install plugin dependencies "
        f"{pkgs}: neither 'uv' nor 'pip' is available."
    )


def uninstall_plugin(
    name: str,
    project_path: Path | None = None,
) -> None:
    """Uninstall a plugin by name."""
    # Search global first, then project-local
    for plugins_dir in _search_plugin_dirs(project_path):
        target_dir = plugins_dir / name
        if target_dir.exists():
            shutil.rmtree(target_dir)
            data = read_plugins_json(plugins_dir)
            data["plugins"].pop(name, None)
            _write_plugins_json(plugins_dir, data)
            logger.info("Uninstalled plugin '{}'", name)
            return
    raise PluginError(f"Plugin '{name}' not found")


def set_plugin_disabled(
    name: str, disabled: bool, project_path: Path | None = None
) -> bool:
    """Record whether ``name`` is disabled: a disabled plugin is not loaded.

    Looks in the global folder first, then the project's, as uninstall does.
    Returns whether the record changed.
    """
    for plugins_dir in _search_plugin_dirs(project_path):
        data = read_plugins_json(plugins_dir)
        entry = data["plugins"].get(name)
        if entry is None:
            continue
        if bool(entry.get("disabled")) == disabled:
            return False
        if disabled:
            entry["disabled"] = True
        else:
            entry.pop("disabled", None)
        _write_plugins_json(plugins_dir, data)
        return True
    raise PluginError(f"Plugin '{name}' not found")


def is_disabled(plugins_dir: Path, name: str) -> bool:
    """Whether ``plugins_dir``'s record marks ``name`` disabled."""
    try:
        return bool(read_plugins_json(plugins_dir)["plugins"].get(name, {}).get("disabled"))
    except (OSError, ValueError, KeyError, AttributeError, TypeError):  # a hand-edited record
        return False


def project_plugins_dir(project_path: Path | None) -> Path | None:
    """The project's plugins folder, or None when there is no project or the
    folder is the global one (a project at the home folder)."""
    if project_path is None:
        return None
    folder = Path(project_path) / PROJECT_PLUGINS_DIR_NAME
    if folder.resolve() == GLOBAL_PLUGINS_DIR.resolve():
        return None
    return folder


def _search_plugin_dirs(project_path: Path | None = None) -> list[Path]:
    """Return plugin directories to search, global first."""
    project = project_plugins_dir(project_path)
    return [GLOBAL_PLUGINS_DIR] if project is None else [GLOBAL_PLUGINS_DIR, project]


def list_installed_plugins(
    project_path: Path | None = None,
) -> list[dict[str, Any]]:
    """List all installed plugins across global and project-local."""
    result = []
    for plugins_dir in _search_plugin_dirs(project_path):
        data = read_plugins_json(plugins_dir)
        scope = "global" if plugins_dir.resolve() == GLOBAL_PLUGINS_DIR.resolve() else "project"
        for name, info in data.get("plugins", {}).items():
            result.append({"name": name, "scope": scope, **info})
    return result


def detect_source_type(source: str) -> str:
    """Detect whether source is a GitHub URL or local path."""
    if source.startswith("https://github.com"):
        return "github"
    return "local"


def install_plugin_from_github(
    url: str,
    project_local: bool = False,
    project_path: Path | None = None,
    force: bool = False,
    expected_version: str | None = None,
) -> PluginManifest:
    """Install a plugin from a GitHub URL.

    With ``expected_version``, a plugin.toml of another version is refused
    before anything is installed.
    """
    source = parse_github_url(url)
    plugins_dir = _get_plugins_dir(project_local, project_path)

    # Download to temp directory first
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp) / "plugin"
        resolved = download_plugin(source, tmp_path)
        manifest = parse_plugin_toml(tmp_path)
        _validate_manifest(manifest)
        if expected_version is not None and manifest.version != expected_version:
            raise PluginError(
                f"{manifest.name} at tag {resolved.ref} is version "
                f"{manifest.version}, not {expected_version}; this repository "
                "tags each plugin as <plugin>-v<version>"
            )

        target_dir = plugins_dir / manifest.name
        if target_dir.exists() and not force:
            raise PluginError(
                f"Plugin '{manifest.name}' already installed. "
                "Use --force to overwrite."
            )

        _copy_plugin(tmp_path, target_dir)

    # Update plugins.json
    data = read_plugins_json(plugins_dir)
    data["plugins"][manifest.name] = _keep_disabled(data["plugins"].get(manifest.name), {
        "version": manifest.version,
        "api_version": manifest.api_version,
        "source": url,
        "source_type": "github",
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "commit_sha": resolved.commit_sha,
        "ref": resolved.ref,  # None: the default branch
    })
    _write_plugins_json(plugins_dir, data)

    logger.info("Installed plugin '{}' v{}", manifest.name, manifest.version)
    return manifest


def _is_bare_name(name: str) -> bool:
    """A plugin name rather than a URL or a path: no separators and no
    leading ``.`` or ``~``."""
    return (
        bool(name)
        and not any(sep in name for sep in ("/", "\\", ":"))
        and not name.startswith((".", "~"))
    )


def resolve_plugin_source(source: str) -> str:
    """The source to install from: an official name, as ``name`` or
    ``name@ref``, becomes its URL in the official repo.

    An existing file or folder named ``source`` stays a local path (D6).
    """
    if Path(source).exists():
        return source
    name, at, ref = source.partition("@")
    if not _is_bare_name(name):
        return source
    if not at:
        return f"{OFFICIAL_PLUGIN_REPO}/{quote(name)}"
    if not ref:
        raise PluginError(f"Missing ref after '@' in '{source}'")
    return f"{OFFICIAL_PLUGIN_REPO}/tree/{quote(ref)}/{quote(name)}"


def shadowed_folder_notice(source: str) -> str | None:
    """The line `ayder plugin install` prints when ``name@ref`` goes to GitHub while a
    folder ``name`` sits in the working directory, else None."""
    if Path(source).exists():
        return None
    name, at, ref = source.partition("@")
    if not (at and ref and _is_bare_name(name) and Path(name).exists()):
        return None
    return f"Installing {name} from GitHub at {ref}; ./{name} is not used."


_RELEASE_REF = re.compile(r"v(\d+(?:\.\d+)*)")  # name@v1.2.0 (D9)


def _install_release(
    name: str,
    ref: str,
    version: str,
    project_local: bool,
    project_path: Path | None,
    force: bool,
) -> PluginManifest:
    """``name@v<version>``: the per-plugin tag ``<name>-v<version>`` (R4),
    else the tag as written; either must hold that version."""
    try:
        return install_plugin_from_github(
            f"{OFFICIAL_PLUGIN_REPO}/tree/{quote(name)}-{ref}/{quote(name)}",
            project_local, project_path, force, expected_version=version,
        )
    except RefNotFoundError:
        return install_plugin_from_github(
            f"{OFFICIAL_PLUGIN_REPO}/tree/{ref}/{quote(name)}",
            project_local, project_path, force, expected_version=version,
        )


def install_plugin(
    source: str,
    project_local: bool = False,
    project_path: Path | None = None,
    force: bool = False,
) -> PluginManifest:
    """Install a plugin from an official name, a GitHub URL or a local path."""
    resolved = resolve_plugin_source(source)
    if resolved != source:
        name, _, ref = source.partition("@")
        release = _RELEASE_REF.fullmatch(ref)
        try:
            if release:
                return _install_release(
                    name, ref, release.group(1), project_local, project_path, force
                )
            return install_plugin_from_github(
                resolved, project_local, project_path, force
            )
        except FileNotFoundError as e:
            raise PluginError(
                f"No official plugin named '{source.partition('@')[0]}' "
                f"(looked in {resolved})"
            ) from e
    if detect_source_type(source) == "github":
        return install_plugin_from_github(
            source, project_local, project_path, force
        )
    return install_plugin_from_local(
        Path(source).resolve(), project_local, project_path, force
    )


def update_plugin(
    name: str | None = None,
    project_path: Path | None = None,
) -> list[str]:
    """Update one or all installed plugins. Returns list of updated names."""
    updated = []
    for plugins_dir in _search_plugin_dirs(project_path):
        data = read_plugins_json(plugins_dir)
        plugins_to_update = (
            {name: data["plugins"][name]}
            if name and name in data["plugins"]
            else data.get("plugins", {})
        )

        is_project = plugins_dir.resolve() != GLOBAL_PLUGINS_DIR.resolve()
        for pname, info in plugins_to_update.items():
            source_type = info["source_type"]
            source = info["source"]

            if source_type == "local":
                source_path = Path(source)
                if not source_path.exists():
                    logger.warning(
                        "Source path for '{}' no longer exists: {}", pname, source
                    )
                    continue
                install_plugin_from_local(
                    source_path,
                    project_local=is_project,
                    project_path=project_path,
                    force=True,
                )
            elif source_type == "github":
                install_plugin_from_github(
                    source,
                    project_local=is_project,
                    project_path=project_path,
                    force=True,
                )
            updated.append(pname)

    if name and not updated:
        raise PluginError(f"Plugin '{name}' not found")
    return updated


def _get_builtin_tags() -> set[str]:
    """Get the set of builtin tool tags to prevent conflicts."""
    try:
        from ayder_cli.tools.definition import _BUILTIN_DEFINITIONS
        tags: set[str] = set()
        for td in _BUILTIN_DEFINITIONS:
            tags.update(td.tags)
        return tags
    except ImportError:
        return {"core", "metadata"}


def load_plugin_definitions(
    plugin_dir: Path,
) -> tuple[tuple, dict[str, Callable]]:
    """Load tool definitions and resolve handlers from a plugin directory.

    Adds plugin_dir to sys.path temporarily, imports the definitions module,
    resolves all func_refs eagerly, then removes from sys.path.

    Returns:
        (definitions_tuple, {tool_name: callable} handlers dict)
    """
    manifest = parse_plugin_toml(plugin_dir)

    if manifest.name == LEGACY_MCP_PLUGIN:
        logger.info("MCP is built in; skipping the legacy mcp-tool plugin")
        return (), {}

    # Check API compatibility
    err = check_api_compatibility(manifest.api_version)
    if err:
        raise PluginError(err)

    if not manifest.definitions_file:
        return (), {}  # a skills-only plugin

    plugin_path = str(plugin_dir)
    sys.path.insert(0, plugin_path)
    try:
        # Import definitions module
        defs_module_name = manifest.definitions_file.removesuffix(".py")
        # Remove from cache if previously loaded (for updates)
        sys.modules.pop(defs_module_name, None)
        module = importlib.import_module(defs_module_name)

        if not hasattr(module, "TOOL_DEFINITIONS"):
            raise PluginError(
                f"Plugin '{manifest.name}': {manifest.definitions_file} "
                "missing TOOL_DEFINITIONS"
            )

        from ayder_cli.agents.definition import RESERVED_AGENT_TOOLS

        defs = module.TOOL_DEFINITIONS
        for td in defs:
            if td.name in RESERVED_AGENT_TOOLS:
                raise ValueError(
                    f"Plugin '{manifest.name}' conflicts with reserved tool '{td.name}'"
                )

        # Eagerly resolve func_refs
        handlers: dict[str, Callable] = {}
        for td in defs:
            if not td.func_ref:
                raise PluginError(
                    f"ToolDefinition '{td.name}' has no func_ref "
                    "— plugin tools must have a func_ref"
                )
            mod_path, func_name = td.func_ref.split(":")
            sys.modules.pop(mod_path, None)
            impl_module = importlib.import_module(mod_path)
            handlers[td.name] = getattr(impl_module, func_name)

        return defs, handlers
    finally:
        if plugin_path in sys.path:
            sys.path.remove(plugin_path)


# Global plugins the last discover_global_plugins() call loaded, in load order.
_global_record: list[LoadedPlugin] = []


def global_plugins() -> list[LoadedPlugin]:
    """The global plugins loaded by the last discovery, in load order."""
    return list(_global_record)


def skill_clash(
    plugin_name: str, skills: list[SkillInfo], loaded: list[LoadedPlugin]
) -> bool:
    """True, with a warning, when a loaded plugin already provides one of ``skills``.

    The plugin is then rejected: none of its tools or skills load. Checked
    before its modules are imported.
    """
    owners = {info.name: plugin.name for plugin in loaded for info in plugin.skills}
    clash = next((info.name for info in skills if info.name in owners), None)
    if clash is None:
        return False
    logger.warning(
        "Plugin '{}' was not loaded: plugin '{}' already provides the skill {}",
        plugin_name,
        owners[clash],
        clash,
    )
    return True


def loaded_plugin(
    plugin_dir: Path, defs: tuple, skills: list[SkillInfo]
) -> LoadedPlugin | None:
    """The record of a plugin that loaded; None for the legacy mcp-tool plugin."""
    if parse_plugin_toml(plugin_dir).name == LEGACY_MCP_PLUGIN:
        return None
    return LoadedPlugin(
        name=plugin_dir.name,
        root=plugin_dir,
        tags=frozenset(tag for td in defs for tag in td.tags),
        has_tools=bool(defs),
        skills=tuple(skills),
    )


def discover_global_plugins() -> tuple[tuple, dict[str, Callable]]:
    """Discover and load all globally installed plugins.

    Called at import time by definition.py. Returns merged definitions
    and handlers from all compatible global plugins.
    """
    global _global_record
    all_defs: list = []
    all_handlers: dict[str, Callable] = {}
    record: list[LoadedPlugin] = []
    _global_record = record

    if not GLOBAL_PLUGINS_DIR.exists():
        return (), {}

    for plugin_dir in sorted(GLOBAL_PLUGINS_DIR.iterdir()):
        if not plugin_dir.is_dir() or plugin_dir.name == "plugins.json":
            continue
        toml_path = plugin_dir / "plugin.toml"
        if not toml_path.exists() or is_disabled(GLOBAL_PLUGINS_DIR, plugin_dir.name):
            continue
        try:
            skills = plugin_skills(plugin_dir.name, plugin_dir)
            if skill_clash(plugin_dir.name, skills, record):
                continue
            defs, handlers = load_plugin_definitions(plugin_dir)
            loaded = loaded_plugin(plugin_dir, defs, skills)
            if loaded is not None:
                record.append(loaded)
            all_defs.extend(defs)
            all_handlers.update(handlers)
            logger.info(
                "Loaded global plugin '{}' ({} tools)", plugin_dir.name, len(defs)
            )
        except ModuleNotFoundError as e:
            # A declared dependency isn't installed in ayder's environment.
            # Point the user at the fix instead of silently swallowing it.
            logger.warning(
                "Plugin '{}' is missing a dependency "
                "({!r}). Reinstall it to install its declared "
                "dependencies — e.g. `ayder plugin install "
                "{} --force` — or install the package manually.",
                plugin_dir.name,
                # ModuleNotFoundError.name is Optional; the fallback keeps the
                # record readable without falling back to the exception text.
                e.name or "<unknown>",
                # The recorded source: reinstalling from the folder itself
                # would re-record it as a local copy and lose its GitHub ref.
                shlex.quote(recorded_source(plugin_dir) or str(plugin_dir)),
            )
        except Exception:  # noqa: BLE001 - plugin sandbox: loading a plugin executes third-party module code
            logger.opt(exception=True).warning("Skipping plugin '{}'", plugin_dir.name)

    return tuple(all_defs), all_handlers

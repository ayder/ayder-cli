"""Skill discovery, frontmatter, scope, delivery blocks and the active set.

A skill is a directory holding SKILL.md. Three layers are searched, a later
one overriding an earlier one by name: builtin (the packaged skills; MR C
reads them from the synced copy in ~/.ayder/builtin), user (~/.ayder/skills)
and project (<project>/.ayder/skills).

Skills reach the model as appended content, never as a system message: the
``skill`` tool returns the block below as its result, and ``/skill`` appends
it as a user message. Nothing earlier in the history changes, so the message
prefix (and the provider's KV cache) survives a load. The conversation keeps
which message loaded or unloaded what.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Literal

from ayder_cli.context.conversation import Conversation, Skill, SkillText, Target
from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.log import get_logger

logger = get_logger("core")

# Layer roots. Module globals so tests can point them at temporary
# directories (tests/conftest.py does this for every test).
PACKAGED_SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"
# Always ~/.ayder, never the -c config's directory (README, "Skills"). Not
# CONFIG_DIR: set_config_path() moves that, and this module may load after it.
_AYDER_HOME = Path("~/.ayder").expanduser()
USER_SKILLS_DIR = _AYDER_HOME / "skills"
BUILTIN_HOME = _AYDER_HOME / "builtin"

SKILL_FILE = "SKILL.md"
MAX_SKILL_BYTES = 64 * 1024
LINK_PROBLEM = "it links outside its skills directory"
PLUGIN_PREFIX = "plugin:"
RESERVED_PROBLEM = "the plugin: prefix is reserved for plugin skills"
# Skills with these problems are never read, nor are their files served.
_UNREAD_PROBLEMS = (LINK_PROBLEM, RESERVED_PROBLEM)

LOADED_MARKER = "### SKILL LOADED: "
END_MARKER = "### END SKILL: "
UNLOADED_MARKER = "### SKILL UNLOADED: "
RESUPPLY_HEADER = "### SKILLS LOADED EARLIER (context only; do not load again)"

_UNLOADED_RE = re.compile(r"^### SKILL UNLOADED: (\S+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class SkillInfo:
    """One discovered skill. ``name`` is its directory name."""

    name: str
    path: Path  # the SKILL.md file
    description: str = ""
    layer: str = "project"
    problem: str = ""  # why it cannot load ("empty", ...); "" when loadable


@dataclass(frozen=True)
class SkillLoad:
    """An active skill: its name, the history index of its block, the block."""

    name: str
    index: int
    block: str


# -- Frontmatter ---------------------------------------------------------------


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split optional leading ``---`` frontmatter from a SKILL.md text.

    Only ``key: value`` lines are understood (PyYAML is not a dependency).
    Blank lines and ``#`` comments are skipped; one surrounding pair of
    quotes is removed from a value. A block that is unterminated or holds a
    line without a colon is malformed: the result is no fields and the text
    unchanged, so the body is delivered whole.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    fields: dict[str, str] = {}
    for raw in lines[1:end]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition(":")
        if not sep or not key.strip():
            return {}, text
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key.strip()] = value
    body = "\n".join(lines[end + 1 :]).strip("\n")
    return fields, body


def _first_body_line(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def _read_text(path: Path) -> tuple[str, str]:
    """Return (text, problem). ``problem`` is "" when the file is loadable."""
    try:
        if path.stat().st_size > MAX_SKILL_BYTES:
            return "", "over 64 KB"
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "", "not UTF-8"
    except OSError:
        return "", "unreadable"
    if not text.strip():
        return "", "empty"
    return text, ""


def read_skill_info(skill_dir: Path, layer: str) -> SkillInfo:
    """Describe the skill in ``skill_dir`` (which must hold SKILL.md)."""
    path = skill_dir / SKILL_FILE
    text, problem = _read_text(path)
    fields, body = parse_frontmatter(text)
    declared = fields.get("name")
    if declared and declared != skill_dir.name:
        logger.debug(
            "Skill directory {!r} declares name {!r}; the directory name is used",
            skill_dir.name,
            declared,
        )
    description = fields.get("description") or _first_body_line(body)
    return SkillInfo(
        name=skill_dir.name,
        path=path,
        description=description,
        layer=layer,
        problem=problem,
    )


# -- Discovery -------------------------------------------------------------------


SkillsSetting = list[str] | Literal["none"] | None

# Directory the builtin layer is read from, once synced in this process.
_builtin_root: Path | None = None


def builtin_skills_root() -> Path:
    """Directory the builtin layer is read from.

    The first call syncs the packaged skills into BUILTIN_HOME; later calls
    in the same process reuse the result.
    """
    global _builtin_root
    if _builtin_root is None:
        _builtin_root = _sync_builtin_skills()
    return _builtin_root


def _packaged_stamp() -> str:
    """ayder version plus a SHA-256 of every packaged skill file."""
    from ayder_cli import __version__

    digest = hashlib.sha256()
    if PACKAGED_SKILLS_DIR.is_dir():
        for path in sorted(p for p in PACKAGED_SKILLS_DIR.rglob("*") if p.is_file()):
            if "__pycache__" in path.parts:
                continue
            digest.update(path.relative_to(PACKAGED_SKILLS_DIR).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return f"{__version__} {digest.hexdigest()}\n"


def _sync_builtin_skills() -> Path:
    """Copy the packaged skills to BUILTIN_HOME/skills when they changed.

    Returns the directory to read the builtin layer from: the synced copy, or
    the packaged directory itself when syncing fails (read-only home, disk
    full). Startup never fails because of a sync.
    """
    target = BUILTIN_HOME / "skills"
    stamp_path = BUILTIN_HOME / "STAMP"
    if not PACKAGED_SKILLS_DIR.is_dir():
        return PACKAGED_SKILLS_DIR  # nothing ships, so there is nothing to sync
    try:
        stamp = _packaged_stamp()
        # Compared as bytes: an undecodable STAMP is simply stale.
        if target.is_dir() and stamp_path.is_file() and stamp_path.read_bytes() == stamp.encode("utf-8"):
            return target
        BUILTIN_HOME.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".sync-", dir=BUILTIN_HOME))
        retired = staging / "retired"
        try:
            shutil.copytree(
                PACKAGED_SKILLS_DIR,
                staging / "skills",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            (staging / "STAMP").write_text(stamp, encoding="utf-8")
            if target.exists():
                os.replace(target, retired)
            try:
                os.replace(staging / "skills", target)
            except OSError:
                if retired.exists() and not target.exists():
                    # Other processes may read the old copy: put it back.
                    os.replace(retired, target)
                raise
            # A rename replaces the STAMP entry itself, never a file it links to.
            os.replace(staging / "STAMP", stamp_path)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return target
    except OSError as exc:
        logger.warning(
            "Built-in skills were not synced to {} ({}); reading the packaged copy",
            target,
            type(exc).__name__,
        )
        return PACKAGED_SKILLS_DIR


def builtin_names() -> frozenset[str]:
    """Names of the packaged skills: the default `skills` filter."""
    if not PACKAGED_SKILLS_DIR.is_dir():
        return frozenset()
    return frozenset(
        path.name
        for path in PACKAGED_SKILLS_DIR.iterdir()
        if path.is_dir() and (path / SKILL_FILE).is_file()
    )


def layer_roots(project_root: Path | None) -> list[tuple[str, Path]]:
    """The layers in lookup order; a later layer overrides an earlier one."""
    roots = [("builtin", builtin_skills_root()), ("user", USER_SKILLS_DIR)]
    if project_root is not None:
        roots.append(("project", Path(project_root) / ".ayder" / "skills"))
    return roots


def _links_outside(skill_dir: Path, root: Path) -> bool:
    """True when the skill directory, or its SKILL.md, resolves outside.

    The boundary is the layer directory, not the skill directory: a symlinked
    skill directory would otherwise become its own trusted boundary.
    """
    real_root = os.path.realpath(root)
    real_dir = os.path.realpath(skill_dir)
    real_file = os.path.realpath(skill_dir / SKILL_FILE)
    return (
        os.path.commonpath([real_root, real_dir]) != real_root
        or os.path.commonpath([real_dir, real_file]) != real_dir
    )


def discover_all(project_root: Path | None) -> list[SkillInfo]:
    """Every skill in every layer, overrides applied, sorted by name.

    A skill that links outside its layer directory, or whose name takes the
    plugin prefix, is listed with a problem and is never read.
    """
    merged: dict[str, SkillInfo] = {}
    for layer, root in layer_roots(project_root):
        if not root.is_dir():
            continue
        for skill_dir in sorted(root.iterdir()):
            if not (skill_dir.is_dir() and (skill_dir / SKILL_FILE).is_file()):
                continue
            if skill_dir.name.startswith(PLUGIN_PREFIX):
                problem = RESERVED_PROBLEM
            elif _links_outside(skill_dir, root):
                problem = LINK_PROBLEM
            else:
                problem = ""
            if problem:
                merged[skill_dir.name] = SkillInfo(
                    name=skill_dir.name,
                    path=skill_dir / SKILL_FILE,
                    layer=layer,
                    problem=problem,
                )
            else:
                merged[skill_dir.name] = read_skill_info(skill_dir, layer)
    return [merged[name] for name in sorted(merged)]


@dataclass(frozen=True)
class LoadedPlugin:
    """A plugin the loaders accepted: its tools' tags and its skills."""

    name: str
    root: Path
    tags: frozenset[str]
    has_tools: bool
    skills: tuple[SkillInfo, ...] = ()


def plugin_skills(plugin_name: str, plugin_dir: Path) -> list[SkillInfo]:
    """The skills a plugin ships in its ``skills/`` folder, sorted by name.

    Each ``skills/<folder>/SKILL.md`` is the skill ``plugin:<folder>`` in the
    layer ``plugin:<plugin_name>``. One that links outside ``skills/`` is
    listed with a problem and never read, as in the other layers.
    """
    root = Path(plugin_dir) / "skills"
    if not root.is_dir():
        return []
    layer = f"{PLUGIN_PREFIX}{plugin_name}"
    found = []
    for skill_dir in sorted(root.iterdir()):
        if not (skill_dir.is_dir() and (skill_dir / SKILL_FILE).is_file()):
            continue
        if _links_outside(skill_dir, root):
            info = SkillInfo(
                name=skill_dir.name, path=skill_dir / SKILL_FILE, layer=layer, problem=LINK_PROBLEM
            )
        else:
            info = read_skill_info(skill_dir, layer)
        found.append(replace(info, name=f"{PLUGIN_PREFIX}{skill_dir.name}"))
    return sorted(found, key=lambda info: info.name)


def find_skill(project_root: Path, name: str) -> SkillInfo | None:
    return next((info for info in discover_all(project_root) if info.name == name), None)


def list_line(info: SkillInfo) -> str:
    """One ``skill(list)`` line: name, layer, description, any load problem."""
    line = f"- {info.name} ({info.layer})"
    if info.description:
        line += f": {info.description}"
    if info.problem:
        line += f" [cannot load: {info.problem}]"
    return line


# -- Scope -------------------------------------------------------------------------


def _no_plugins() -> list[LoadedPlugin]:
    return []


def _every_tag() -> frozenset[str] | None:
    return None


def plugin_available(plugin: LoadedPlugin, tags: frozenset[str] | None) -> bool:
    """True when one of the plugin's tags is in ``tags`` (None: every tag).

    A plugin without tools has nothing to switch, so it is always available.
    """
    return tags is None or not plugin.has_tools or bool(plugin.tags & tags)


@dataclass
class SkillScope:
    """What one session or agent may use, and what it has loaded.

    ``enabled`` None means every discovered skill (MR A). MR C resolves the
    ``skills`` setting to a concrete set. ``loaded`` returns the conversation's
    active skills, on any thread (ChatLoop binds it).
    ``plugins`` returns the loaded plugins, whose skills join the layers
    while the plugin is available under ``tool_tags()`` (the tags of the loop
    that uses the scope; ChatLoop binds it). ``include_plugin_skills``
    enables them all (the ``skills`` setting unset).
    """

    project_root: Path | None  # None excludes the project layer, including on later loads.
    enabled: frozenset[str] | None = None
    loaded: Callable[[], list[Skill]] = list
    plugins: Callable[[], list[LoadedPlugin]] = _no_plugins
    include_plugin_skills: bool = False
    tool_tags: Callable[[], frozenset[str] | None] = _every_tag
    has_agent_tool: bool = False

    def plugin_skills(self, tags: frozenset[str] | None) -> list[SkillInfo]:
        """The skills of the plugins available under ``tags``."""
        return [
            info
            for plugin in self.plugins()
            if plugin_available(plugin, tags)
            for info in plugin.skills
        ]

    def all_skills(self) -> list[SkillInfo]:
        """Every skill on disk plus available plugins' skills, ``enabled`` ignored.

        A plugin skill replaces a user or project folder of the same name,
        which the reserved prefix keeps from loading anyway.
        """
        return self._merged(self.plugin_skills(self.tool_tags()))

    def _merged(self, plugin_skills: list[SkillInfo]) -> list[SkillInfo]:
        merged = {info.name: info for info in discover_all(self.project_root)}
        merged.update((info.name, info) for info in plugin_skills)
        if not self.has_agent_tool:
            merged.pop("agentic-usage", None)
        return [merged[name] for name in sorted(merged)]

    def enabled_skills(self) -> list[SkillInfo]:
        """The enabled skills under the loop's current tags."""
        return self.enabled_skills_under(self.tool_tags())

    def enabled_skills_under(self, tags: frozenset[str] | None) -> list[SkillInfo]:
        """The enabled skills when ``tags`` are the enabled tool tags."""
        plugin_skills = self.plugin_skills(tags)
        from_plugins = {info.name for info in plugin_skills} if self.include_plugin_skills else set()
        return [
            info
            for info in self._merged(plugin_skills)
            if self.enabled is None or info.name in self.enabled or info.name in from_plugins
        ]

    def find(self, name: str) -> SkillInfo | None:
        """An enabled skill by name."""
        return next((info for info in self.enabled_skills() if info.name == name), None)

    def active(self) -> list[Skill]:
        # The skill tool also offers previously loaded names outside the catalog.
        return [
            skill
            for skill in self.loaded()
            if self.has_agent_tool or skill.name != "agentic-usage"
        ]


# -- Delivery blocks -------------------------------------------------------------


def skill_resources(info: SkillInfo) -> list[str]:
    """Relative paths of the skill's other files, sorted."""
    skill_dir = info.path.parent
    return sorted(
        path.relative_to(skill_dir).as_posix()
        for path in skill_dir.rglob("*")
        if path.is_file() and path != info.path and "__pycache__" not in path.parts
    )


def render_skill_block(info: SkillInfo) -> str | ToolError:
    """The text a load appends: header, source, file list, body, end marker."""
    if info.problem:
        return ToolError(
            f"SKILL.md for '{info.name}' cannot be loaded: {info.problem}.", "validation"
        )
    text, problem = _read_text(info.path)
    if problem:
        return ToolError(
            f"SKILL.md for '{info.name}' cannot be loaded: {problem}.", "validation"
        )
    _, body = parse_frontmatter(text)
    lines = [
        f"{LOADED_MARKER}{info.name}",
        # Layer only: models took the skill's absolute path for the project root.
        f"Source: {info.layer}",
    ]
    resources = skill_resources(info)
    if resources:
        lines.append(
            "Files: "
            + ", ".join(resources)
            + f' (read with skill(action="read", name="{info.name}", path=...))'
        )
    return "\n".join(lines) + "\n\n" + body.strip() + f"\n\n{END_MARKER}{info.name}"


def unload_notice(names: list[str]) -> str:
    markers = "\n".join(f"{UNLOADED_MARKER}{name}" for name in names)
    return markers + "\nStop following the instructions of the skill(s) named above."


def resolve_resource(info: SkillInfo, rel_path: str) -> Path:
    """Path of a resource file inside the skill directory.

    Raises:
        PathOutsideSandboxError: the path is absolute or resolves outside the
            skill directory (including through a symlink).
        ValueError: the path names SKILL.md.
        FileNotFoundError: no such file.
    """
    if info.problem in _UNREAD_PROBLEMS:
        raise PathOutsideSandboxError(f"Security Alert: skill '{info.name}': {info.problem}")
    skill_dir = info.path.parent
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise PathOutsideSandboxError(f"Security Alert: '{rel_path}' is absolute")
    target = skill_dir / candidate
    ProjectContext.within(skill_dir, target)
    if os.path.realpath(target) == os.path.realpath(info.path):
        raise ValueError(f'SKILL.md is not a resource; use skill(action="load", name="{info.name}")')
    if not target.is_file():
        raise FileNotFoundError(rel_path)
    return target


# -- Active set ------------------------------------------------------------------


def _block_name(content: str, marker: str) -> str:
    return content[len(marker) :].split("\n", 1)[0].strip()


def loaded_text(content: str) -> SkillText | None:
    """The skill that a message with this content loads, and where its text ends."""
    if not content.startswith(LOADED_MARKER):
        return None
    name = _block_name(content, LOADED_MARKER)
    end = content.find(f"{END_MARKER}{name}")
    return SkillText(name, 0, len(content) if end < 0 else end + len(END_MARKER) + len(name))


def unloaded_names(content: str) -> list[str]:
    """The skills that a message with this content unloads."""
    return _UNLOADED_RE.findall(content) if content.startswith(UNLOADED_MARKER) else []


def conversation_of(
    messages: list[dict[str, Any]], system: str | None = None, target: Target | None = None
) -> Conversation:
    """The conversation that was kept as its messages alone. They do not say what the user asked
    for, so every user message counts as a request, without the text of a skill it loads.
    ``system`` replaces the prompt they begin with."""
    conversation = Conversation(system, target)
    for message in messages:
        role, content = message.get("role"), message.get("content")
        if role == "system":
            if conversation.snapshot.system is None:
                conversation.set_system(content)
            continue
        text = content if isinstance(content, str) and role in ("user", "tool") else ""
        load = loaded_text(text)
        command = text[load.end :].lstrip() if load else text
        asked = (len(text) - len(command), len(text)) if role == "user" and command else None
        conversation.append(message, request=asked, load=load, unloads=unloaded_names(text))
    conversation.close_request()
    return conversation


def active_skills(messages: list[dict[str, Any]]) -> list[SkillLoad]:
    """Skills loaded and not unloaded, in load order.

    A load is a tool or user message whose content starts with
    LOADED_MARKER; an unload is one that starts with UNLOADED_MARKER (it may
    name several skills, one marker line each). A later load of the same
    name, after an unload, counts from its own index.
    """
    active: dict[str, SkillLoad] = {}
    for index, message in enumerate(messages):
        if message.get("role") not in ("tool", "user"):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if content.startswith(LOADED_MARKER):
            name = _block_name(content, LOADED_MARKER)
            end_marker = f"{END_MARKER}{name}"
            end = content.find(end_marker)
            block = content if end < 0 else content[: end + len(end_marker)]
            active.pop(name, None)
            active[name] = SkillLoad(name=name, index=index, block=block)
        elif content.startswith(UNLOADED_MARKER):
            for name in _UNLOADED_RE.findall(content):
                active.pop(name, None)
    return sorted(active.values(), key=lambda load: load.index)


def resupply_message(loads: list[SkillLoad], *, names_only: bool = False) -> str:
    """Text that re-supplies active skills a trim or compaction removed.

    ``names_only`` is the fallback when the bodies alone do not fit: the model
    learns which skills are still active and how to see one again.
    """
    if names_only:
        names = ", ".join(load.name for load in loads)
        return (
            f"### SKILLS ACTIVE BUT TRIMMED: {names}\n"
            "Their instructions no longer fit in this context. To see one again, "
            'call skill(action="unload", name=...) and then skill(action="load", name=...).'
        )
    return "\n\n".join([RESUPPLY_HEADER] + [load.block for load in loads])


def is_skill_block(content: object) -> bool:
    """True for a load block (content that starts with LOADED_MARKER)."""
    return isinstance(content, str) and content.startswith(LOADED_MARKER)


# -- Session filter and catalog -----------------------------------------------


def resolve_enabled(setting: SkillsSetting) -> frozenset[str]:
    """The enabled names for a `skills` setting (spec 4.10).

    None (not set): the built-in names. "none" or []: nothing. A list: exactly
    those names, from any layer.
    """
    if setting is None:
        return builtin_names()
    if setting == "none":
        return frozenset()
    return frozenset(setting)


def build_scope(
    project_root: Path | None,
    setting: SkillsSetting,
    plugins: Callable[[], list[LoadedPlugin]] = _no_plugins,
    tool_tags: Callable[[], frozenset[str] | None] = _every_tag,
) -> SkillScope:
    """A SkillScope for one runtime; warns once per unknown listed name.

    With ``setting`` unset the loaded plugins' skills are enabled too (P4); an
    explicit list is exact and may name ``plugin:<skill>``.
    """
    enabled = resolve_enabled(setting)
    if isinstance(setting, list) and setting:
        known = {info.name for info in discover_all(project_root)}
        known.update(info.name for plugin in plugins() for info in plugin.skills)
        for name in sorted(enabled - known):
            logger.warning("skills lists {!r}, but no skill directory provides it", name)
    return SkillScope(
        project_root=Path(project_root) if project_root is not None else None,
        enabled=enabled,
        plugins=plugins,
        include_plugin_skills=setting is None,
        tool_tags=tool_tags,
    )


def format_catalog(skills: list[SkillInfo]) -> str:
    """The `### Skills` catalog appended to the system prompt ("" if empty)."""
    if not skills:
        return ""
    lines = [
        f"- {info.name}: {info.description}" if info.description else f"- {info.name}"
        for info in skills
    ]
    return "\n\n### Skills\n" + "\n".join(lines) + "\n"

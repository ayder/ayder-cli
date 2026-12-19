"""Project and session agent discovery and display data."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ayder_cli.agents.definition import AgentDefinition, agent_name_problem
from ayder_cli.core import config
from ayder_cli.core.context import ProjectContext, PathOutsideSandboxError


_FILE_MISSING = "file missing"
IMPORT_HINT = "No project agents. Run `ayder agent import` to import from the config."


@dataclass
class Snapshot:
    definitions: dict[str, AgentDefinition] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    problem: str | None = None
    profiles: dict[str, str] = field(default_factory=dict)
    active: str = "openai"
    session_names: set[str] = field(default_factory=set)

    def add(self, item: AgentDefinition, *, session: bool = False) -> None:
        """Keep ownership even when the selected profile is unavailable."""
        if session:
            self.session_names.add(item.name)
        if problem := self.profile_problem(item):
            label = item.name if session else f"{item.name}.md"
            self.problems[item.name] = f"{label}: {problem}"
        else:
            self.definitions[item.name] = item

    def profile_problem(self, item: AgentDefinition) -> str | None:
        if item.provider is not None and item.provider not in self.profiles:
            return f"missing provider profile {item.provider!r}"
        return None

    @property
    def present(self) -> bool:
        return bool(self.definitions or self.problems)

    def rows(self, parent: Any = None) -> list[dict[str, Any]]:
        """Report the active session defaults unless a file pins a profile."""
        rows = []
        for name in sorted(self.definitions.keys() | self.problems.keys()):
            item = self.definitions.get(name)
            provider = getattr(parent, "provider", self.active)
            model = getattr(parent, "model", self.profiles.get(provider, ""))
            if item and item.provider is not None:
                provider = item.provider
                model = self.profiles.get(provider, "")
            row = {
                "name": name,
                "source": "session" if name in self.session_names else "project",
                "description": (item and item.description) or "(no description)",
                "provider": provider if item else "",
                "model": (item.model or model) if item else "",
                "tools": ("all" if item.tools is None else item.tools) if item else None,
                "deny_tools": item.deny_tools if item else None,
                "context": item.context if item else "temp",
            }
            if name in self.problems:
                row["problem"] = self.problems[name]
            rows.append(row)
        return rows


def read_config() -> dict[str, Any]:
    """Read the selected file without seeding, migration or profile fallback."""
    try:
        with config.CONFIG_PATH.open("rb") as source:
            return tomllib.load(source)
    except FileNotFoundError:
        return {}


def profile_models(raw: dict[str, Any]) -> dict[str, str]:
    llm = raw.get("llm")
    if not isinstance(llm, dict):
        return {}
    return {k: str(v.get("model", "")) for k, v in llm.items() if isinstance(v, dict)}


class AgentCatalog:
    def __init__(self, ctx: ProjectContext):
        self.ctx = ctx
        self._session: dict[str, AgentDefinition] = {}

    def session_definitions(self) -> list[AgentDefinition]:
        """Include copies currently shadowed by project files."""
        return list(self._session.values())

    def restore_session(self, items: list[AgentDefinition]) -> None:
        self._session = {item.name: item for item in items}

    def clear_session(self) -> None:
        """Forget session agents including any hidden by project files."""
        self._session.clear()

    def remove_session(self, name: str) -> None:
        """Remove even a session definition currently shadowed by a file."""
        self._session.pop(name, None)

    def create(
        self,
        item: AgentDefinition,
        *,
        replace: bool = False,
        save: bool = False,
        owners: set[str] | None = None,
    ) -> None:
        """Create a session agent or save an exclusive project file on the loop."""
        snap = self.scan(owners)
        if snap.problem:
            raise ValueError(snap.problem)
        name = item.name
        if problem := agent_name_problem(name):
            raise ValueError(problem.capitalize())
        if name in snap.session_names:
            if not replace:
                raise ValueError(f"Name held by session agent '{name}'")
        elif snap.problems.get(name) == _FILE_MISSING:
            raise ValueError(f"{name}.md: {_FILE_MISSING}, still owns a context")
        elif name in snap.definitions or name in snap.problems:
            raise ValueError(f"Name held by project file {name}.md")
        if problem := snap.profile_problem(item):
            raise ValueError(f"{name}: {problem}")
        if not save:
            self._session[name] = item
            return

        directory = self.directory()
        data = item.render().encode("utf-8")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.md"
        try:
            with path.open("xb") as output:
                output.write(data)
        except FileExistsError as exc:
            raise ValueError(f"Name held by project file {path.name}") from exc
        self._session.pop(name, None)

    def directory(self) -> Path:
        """Confine both components to the project even with scratch enabled."""
        for parts in ((), ("agents",)):
            try:
                directory = self.ctx.harness_dir(*parts)
                if not directory.is_relative_to(self.ctx.root):
                    raise PathOutsideSandboxError()
            except (PathOutsideSandboxError, RuntimeError, OSError) as exc:
                label = "/".join((".ayder", *parts))
                raise ValueError(f"{label}: outside project or inaccessible") from exc
        return directory

    def files(self) -> tuple[dict[str, str], dict[str, str]]:
        """Read only direct confined files. Keep readable headers for the wizard."""
        directory = self.directory()
        try:
            entries = list(directory.iterdir())
        except FileNotFoundError:
            return {}, {}
        except OSError as exc:
            raise ValueError(".ayder/agents: cannot list directory") from exc
        files = {}
        problems = {}
        for path in entries:
            if not path.name.endswith(".md"):
                continue
            name = path.name[:-3]
            try:
                self.ctx.within(directory, path)
                if path.is_dir():
                    continue
                if not path.is_file():
                    raise OSError()
                files[name] = path.read_bytes().decode()
            except PathOutsideSandboxError:
                problems[name] = f"{path.name}: outside agents directory"
            except UnicodeDecodeError:
                problems[name] = f"{path.name}: invalid UTF-8"
            except OSError:
                problems[name] = f"{path.name}: cannot read file"
        return files, problems

    def scan(self, owners: set[str] | None = None) -> Snapshot:
        """Read profiles and definitions afresh for a listing or dispatch."""
        try:
            raw = read_config()
        except (ValueError, OSError):
            raw = {}
        app = raw.get("app")
        snap = Snapshot(profiles=profile_models(raw))
        try:
            files, snap.problems = self.files()
        except ValueError as exc:
            snap.problem = str(exc)
            return snap
        if isinstance(app, dict):
            snap.active = str(app.get("provider", snap.active))
        for name, text in files.items():
            try:
                item = AgentDefinition.parse(f"{name}.md", text)
            except ValueError as exc:
                snap.problems[name] = str(exc)
                continue
            snap.add(item)
        for name, item in self._session.items():
            if name not in snap.definitions and name not in snap.problems:
                snap.add(item, session=True)
        # A real file, its parse error, or an underlying session definition
        # takes precedence over a name held only by kept conversations.
        for name in owners or ():
            if name not in snap.definitions:
                snap.problems.setdefault(name, _FILE_MISSING)
        return snap

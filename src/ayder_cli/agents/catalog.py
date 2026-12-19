"""Project, user and session agent discovery and display data."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ayder_cli.agents.definition import AgentDefinition, agent_name_problem
from ayder_cli.core import config
from ayder_cli.core.context import ProjectContext, PathOutsideSandboxError


_FILE_MISSING = "file missing"
IMPORT_HINT = (
    "No agents. `ayder agent import` writes to ~/.ayder/agents/ by default. "
    "Add `--project` for this project only."
)


FileLayer = tuple[dict[str, str], dict[str, str]]


@dataclass
class Snapshot:
    definitions: dict[str, AgentDefinition] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    folder_errors: dict[str, str] = field(default_factory=dict)
    profiles: dict[str, str] = field(default_factory=dict)
    active: str = "openai"
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def problem(self) -> str | None:
        return "\n".join(self.folder_errors.values()) or None

    def add(self, item: AgentDefinition, source: str) -> None:
        """Keep ownership even when the selected profile is unavailable."""
        self.sources[item.name] = source
        if problem := self.profile_problem(item):
            label = item.name if source == "session" else f"{item.name}.md"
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
                "source": self.sources.get(name),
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
        """Include copies currently shadowed by files."""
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
        if error := snap.folder_errors.get("project"):
            raise ValueError(error)
        name = item.name
        if problem := agent_name_problem(name):
            raise ValueError(problem.capitalize())
        if snap.sources.get(name) == "session":
            if not replace:
                raise ValueError(f"Name held by session agent '{name}'")
        elif snap.problems.get(name) == _FILE_MISSING:
            raise ValueError(f"{name}.md: {_FILE_MISSING}, still owns a context")
        elif name in snap.definitions or name in snap.problems:
            raise ValueError(f"Name held by {snap.sources[name]} file {name}.md")
        if problem := snap.profile_problem(item):
            raise ValueError(f"{name}: {problem}")
        if not save:
            self._session[name] = item
            return

        directory = self.directory()
        try:
            home = self.directory(user=True)
        except ValueError:
            home = None  # An inaccessible user layer cannot block project saves.
        if directory == home:
            raise ValueError(
                "This would create a user-wide agent. Only ayder agent import "
                "can write to the user-wide folder."
            )
        data = item.render().encode("utf-8")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.md"
        try:
            with path.open("xb") as output:
                output.write(data)
        except FileExistsError as exc:
            raise ValueError(f"Name held by project file {path.name}") from exc
        self._session.pop(name, None)

    def directory(self, *, user: bool = False) -> Path:
        """Confine both components to their root, excluding scratch and grants."""
        label = ".ayder"
        try:
            ctx = ProjectContext(str(Path.home())) if user else self.ctx
            for parts in ((), ("agents",)):
                label = "/".join((".ayder", *parts))
                directory = ctx.harness_dir(*parts)
                if not directory.is_relative_to(ctx.root):
                    raise PathOutsideSandboxError()
        except (PathOutsideSandboxError, RuntimeError, OSError) as exc:
            root = "home" if user else "project"
            raise ValueError(f"{label}: outside {root} or inaccessible") from exc
        return directory

    def layers(self) -> tuple[dict[str, FileLayer], dict[str, str]]:
        """Read each distinct folder once, preserving shadowed headers for the wizard."""
        layers = {}
        errors = {}
        project = None
        for source in ("project", "user"):
            try:
                # A shared root owns even an invalid or escaping agents path.
                if source == "user" and self.ctx.root == Path.home().resolve():
                    continue
                directory = self.directory(user=source == "user")
                if source == "project":
                    project = directory
                elif directory == project:
                    continue
                layers[source] = self._read_files(directory)
            except (OSError, RuntimeError):
                # Resolving HOME itself failed before directory() could check it.
                errors[source] = "~/.ayder: outside home or inaccessible"
            except ValueError as exc:
                errors[source] = f"~/{exc}" if source == "user" else str(exc)
        return layers, errors

    @staticmethod
    def _read_files(directory: Path) -> FileLayer:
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
                ProjectContext.within(directory, path)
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
        layers, snap.folder_errors = self.layers()
        if "project" in snap.folder_errors:
            return snap
        if isinstance(app, dict):
            snap.active = str(app.get("provider", snap.active))
        for source, (files, problems) in layers.items():
            for name in (files.keys() | problems.keys()) - snap.sources.keys():
                snap.sources[name] = source
                if name in problems:
                    snap.problems[name] = problems[name]
                    continue
                try:
                    item = AgentDefinition.parse(f"{name}.md", files[name])
                except ValueError as exc:
                    snap.problems[name] = str(exc)
                else:
                    snap.add(item, source)
        for name, item in self._session.items():
            if name not in snap.sources:
                snap.add(item, "session")
        # A real file, its parse error, or an underlying session definition
        # takes precedence over a name held only by kept conversations.
        for name in owners or ():
            if name not in snap.definitions:
                snap.problems.setdefault(name, _FILE_MISSING)
        return snap

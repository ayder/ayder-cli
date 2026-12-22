"""Project agent definitions and their Markdown representation."""

import re
import tomllib
from fnmatch import fnmatchcase
from typing import Any, Literal, Self

import tomlkit
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ayder_cli.core.config import _coerce_skills_setting
from ayder_cli.core.reasoning import ReasoningEffort, ThinkOption

# These names are commands in /agent, including in picker-prefilled input.
_COMMANDS = ("list", "cancel", "stop", "destroy")
AGENT_NAME = re.compile(rf"(?!(?:{'|'.join(_COMMANDS)})$)[A-Za-z0-9_-]+")
CONNECTION_KEYS = frozenset({"base_url", "api_key", "driver"})
RESERVED_AGENT_TOOLS = frozenset({"agent", "create_agent", "report_outcome"})


def agent_name_problem(name: str) -> str | None:
    """Explain a rejected name consistently across files, creation and import."""
    if name in _COMMANDS:
        return f"name '{name}' is reserved for the /agent {name} command"
    if not AGENT_NAME.fullmatch(name):
        return "invalid agent name"
    return None


def matches_tool(name: str, pattern: str) -> bool:
    """Only * is special. Quote the other fnmatch metacharacters."""
    return fnmatchcase(name, pattern.replace("[", "[[]").replace("?", "[?]"))


def split_header(text: str) -> tuple[dict[str, Any], str]:
    """Return raw header values and the unmodified Markdown body."""
    first, _, tail = text.partition("\n")
    if first.removesuffix("\r") != "---":
        return {}, text
    end = re.search(r"(?m)^---\r?(?:\n|$)", tail)
    if end is None:
        raise ValueError("unclosed TOML header")
    header = tail[: end.start()]
    try:
        return tomllib.loads(header), tail[end.end() :]
    except tomllib.TOMLDecodeError as exc:
        # Python 3.12/3.13 expose the position only in the formatted message.
        reason, _, position = str(exc).rpartition(" (at ")
        match = re.match(r"line (\d+),", position)
        line = getattr(exc, "lineno", None) or (int(match[1]) if match else None)
        # An EOF position after the trailing newline points at the closing fence.
        last = header.count("\n")
        file_line = 1 + min(line or last, last)
        raise ValueError(
            f"invalid TOML header at line {file_line}: {reason or exc}"
        ) from exc


class AgentDefinition(BaseModel):
    """An agent named by its file, with optional profile overrides."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    provider: str | None = None
    model: str | None = None
    system_prompt: str = ""
    description: str = ""

    tools: list[str] | None = None
    deny_tools: list[str] | None = None
    context: Literal["temp", "preserved"] = "temp"
    # Caps on the context and on one reply; None: the provider profile's.
    max_context_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    # LLM calls per run before the loop stops; None or 0 = unlimited. [app] is not inherited.
    max_iterations: int | None = None
    think: ThinkOption = None
    reasoning_effort: ReasoningEffort = None
    # None: the provider profile's setting; "none" or a list: see Config.skills.
    skills: list[str] | Literal["none"] | None = None

    @classmethod
    def parse(cls, filename: str, text: str) -> Self:
        """Validate one file without exposing values in diagnostics."""
        name = filename.removesuffix(".md")
        if not filename.endswith(".md"):
            raise ValueError(f"{filename}: invalid agent name")
        if problem := agent_name_problem(name):
            raise ValueError(f"{filename}: {problem}")
        try:
            header, body = split_header(text)
        except ValueError as exc:
            raise ValueError(f"{filename}: {exc}") from exc
        for key in header:
            if key in CONNECTION_KEYS:
                raise ValueError(f"{filename}: {key} belongs in a provider profile")
            if key in {"name", "system_prompt"} or (
                key not in cls.model_fields and key not in {"thinking", "num_ctx"}
            ):
                raise ValueError(f"{filename}: unknown header key {key}")
        return cls.from_fields(filename, name=name, system_prompt=body, **header)

    @classmethod
    def from_fields(cls, label: str, **fields: Any) -> Self:
        """Validate a file or session definition without echoing input values."""
        try:
            return cls.model_validate(fields)
        except ValidationError as exc:
            issue = exc.errors(include_input=False)[0]
            field = ".".join(map(str, issue["loc"]))
            raise ValueError(f"{label}: {field}: {issue['msg']}") from exc

    def tool_warnings(self, names: set[str]) -> list[str]:
        """Preview allow patterns before this agent's denies and permission filter."""
        return [
            f"Warning: tool pattern '{pattern}' matches no session tool."
            for pattern in self.tools or ()
            if not any(matches_tool(name, pattern) for name in names - RESERVED_AGENT_TOOLS)
        ]

    def allows_tool(self, name: str) -> bool:
        if name in RESERVED_AGENT_TOOLS:
            return False
        if self.tools is not None and not any(matches_tool(name, p) for p in self.tools):
            return False
        return not any(matches_tool(name, p) for p in self.deny_tools or ())

    def render(self) -> str:
        """Serialize to TOML front matter followed by the exact prompt."""
        header = self.model_dump(
            exclude={"name", "system_prompt"}, exclude_none=True, exclude_defaults=True
        )
        if (
            "reasoning_effort" in self.model_fields_set
            and self.reasoning_effort is None
        ):
            header["reasoning_effort"] = "default"
        return f"---\n{tomlkit.dumps(header)}---\n{self.system_prompt}"

    @field_validator("tools", "deny_tools")
    @classmethod
    def _check_tools(cls, names: list[str] | None) -> list[str] | None:
        for name in names or ():
            if name in RESERVED_AGENT_TOOLS:
                raise ValueError(f"reserved agent tool {name}")
        return names

    @field_validator("skills", mode="before")
    @classmethod
    def _validate_skills(cls, v: Any) -> Any:
        return _coerce_skills_setting(v)

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        """Accept ``thinking`` as an alias for ``think``, drop the retired ``num_ctx`` and
        coerce numeric strings."""
        if not isinstance(data, dict):
            return data
        new_data = dict(data)
        new_data.pop("num_ctx", None)
        if "thinking" in new_data and "think" not in new_data:
            new_data["think"] = new_data.pop("thinking")
        for key in ("temperature",):
            val = new_data.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    new_data[key] = float(val)
                except ValueError:
                    pass
        for key in ("max_context_tokens", "max_output_tokens", "max_iterations"):
            val = new_data.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    new_data[key] = int(val)
                except ValueError:
                    pass
        return new_data

    def overrides(self) -> dict[str, Any]:
        """Return profile overrides, including an explicitly reset effort."""
        out: dict[str, Any] = {}
        for field in (
            "model",
            "max_context_tokens",
            "temperature",
            "max_output_tokens",
            "think",
        ):
            value = getattr(self, field)
            if value is not None:
                out[field] = value
        if "reasoning_effort" in self.model_fields_set:
            # Explicit "default" clears a profile's effort; omission inherits it.
            out["reasoning_effort"] = self.reasoning_effort
        elif self.think is not None:
            # An explicit legacy think override must beat an inherited effort.
            out["reasoning_effort"] = None
        return out

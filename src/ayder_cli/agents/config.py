"""AgentConfig — Pydantic model for agent definitions."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ayder_cli.core.config import _coerce_skills_setting
from ayder_cli.core.reasoning import ReasoningEffort, ThinkOption


class AgentConfig(BaseModel):
    """Configuration for a single agent, parsed from [agents.<name>] TOML sections.

    Connection-level fields (base_url, api_key, num_ctx, temperature, think,
    reasoning_effort, driver) are optional; when set they override values from
    the parent provider profile. This lets one agent target an entirely different
    endpoint than the main session without needing a separate [llm.<name>]
    profile.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    provider: str | None = None
    model: str | None = None
    system_prompt: str = ""
    # One line shown by agent(action="list"); empty lists the system prompt's start.
    description: str = ""

    base_url: str | None = None
    api_key: str | None = None
    driver: str | None = None
    num_ctx: int | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    # LLM calls per run before the loop stops; None or 0 = unlimited. [app] is not inherited.
    max_iterations: int | None = None
    think: ThinkOption = None
    reasoning_effort: ReasoningEffort = None
    # None: the provider profile's setting; "none" or a list: see Config.skills.
    skills: list[str] | Literal["none"] | None = None

    @field_validator("skills", mode="before")
    @classmethod
    def _validate_skills(cls, v: Any) -> Any:
        return _coerce_skills_setting(v)

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        """Accept ``thinking`` as an alias for ``think`` and coerce numeric strings."""
        if not isinstance(data, dict):
            return data
        new_data = dict(data)
        if "thinking" in new_data and "think" not in new_data:
            new_data["think"] = new_data.pop("thinking")
        for key in ("temperature",):
            val = new_data.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    new_data[key] = float(val)
                except ValueError:
                    pass
        for key in ("num_ctx", "max_output_tokens", "max_iterations"):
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
            "base_url",
            "api_key",
            "driver",
            "num_ctx",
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

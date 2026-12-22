import tomllib
from pathlib import Path
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from typing import Any, Callable, Dict, Literal

from ayder_cli.core.reasoning import ReasoningEffort, ThinkOption, validate_effort
from ayder_cli.log import get_logger

logger = get_logger("core")

CONFIG_DIR = Path("~/.ayder").expanduser()
CONFIG_PATH = CONFIG_DIR / "config.toml"


def set_config_path(path: "str | Path") -> None:
    """Redirect the global config file location (used by the ``-c/--config`` flag).

    Updates CONFIG_PATH and CONFIG_DIR so every subsequent ``load_config`` (and the
    provider/profile loaders, which read these module globals at call time) use
    *path* instead of the default ``~/.ayder/config.toml``.
    """
    global CONFIG_PATH, CONFIG_DIR
    CONFIG_PATH = Path(path).expanduser().resolve()
    CONFIG_DIR = CONFIG_PATH.parent

# Maintained for test compatibility and initial file generation
DEFAULTS: Dict[str, Any] = {
    "provider": "openai",
    "openai": {
        "driver": "openai",
        "base_url": "http://localhost:11434/v1",
        "api_key": "ollama",
        "model": "qwen3-coder:latest",
    },
    "anthropic": {
        "driver": "anthropic",
        "api_key": "",
        "model": "claude-sonnet-5-5",
    },
    "gemini": {
        "driver": "google",
        "api_key": "",
        "model": "gemini-3-flash",
    },
    # Extra [llm.<name>] profiles written into a freshly created config.toml.
    "extra_llm_profiles": {
        "evren": {
            "driver": "openai",
            "base_url": "https://evren-llmapi.ssyz.org.tr/v1",
            "api_key": "",
            "model": "deepseek-v4-flash",
        },
    },
    "editor": "vim",
    "verbose": False,
    "logging": {
        "file_enabled": True,
        "file_path": ".ayder/log/ayder.log",
        "error_path": ".ayder/log/errors.log",
        "trace_enabled": False,
        "trace_path": ".ayder/log/trace.jsonl",
        "rotation": "10 MB",
        "retention": "7 days",
        "channels": {},
    },
    "max_background_processes": 5,
    "max_concurrent_agents": 5,
}

_PROVIDER_SECTIONS = ("openai", "anthropic", "gemini")
_DRIVER_BY_PROVIDER = {
    "openai": "openai",
    "ollama": "ollama",
    "anthropic": "anthropic",
    "gemini": "google",
    "google": "google",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "dashscope": "dashscope",
    "glm": "glm",
    "zhipu": "zhipu",
}

_DEFAULT_TOML = """\
config_version = "2.0"

[app]
provider = "{provider}"
editor = "{editor}"
verbose = {verbose_str}
max_background_processes = {max_background_processes}
max_concurrent_agents = {max_concurrent_agents}

[logging]
file_enabled = {logging_file_enabled}
file_path = "{logging_file_path}"
rotation = "{logging_rotation}"
retention = "{logging_retention}"

[messaging]
# Accept prompts from peer processes over a local Unix socket.
enabled = true

[llm.openai]
driver = "openai"
base_url = "{openai_base_url}"
api_key = "{openai_api_key}"
model = "{openai_model}"
# Use the model default unless an explicit effort is selected.
reasoning_effort = "default"

[llm.anthropic]
driver = "anthropic"
api_key = "{anthropic_api_key}"
model = "{anthropic_model}"

[llm.gemini]
driver = "google"
api_key = "{gemini_api_key}"
model = "{gemini_model}"

# Ollama profile example:
# [llm.ollama]
# driver = "ollama"
# base_url = "http://localhost:11434"
# model = "gpt-oss:20b"
# reasoning_effort = "medium"
"""


class ContextManagerConfigSection(BaseModel):
    """Context manager configuration section."""
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(default=True)
    # Optional: when unset, the context manager derives the budget from the
    # model's num_ctx. The old fixed 8192 default predates large-context models.
    max_context_tokens: int | None = Field(default=None)
    reserve_ratio: float = Field(default=0.30)
    compaction_threshold: float = Field(default=0.70)
    tool_result_compress_age: int = Field(default=5)
    max_tool_result_length: int = Field(default=2048)
    compress_tool_results: bool = Field(default=True)
    # Master switch for destructive tool-result compression. Compression is
    # known to be too aggressive (it summarizes old tool results in place and
    # thrashes the KV cache), so it is OPT-IN: disabled unless explicitly set.
    # Eviction will replace it in a later phase.
    enable_compression: bool = Field(default=False)

    @field_validator("reserve_ratio", "compaction_threshold")
    @classmethod
    def validate_ratio(cls, v: float) -> float:
        if not 0.0 < v < 1.0:
            raise ValueError("ratio must be between 0 and 1")
        return v

    @field_validator("max_context_tokens")
    @classmethod
    def validate_positive(cls, v: int | None) -> int | None:
        if v is not None and v <= 0:
            raise ValueError("max_context_tokens must be positive")
        return v


class RetryConfigSection(BaseModel):
    """Provider retry / backoff configuration."""
    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(default=True)
    max_attempts: int = Field(default=6)
    initial_delay_seconds: float = Field(default=10.0)
    max_delay_seconds: float = Field(default=30.0)
    backoff_coefficient: float = Field(default=2.0)
    jitter: bool = Field(default=True)
    retry_on_names: tuple[str, ...] = Field(default_factory=tuple)

    @model_validator(mode="before")
    @classmethod
    def cap_default_initial_delay(cls, data: Any) -> Any:
        """Cap an unset initial delay at an explicit, smaller max delay.

        The runtime RetryConfig requires max_delay_seconds >= initial_delay_seconds,
        so a table with only ``max_delay_seconds = 5`` must not inherit the 10 s
        default first delay. An explicit initial_delay_seconds is never touched,
        and nothing is raised here (an invalid [retry] must not make load_config()
        fall back to defaults for the whole file).
        """
        if not isinstance(data, dict) or "initial_delay_seconds" in data:
            return data
        max_delay = data.get("max_delay_seconds")
        default_initial = cls.model_fields["initial_delay_seconds"].default
        if (
            isinstance(max_delay, (int, float))
            and not isinstance(max_delay, bool)
            and 0 <= max_delay < default_initial
        ):
            return {**data, "initial_delay_seconds": float(max_delay)}
        return data

    @field_validator("max_attempts")
    @classmethod
    def validate_max_attempts(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("max_attempts must be positive")
        return v

    @field_validator("initial_delay_seconds", "max_delay_seconds")
    @classmethod
    def validate_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("delay seconds must be non-negative")
        return v

    @field_validator("backoff_coefficient")
    @classmethod
    def validate_backoff_coefficient(cls, v: float) -> float:
        if v < 1.0:
            raise ValueError("backoff_coefficient must be >= 1.0")
        return v

    @field_validator("retry_on_names", mode="before")
    @classmethod
    def coerce_tuple(cls, v: Any) -> Any:
        if isinstance(v, list):
            return tuple(v)
        return v


def _coerce_skills_setting(value: Any) -> Any:
    """Accept None, a list of names, or "none" (any case). [] means "none"."""
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip().lower() == "none":
            return "none"
        raise ValueError('skills must be "none" or a list of skill names')
    if isinstance(value, list):
        if not value:
            return "none"
        if not all(isinstance(item, str) and item.strip() for item in value):
            raise ValueError("skills must list non-empty skill names")
        return [item.strip() for item in value]
    raise ValueError('skills must be "none" or a list of skill names')


class Config(BaseModel):
    """Unified configuration model with validation."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    config_version: str = Field(default="2.0")
    provider: str = Field(default="openai")
    driver: str = Field(default="openai")
    base_url: str | None = Field(default="http://localhost:11434/v1")
    api_key: str = Field(default="ollama")
    model: str = Field(default="qwen3-coder:latest")
    # For the old context managers only, until they are gone. No file sets it.
    num_ctx: int = Field(default=65536)
    editor: str = Field(default="vim")
    # Default to the terminal-respecting ayder layout (ANSI passthrough) so a
    # fresh install honours the user's own terminal background/palette out of the
    # box. Set theme = "claude" for the fixed-RGB navy look.
    theme: str = Field(default="ayder")
    # Palette = the Textual App.theme the ayder LAYOUT is painted with.
    # "auto" inherits the layout theme's own default palette (ayder-dark ->
    # ayder-dark/ansi, ayder-light -> ayder-light/ansi), i.e. ansi passthrough
    # that respects the terminal. Set an RGB Textual theme (monokai, dracula,
    # nord …) to overlay a fixed palette on the same layout. Ignored by the
    # self-contained 'claude' theme.
    palette: str = Field(default="auto")
    verbose: bool = Field(default=False)
    logging_level: str | None = Field(default=None)
    logging_file_enabled: bool = Field(default=True)
    logging_file_path: str = Field(default=".ayder/log/ayder.log")
    logging_error_path: str = Field(default=".ayder/log/errors.log")
    logging_trace_enabled: bool = Field(default=False)
    logging_trace_path: str = Field(default=".ayder/log/trace.jsonl")
    logging_rotation: str = Field(default="10 MB")
    logging_retention: str = Field(default="7 days")
    logging_channels: dict[str, str] = Field(default_factory=dict)
    max_background_processes: int = Field(default=5)
    # Local Unix-socket inbox that accepts prompts from peer processes.
    messaging_enabled: bool = Field(default=True)
    # The user's caps on the model's context and on one reply. Unset: the provider's
    # own. A profile or an agent sets either; [app] may hold a default for the reply's.
    max_context_tokens: int | None = Field(default=None)
    max_output_tokens: int | None = Field(default=None)
    # 0 = unlimited: let the context manager's token budget + compaction be the
    # bound. The old fixed 30 predates large-context models and thrashes a tiny
    # history window on a big context.
    max_history_messages: int = Field(default=0)
    # LLM calls per user turn before the loop stops; 0 = unlimited (default).
    max_iterations: int = Field(default=0)
    # Seconds the LLM stream may stay silent (before its first chunk or between
    # chunks) before the attempt fails and is retried. It also bounds one whole
    # lookup of the model's limits, however many requests that takes; a lookup
    # that runs out leaves the limits unknown and is not retried. 0 = no timeout
    # for either (default): the cap is the user's choice. Set per
    # [llm.<provider>] profile, or in [app] as a default for every profile.
    request_timeout_seconds: float = Field(default=0.0)
    # LLM requests this profile may have in flight at once, shared by the main
    # chat and its agents. 0 = unlimited (default): the number is the user's
    # choice. Set per [llm.<provider>] profile, or in [app] as a default.
    max_concurrent_requests: int = Field(default=0)
    prompt: str = Field(default="STANDARD")
    chat_protocol: str = Field(default="ollama")
    # Ollama thinking mode. Defaults on because most local models in the
    # primary path support it; set ``think = false`` in an [llm.*] profile for
    # models that do not. Ollama also accepts "low", "medium", and "high".
    think: ThinkOption = Field(default=True)
    reasoning_effort: ReasoningEffort = None
    stop_sequences: list[str] = Field(default_factory=list)
    tool_tags: list[str] = Field(default_factory=lambda: ["core", "metadata"])
    # Skills the model may use: None = the built-in skills, "none" = no skill
    # tool, or a strict list of names. `skills` comes from [app];
    # `profile_skills` from the active [llm.<provider>] profile and wins over
    # it. Agents read their file's skills, then their own profile_skills.
    skills: list[str] | Literal["none"] | None = Field(default=None)
    profile_skills: list[str] | Literal["none"] | None = Field(default=None)
    context_manager: ContextManagerConfigSection = Field(default_factory=ContextManagerConfigSection)
    retry: RetryConfigSection = Field(default_factory=RetryConfigSection)
    agent_timeout: int = Field(default=600)
    max_concurrent_agents: int = Field(default=5)

    @model_validator(mode="before")
    @classmethod
    def flatten_nested_sections(cls, data: Any) -> Any:
        """Flatten v2 TOML sections into flat fields."""
        if not isinstance(data, dict):
            return data

        new_data = data.copy()

        app_section = data.get("app")
        if isinstance(app_section, dict):
            new_data.pop("app", None)
            # num_ctx is no longer read, and a context cap belongs to one profile.
            new_data.update({
                key: value for key, value in app_section.items()
                if key not in ("num_ctx", "max_context_tokens")
            })

        # [ui] section: 'theme' (layout) and 'palette' (App.theme) map to fields.
        ui_section = data.get("ui")
        if isinstance(ui_section, dict):
            new_data.pop("ui", None)
            if "theme" in ui_section:
                new_data["theme"] = ui_section["theme"]
            if "palette" in ui_section:
                new_data["palette"] = ui_section["palette"]

        provider = str(new_data.get("provider", DEFAULTS["provider"]))

        llm_section = data.get("llm")
        if isinstance(llm_section, dict):
            profile = llm_section.get(provider)
            if not isinstance(profile, dict):
                available = ", ".join(sorted(llm_section)) or "<none>"
                default_profile = llm_section.get(DEFAULTS["provider"])
                if isinstance(default_profile, dict):
                    profile = default_profile
                    logger.error(
                        "Provider {!r} has no [llm.{}] profile; falling back to the "
                        "default [llm.{}] profile. Available profiles: {}. Fix the "
                        "provider name or add an [llm.{}] section.",
                        provider, provider, DEFAULTS["provider"], available, provider,
                    )
                else:
                    logger.error(
                        "Provider {!r} has no [llm.{}] profile and no default "
                        "[llm.{}] profile exists; the driver will default to "
                        "'openai' with built-in endpoint defaults. Available "
                        "profiles: {}. Fix the provider name or add an [llm.{}] "
                        "section.",
                        provider, provider, DEFAULTS["provider"], available, provider,
                    )
            if isinstance(profile, dict):
                profile = dict(profile)
                profile.pop("num_ctx", None)
                if "skills" in profile:
                    # Kept apart from [app]'s value so agents can tell a
                    # provider's setting from the session's (spec 4.10).
                    new_data["profile_skills"] = profile.pop("skills")
                new_data.update(profile)
            new_data.pop("llm", None)

        if "driver" not in new_data:
            new_data["driver"] = _DRIVER_BY_PROVIDER.get(provider, "openai")

        if "logging" in data and isinstance(data["logging"], dict):
            section_data = new_data.pop("logging")
            for key, value in section_data.items():
                field_name = key if key.startswith("logging_") else f"logging_{key}"
                new_data[field_name] = value

        if "messaging" in data and isinstance(data["messaging"], dict):
            section_data = new_data.pop("messaging")
            for key, value in section_data.items():
                field_name = (
                    key if key.startswith("messaging_") else f"messaging_{key}"
                )
                new_data[field_name] = value

        return new_data

    @field_validator("skills", "profile_skills", mode="before")
    @classmethod
    def validate_skills(cls, v: Any) -> Any:
        return _coerce_skills_setting(v)

    def session_skills(self) -> list[str] | Literal["none"] | None:
        """The main session's setting: the profile's, else [app]'s."""
        return self.profile_skills if self.profile_skills is not None else self.skills

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("provider must be a non-empty profile name")
        return v

    @field_validator("driver")
    @classmethod
    def validate_driver(cls, v: str) -> str:
        valid = (
            "openai", "ollama", "deepseek",
            "anthropic", "google",
            "qwen", "dashscope", "glm", "zhipu",
        )
        if v not in valid:
            logger.error(
                "Unsupported driver (value_chars={}); must be one of: {}. Fix "
                "the driver in your [llm.<provider>] profile.",
                len(v), ", ".join(valid),
            )
            raise ValueError(f"driver must be one of: {', '.join(valid)}")
        return v

    @field_validator("num_ctx")
    @classmethod
    def validate_num_ctx(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("num_ctx must be positive")
        return v

    @field_validator("max_background_processes")
    @classmethod
    def validate_max_background_processes(cls, v: int) -> int:
        if v < 1 or v > 20:
            raise ValueError("max_background_processes must be between 1 and 20")
        return v

    @field_validator("max_context_tokens", "max_output_tokens")
    @classmethod
    def validate_cap(cls, v: int | None, info: ValidationInfo) -> int | None:
        if v is not None and v <= 0:
            raise ValueError(f"{info.field_name} must be positive")
        return v

    @field_validator("max_history_messages")
    @classmethod
    def validate_max_history_messages(cls, v: int) -> int:
        if v < 0:
            raise ValueError("max_history_messages must be non-negative (0 = unlimited)")
        return v

    @field_validator("max_iterations")
    @classmethod
    def validate_max_iterations(cls, v: int) -> int:
        if v < 0:
            raise ValueError("max_iterations must be non-negative (0 = unlimited)")
        return v

    @field_validator("request_timeout_seconds")
    @classmethod
    def validate_request_timeout_seconds(cls, v: float) -> float:
        if v < 0:
            raise ValueError("request_timeout_seconds must be >= 0 (0 = no timeout)")
        return v

    @field_validator("max_concurrent_requests")
    @classmethod
    def validate_max_concurrent_requests(cls, v: int) -> int:
        if v < 0:
            raise ValueError("max_concurrent_requests must be >= 0 (0 = unlimited)")
        return v

    @model_validator(mode="after")
    def validate_reasoning_settings(self) -> "Config":
        validate_effort(self.driver, self.reasoning_effort)
        return self

    @field_validator("agent_timeout")
    @classmethod
    def validate_agent_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("agent_timeout must be positive")
        return v

    @field_validator("max_concurrent_agents")
    @classmethod
    def validate_max_concurrent_agents(cls, v: int) -> int:
        if v < 1 or v > 20:
            raise ValueError("max_concurrent_agents must be between 1 and 20")
        return v

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, v: str | None) -> str | None:
        if v is not None and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("base_url must start with http:// or https://")
        return v

    @field_validator("logging_level")
    @classmethod
    def validate_logging_level(cls, v: str | None) -> str | None:
        from ayder_cli.log import LOG_LEVELS

        if v is None:
            return None
        level = v.strip().upper()
        if not level:
            return None
        if level not in LOG_LEVELS:
            raise ValueError(f"logging_level must be one of {', '.join(LOG_LEVELS)}")
        return level

    @field_validator("logging_channels")
    @classmethod
    def validate_logging_channels(cls, v: dict[str, str]) -> dict[str, str]:
        from ayder_cli.log import LOG_LEVELS, SELECTABLE_CHANNELS

        for channel, level in v.items():
            if channel not in SELECTABLE_CHANNELS:
                raise ValueError(
                    f"Unknown log channel {channel!r} in [logging.channels]. "
                    f"Expected one of: {', '.join(SELECTABLE_CHANNELS)}"
                )
            if str(level).strip().upper() not in LOG_LEVELS:
                raise ValueError(
                    f"Invalid level {level!r} for channel {channel!r}. "
                    f"Expected one of: {', '.join(LOG_LEVELS)}"
                )
        return {k: str(val).strip().upper() for k, val in v.items()}


def config_from(data: dict[str, Any]) -> Config:
    """The config that a file's tables make. What a file still says about the old context
    managers is read by nobody, so it cannot be wrong either."""
    app = data.get("app")
    if isinstance(app, dict):
        data = {**data, "app": {k: v for k, v in app.items() if k != "max_history_messages"}}
    return Config(**{key: value for key, value in data.items() if key != "context_manager"})


def load_config_for_provider(provider: str) -> Config:
    """Load config from ~/.ayder/config.toml with a specific provider active.

    Re-reads the TOML file and overrides the provider key before flattening,
    so the returned Config has the chosen provider's settings merged in.
    """
    from ayder_cli.core.config_migration import ensure_latest_config

    ensure_latest_config(CONFIG_PATH, defaults=DEFAULTS)

    if not CONFIG_PATH.exists():
        return Config(provider=provider)

    with open(CONFIG_PATH, "rb") as f:
        try:
            data = tomllib.load(f)
        except Exception:  # noqa: BLE001 - config-read boundary: an unreadable or malformed user TOML must degrade to defaults
            logger.opt(exception=True).warning(
                "Failed to load config at {}; using defaults for provider {!r}",
                CONFIG_PATH,
                provider,
            )
            return Config(provider=provider)

    app = data.get("app")
    if isinstance(app, dict):
        app["provider"] = provider
    else:
        data["app"] = {"provider": provider}
    return config_from(data)


def list_provider_profiles() -> list[str]:
    """Return available provider profile names from [llm.<name>] config sections."""
    from ayder_cli.core.config_migration import ensure_latest_config

    ensure_latest_config(CONFIG_PATH, defaults=DEFAULTS)

    if not CONFIG_PATH.exists():
        return [DEFAULTS["provider"]]

    try:
        with open(CONFIG_PATH, "rb") as f:
            data = tomllib.load(f)
    except Exception:  # noqa: BLE001 - config-read boundary: an unreadable or malformed user TOML must degrade to defaults
        logger.opt(exception=True).warning(
            "Failed to load config at {}; no provider profiles available",
            CONFIG_PATH,
        )
        return [DEFAULTS["provider"]]

    llm = data.get("llm")
    if isinstance(llm, dict):
        profiles = [name for name, section in llm.items() if isinstance(section, dict)]
        if profiles:
            return sorted(dict.fromkeys(profiles))

    app = data.get("app")
    if isinstance(app, dict):
        provider = app.get("provider")
        if isinstance(provider, str) and provider.strip():
            return [provider.strip()]

    return [DEFAULTS["provider"]]


def load_config(
    *,
    notify_migration: bool = False,
    output: Callable[[str], None] | None = None,
) -> Config:
    """Load config from ~/.ayder/config.toml, creating it with defaults if missing."""
    from ayder_cli.core.config_migration import ensure_latest_config

    ensure_latest_config(
        CONFIG_PATH, defaults=DEFAULTS, notify=notify_migration, output=output
    )

    with open(CONFIG_PATH, "rb") as f:
        try:
            data = tomllib.load(f)
            return config_from(data)
        except Exception:  # noqa: BLE001 - config-read boundary: parse plus validation over arbitrary user keys
            logger.opt(exception=True).warning(
                "Failed to load config at {}; using defaults",
                CONFIG_PATH,
            )
            return Config()

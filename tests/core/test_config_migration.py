"""Tests for config migration to v2.0."""

import tomllib

import pytest

from ayder_cli.core import config as config_module
from ayder_cli.core.config import DEFAULTS, Config, load_config, load_config_for_provider
from ayder_cli.core.config_migration import ensure_latest_config


def test_migrates_legacy_config_and_creates_backup(tmp_path):
    config_dir = tmp_path / ".ayder"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(
        """provider = "openai"

[openai]
base_url = "https://example.com/v1"
api_key = "legacy-key"
model = "legacy-model"
num_ctx = 12345

[editor]
editor = "nano"

[logging]
file_enabled = false
file_path = "logs/custom.log"
""",
        encoding="utf-8",
    )

    notices: list[str] = []
    notice = ensure_latest_config(
        config_path,
        defaults=DEFAULTS,
        notify=True,
        output=notices.append,
    )

    backup_path = config_dir / "config.toml.bak"
    assert backup_path.exists()
    assert notice is not None
    assert notices == [notice]

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert data["config_version"] == "2.0"
    assert data["app"]["provider"] == "openai"
    assert data["app"]["editor"] == "nano"
    assert data["logging"]["file_enabled"] is False
    assert data["logging"]["file_path"] == "logs/custom.log"
    assert data["llm"]["openai"]["driver"] == "openai"
    assert data["llm"]["openai"]["model"] == "legacy-model"
    assert "num_ctx" not in data["llm"]["openai"]


def test_malformed_legacy_config_resets_to_fresh_v2_with_backup(tmp_path):
    config_dir = tmp_path / ".ayder"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    invalid_toml = "provider = \"openai\"\n[openai\napi_key = \"broken\""
    config_path.write_text(invalid_toml, encoding="utf-8")

    notice = ensure_latest_config(config_path, defaults=DEFAULTS, notify=True, output=lambda _: None)

    backup_path = config_dir / "config.toml.bak"
    assert backup_path.exists()
    assert backup_path.read_text(encoding="utf-8") == invalid_toml
    assert notice is not None

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert data["config_version"] == "2.0"
    assert "app" in data
    assert "llm" in data


def test_v2_config_is_not_rewritten(tmp_path):
    config_dir = tmp_path / ".ayder"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(
        """config_version = "2.0"

[app]
provider = "openai"
editor = "vim"
verbose = false
max_background_processes = 5

[logging]
file_enabled = true
file_path = ".ayder/log/ayder.log"
rotation = "10 MB"
retention = "7 days"

[llm.openai]
driver = "openai"
base_url = "http://localhost:11434/v1"
api_key = "ollama"
model = "qwen3-coder:latest"
num_ctx = 65536
""",
        encoding="utf-8",
    )

    notice = ensure_latest_config(config_path, defaults=DEFAULTS)

    assert notice is None
    assert not (config_dir / "config.toml.bak").exists()


def test_migrates_legacy_ollama_config_with_correct_driver(tmp_path):
    """H3: Legacy config with provider='ollama' must migrate with driver='ollama', not 'openai'."""
    import tomllib

    config_dir = tmp_path / ".ayder"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(
        """provider = "ollama"

[ollama]
base_url = "http://localhost:11434/v1"
api_key = "ollama"
model = "qwen3-coder:latest"
num_ctx = 65536
""",
        encoding="utf-8",
    )

    ensure_latest_config(config_path, defaults=DEFAULTS, notify=True, output=lambda _: None)

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert data["config_version"] == "2.0"
    assert data["app"]["provider"] == "ollama"
    assert data["llm"]["ollama"]["driver"] == "ollama", (
        "Ollama migration set driver='openai' instead of 'ollama' — "
        "_DRIVER_BY_PROVIDER in config_migration.py is missing 'ollama' entry"
    )


@pytest.mark.parametrize("name", ["qwen", "dashscope"])
@pytest.mark.parametrize("text", [
    'provider = "{0}"\n[llm.{0}]\napi_key = "CANARY"\nmodel = "m"\n',
    '[app]\nprovider = "{0}"\n[llm.{0}]\napi_key = "CANARY"\nmodel = "m"\n',
    '[openai]\napi_key = "own"\n[llm]\nprovider = "{0}"\napi_key = "CANARY"\nmodel = "m"\n',
    '[openai]\napi_key = "own"\n[llm]\nprovider = "{0} "\napi_key = "CANARY"\nmodel = "m"\n',
], ids=["nested", "app-table", "flat", "flat-with-a-space"])
def test_migration_keeps_a_removed_driver_and_its_key_apart(tmp_path, monkeypatch, name, text):
    """Baseline regression: without a config_version, such a profile became an OpenAI one or gave
    its key to the one there was, and with an [app] table ayder started with another provider."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text(text.format(name))

    config = load_config()

    assert (config.provider, config.driver, config.api_key) == (name, name, "CANARY")
    own = "own" if "own" in text else DEFAULTS["openai"]["api_key"]
    assert load_config_for_provider("openai").api_key == own


@pytest.mark.parametrize("name", ["google", "glm", "deepseek"])
def test_migration_keeps_a_gateway_and_its_key_together(tmp_path, name):
    """Preservation: such a profile without a driver is an OpenAI-compatible one. The native
    drivers of that name would send its key to their own service."""
    path = tmp_path / "config.toml"
    path.write_text(f'provider = "{name}"\n[llm.{name}]\nbase_url = "https://gw.test/v1"\n'
                    'api_key = "k"\nmodel = "m"\n')

    ensure_latest_config(path, defaults=DEFAULTS)

    config = Config(**tomllib.loads(path.read_text(encoding="utf-8")))
    assert (config.driver, config.base_url, config.api_key) == ("openai", "https://gw.test/v1", "k")

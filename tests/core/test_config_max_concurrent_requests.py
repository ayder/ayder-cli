"""The ``max_concurrent_requests`` setting.

Kind: new interface. How many LLM requests one profile may have in flight at once,
shared by the main chat and its agents. The number is the user's choice: the
default is 0, which means unlimited. Kept out of tests/core/test_config.py, which
poe test ignores.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ayder_cli.core import config as config_module
from ayder_cli.core.config import Config, load_config_for_provider

_TOML = """config_version = "2.0"

[app]
provider = "plain"
{app_extra}

[llm.plain]
driver = "openai"
base_url = "http://localhost:1/v1"
api_key = "x"
model = "m"
{plain_extra}
"""


def _write_config(tmp_path, monkeypatch, body: str) -> None:
    path = tmp_path / ".ayder" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(body)
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)


def test_default_is_zero_which_means_unlimited():
    assert Config().max_concurrent_requests == 0


def test_a_profile_value_wins_over_the_app_default(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, _TOML.format(
        app_extra="max_concurrent_requests = 5", plain_extra="max_concurrent_requests = 3"))

    assert load_config_for_provider("plain").max_concurrent_requests == 3


def test_the_app_section_is_a_default(tmp_path, monkeypatch):
    _write_config(tmp_path, monkeypatch, _TOML.format(
        app_extra="max_concurrent_requests = 5", plain_extra=""))

    assert load_config_for_provider("plain").max_concurrent_requests == 5


def test_a_negative_value_is_rejected():
    with pytest.raises(ValidationError, match="max_concurrent_requests must be >= 0"):
        Config(max_concurrent_requests=-1)

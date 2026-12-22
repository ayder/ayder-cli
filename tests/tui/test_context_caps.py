"""The app sends the caps of the profile it is on (Context 2, steps 8 and 9, A29, A35).

The real ``AyderApp`` runs over a real temporary profile, and the SDK's own client sends to a
scripted server. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import pytest

from ayder_cli.core import config as config_module
from ayder_cli.tui.app import AyderApp
from tests.providers.ollama_http import OllamaServer, event, stream
from tests.tui.pilot_wait import until
from tests.tui.test_facts_lifecycle import _idle, _type

_PROFILES = """config_version = "2.0"
[app]
provider = "large"
[llm.large]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
max_context_tokens = 8192
max_output_tokens = 1024
stop_sequences = ["END"]
[llm.small]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
max_output_tokens = 2048
stop_sequences = ["STOP"]
[llm.plain]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
"""


@pytest.fixture
def config_file(tmp_path, monkeypatch, install_global_plugins):
    install_global_plugins()
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path / "config.toml"


@pytest.fixture
def server(monkeypatch) -> OllamaServer:
    return OllamaServer(
        stream(event("ok", done=True, done_reason="stop")), ps={"models": []}
    ).patch(monkeypatch)


@pytest.mark.asyncio
async def test_switch_takes_the_profiles_caps(config_file, server):
    """Baseline regression: the server hears of no cap and no stop sequence, and the loop keeps the
    reply cap and the stop sequences of the profile that was left."""
    config_file.write_text(_PROFILES)
    app = AyderApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        for profile in ("large", "small", "plain"):
            if app.config.provider != profile:
                await _type(pilot, f"/provider {profile}")
                await until(pilot, lambda: app.config.provider == profile)
            await _type(pilot, "hi")
            await pilot.pause()
            await _idle(app, pilot)

    assert [body.get("options") for body in server.chats] == [
        {"num_ctx": 8192, "num_predict": 1024, "stop": ["END"]},
        {"num_predict": 2048, "stop": ["STOP"]},
        None,
    ]

"""The native Qwen driver sends each request to the endpoint of its profile.

The profiles are read from a config file and the requests go through the real SDK; only the adapter
of ``requests`` under it is scripted. Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import io
import json

import pytest
import requests

from ayder_cli.core import config as config_module
from ayder_cli.providers.orchestrator import ProviderOrchestrator

PATH = "/services/aigc/text-generation/generation"
FRANKFURT = "https://ws-1.eu-central-1.maas.aliyuncs.com/api/v1"
TOKYO = "https://ws-2.ap-northeast-1.maas.aliyuncs.com/api/v1"
BEIJING = "https://dashscope.aliyuncs.com/api/v1"  # the SDK's own default

CONFIG = f"""
config_version = "2.0"

[app]
provider = "frankfurt"

[llm.frankfurt]
driver = "qwen"
base_url = "{FRANKFURT}"
api_key = "key-frankfurt"
model = "qwen-plus"

[llm.tokyo]
driver = "qwen"
base_url = "{TOKYO}/"
api_key = "key-tokyo"
model = "qwen-plus"

[llm.plain]
driver = "qwen"
api_key = "key-plain"
model = "qwen-plus"
"""


@pytest.fixture
def sent(monkeypatch, tmp_path) -> list[tuple[str, str]]:
    """The URL and the key of every request that reached the wire."""
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    seen: list[tuple[str, str]] = []

    def send(self, request, **kwargs):
        seen.append((request.url, request.headers["Authorization"]))
        streamed = request.headers.get("X-DashScope-SSE") == "enable"
        body = json.dumps({"request_id": "r", "output": {"choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": "tamam"}}]}})
        answer = requests.Response()
        answer.status_code, answer.url, answer.request = 200, request.url, request
        answer.headers["Content-Type"] = "text/event-stream" if streamed else "application/json"
        answer.raw = io.BytesIO((f"data:{body}\n\n" if streamed else body).encode())
        return answer

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return seen


async def _ask(profile: str, mode: str) -> str:
    provider = ProviderOrchestrator().create(config_module.load_config_for_provider(profile))
    messages = [{"role": "user", "content": "selam"}]
    if mode == "chat":
        return (await provider.chat(messages, "qwen-plus")).content
    return "".join([c.content async for c in provider.stream_with_tools(messages, "qwen-plus")])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_each_profile_has_its_own_endpoint(sent, mode):
    """Baseline regression: every request goes to the SDK's default endpoint in Beijing."""
    replies = [await _ask(profile, mode) for profile in ("frankfurt", "tokyo", "frankfurt")]

    assert replies == ["tamam"] * 3
    assert sent == [
        (FRANKFURT + PATH, "Bearer key-frankfurt"),
        (TOKYO + PATH, "Bearer key-tokyo"),
        (FRANKFURT + PATH, "Bearer key-frankfurt"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_a_profile_without_a_base_url_keeps_the_sdk_default(sent, mode):
    """Preservation: such a profile's config names a local Ollama, ayder's general default. The
    request goes to the SDK's endpoint, also after one that had its own."""
    await _ask("frankfurt", mode)
    assert await _ask("plain", mode) == "tamam"

    assert sent[-1] == (BEIJING + PATH, "Bearer key-plain")

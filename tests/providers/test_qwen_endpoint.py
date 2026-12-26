"""The native Qwen driver sends each request to the endpoint of its profile, on the path that
serves the model.

The profiles are read from a config file and the requests go through the real SDK; only the adapter
of ``requests`` under it is scripted. It answers in the shapes the live hosts sent on 2026-12-26:
each model is served on one path and refused on the other. Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace

import pytest
import requests

from ayder_cli.context.facts import ContextOverflow, Stop, Usage
from ayder_cli.core import config as config_module
from ayder_cli.providers.impl.qwen import QwenStreamError
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from tests.providers.facts_suite import TOOLS, collect

PATH = "/services/aigc/text-generation/generation"
MULTIMODAL = "/services/aigc/multimodal-generation/generation"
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

URL_ERROR = "url error, please check url！ For details, see: https://www.alibabacloud.com/help"
TOO_LONG = "Range of input length should be [1, 991808], but got 1200000"
COUNTS = {"input_tokens": 29, "output_tokens": 18,
          "output_tokens_details": {"reasoning_tokens": 14},
          "prompt_tokens_details": {"cached_tokens": 5}}


def _event(message: dict, finish: str = "null", usage: dict | None = None) -> dict:
    return {"request_id": "r", "usage": usage or {}, "output": {"choices": [
        {"finish_reason": finish, "message": {"role": "assistant", **message}}]}}


def _call(index: int, arguments: str, call_id: str = "", **name: str) -> dict:
    return {"index": index, "id": call_id, "type": "function",
            "function": {"arguments": arguments, **name}}


# What serves a model: its path, the events of a streamed reply, and the reply in one piece.
TEXT = (PATH, [_event({"content": "tamam"}, "stop")], _event({"content": "tamam"}, "stop"))
TEXT_THINKING = (
    PATH,
    [_event({"content": "", "reasoning_content": "kısa"}),
     _event({"content": "tamam", "reasoning_content": ""}, "stop", COUNTS)],
    _event({"content": "tamam", "reasoning_content": "kısa"}, "stop", COUNTS),
)
THINKING = (
    MULTIMODAL,
    [_event({"content": [], "reasoning_content": "kı"}),
     _event({"content": [], "reasoning_content": "sa"}),
     _event({"content": [{"text": "ta"}], "reasoning_content": ""}),
     _event({"content": [{"text": "mam"}]}),
     _event({"content": []}, "stop", COUNTS)],
    _event({"content": [{"text": "tamam"}], "reasoning_content": "kısa"}, "stop", COUNTS),
)
CALLING = (
    MULTIMODAL,
    [_event({"content": [], "tool_calls": [call]}) for call in (
        _call(0, "", "call_a", name="read_file"), _call(0, '{"path": '), _call(0, '"a.txt"}'),
        _call(1, "", "call_b", name="read_file"), _call(1, '{"path": "b.txt"}'))]
    + [_event({"content": []}, "tool_calls", COUNTS)],
    _event({"content": [], "tool_calls": [
        _call(0, '{"path": "a.txt"}', "call_a", name="read_file"),
        _call(1, '{"path": "b.txt"}', "call_b", name="read_file")]}, "tool_calls", COUNTS),
)
MODELS = {"qwen-plus": TEXT, "qwen-plus-thinking": TEXT_THINKING, "qwen4-max": THINKING,
          "qwen4-max-calling": CALLING}


def _answer(url: str, model: str, streamed: bool) -> tuple[int, dict | list[dict]]:
    path, events, whole = MODELS.get(model, (MULTIMODAL if model == "too-long" else "", [], {}))
    error = TOO_LONG if path and url.endswith(path) else URL_ERROR
    if model not in MODELS or not url.endswith(path):
        return 400, {"request_id": "r", "code": "InvalidParameter", "message": error}
    return 200, events if streamed else whole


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
        status, body = _answer(request.url, json.loads(request.body)["model"], streamed)
        events = isinstance(body, list)
        answer = requests.Response()
        answer.status_code, answer.url, answer.request = status, request.url, request
        answer.headers["Content-Type"] = "text/event-stream" if events else "application/json"
        answer.raw = io.BytesIO(("".join(f"data:{json.dumps(event)}\n\n" for event in body)
                                 if events else json.dumps(body)).encode())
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


both_modes = pytest.mark.parametrize("mode", ["chat", "stream"])


def _frankfurt():
    return ProviderOrchestrator().create(config_module.load_config_for_provider("frankfurt"))


def _paths(sent: list[tuple[str, str]]) -> list[str]:
    assert {key for _, key in sent} == {"Bearer key-frankfurt"}
    return [url.removeprefix(FRANKFURT) for url, _ in sent]


@pytest.mark.asyncio
@both_modes
async def test_a_multimodal_model_is_asked_on_its_own_path(sent, loguru_caplog, mode):
    """Baseline regression: the driver knows the text path only and ends with "url error"."""
    provider = _frankfurt()

    replies = [await collect(provider, mode, tools=None, model="qwen4-max") for _ in range(2)]

    for reply in replies:
        assert (reply.error, reply.text, reply.reasoning) == (None, "tamam", "kısa")
        [facts] = reply.facts
        assert replace(facts, request_chars=0) == Usage(29, 18, 14, 5, Stop.END, 0)
    # The refusal is met once: the driver keeps the path of a model.
    assert _paths(sent) == [PATH, MULTIMODAL, MULTIMODAL]
    assert loguru_caplog.only("ERROR").messages == []


@pytest.mark.asyncio
@both_modes
async def test_tool_calls_on_the_multimodal_path(sent, mode):
    """Baseline regression: as above."""
    reply = await collect(_frankfurt(), mode, tools=TOOLS, model="qwen4-max-calling")

    assert (reply.error, reply.text) == (None, "")
    assert reply.calls == [("read_file", {"path": "a.txt"}), ("read_file", {"path": "b.txt"})]
    assert reply.ids == ["call_a", "call_b"]
    assert reply.facts[0].stop is Stop.TOOL_CALLS


@pytest.mark.asyncio
async def test_the_path_belongs_to_the_model(sent):
    """Baseline regression: as above. A text model asked after a multimodal one keeps its path."""
    provider = _frankfurt()

    for model in ("qwen4-max", "qwen-plus", "qwen4-max"):
        assert (await collect(provider, "stream", tools=None, model=model)).text == "tamam"

    assert _paths(sent) == [PATH, MULTIMODAL, PATH, MULTIMODAL]


@pytest.mark.asyncio
@both_modes
async def test_a_refusal_for_length_on_the_multimodal_path(sent, mode):
    """Baseline regression: the request never reaches the path that measures it."""
    reply = await collect(_frankfurt(), mode, tools=None, model="too-long")

    assert isinstance(reply.error, ContextOverflow)
    assert (reply.error.window, reply.error.request) == (991808, 1200000)
    assert _paths(sent) == [PATH, MULTIMODAL]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, error", [("chat", RuntimeError), ("stream", QwenStreamError)])
async def test_a_model_that_neither_path_serves(sent, mode, error):
    """Baseline regression: only the text path is asked. The error the user sees is the same."""
    reply = await collect(_frankfurt(), mode, tools=None, model="nowhere")

    assert type(reply.error) is error
    assert URL_ERROR in (str(reply.error) if mode == "chat" else reply.error.body)
    assert _paths(sent) == [PATH, MULTIMODAL]


@pytest.mark.asyncio
@both_modes
async def test_the_thinking_of_a_text_model(sent, mode):
    """Baseline regression: the driver drops the thinking and its token count."""
    reply = await collect(_frankfurt(), mode, tools=None, model="qwen-plus-thinking")

    assert (reply.error, reply.text, reply.reasoning) == (None, "tamam", "kısa")
    assert replace(reply.facts[0], request_chars=0) == Usage(29, 18, 14, 5, Stop.END, 0)
    assert _paths(sent) == [PATH]

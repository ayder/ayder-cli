"""An error event in an open Claude stream is retried like the same error as a response.

The event comes in a response with status 200, so the SDK raises its bare
``APIStatusError`` for every type. The real SDK client runs over scripted HTTP answers.
"""

import anthropic
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers.impl.claude import ClaudeProvider
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.providers.llm_http_fakes import (
    RecordingSleep,
    Script,
    anthropic_stream_error,
    patch_anthropic,
    stream_ok,
)


async def _ask(monkeypatch, script: Script, shown: list[str]) -> None:
    """One request through the retry layer; its text goes to ``shown`` as it arrives."""
    patch_anthropic(monkeypatch, script)
    driver = ClaudeProvider(Config(provider="p", driver="anthropic", api_key="k", model="m"))
    provider = RetryingProvider(driver, RetryConfig(max_attempts=3), sleep=RecordingSleep())
    async for chunk in provider.stream_with_tools(
        [{"role": "user", "content": "hi"}], "m", options={"max_output_tokens": 1024}
    ):
        shown.append(chunk.content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["overloaded_error", "api_error", "rate_limit_error", "timeout_error"]
)
async def test_a_transient_error_before_the_reply_is_retried(kind, monkeypatch):
    """Baseline regression: the turn ended with the error, with nothing shown yet."""
    script = Script([anthropic_stream_error(kind), stream_ok("anthropic")])
    shown: list[str] = []

    await _ask(monkeypatch, script, shown)

    assert "".join(shown) == "ok"
    assert len(script.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "text"), [("overloaded_error", "Hel"), ("invalid_request_error", "")],
    ids=["reply has begun", "request is wrong"],
)
async def test_other_errors_in_a_stream_end_the_turn(kind, text, monkeypatch):
    """Preservation: shown text is not asked for twice, and a refused request is refused again."""
    script = Script([anthropic_stream_error(kind, text), stream_ok("anthropic")])
    shown: list[str] = []

    with pytest.raises(anthropic.APIStatusError, match=f"a {kind}"):
        await _ask(monkeypatch, script, shown)

    assert "".join(shown) == text
    assert len(script.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [{"code": "broken"}, ["broken"]], ids=["object", "list"])
async def test_an_error_of_an_unknown_shape_is_shown_as_it_came(kind, monkeypatch):
    """Baseline regression: a type that is no text ended the turn with ayder's own TypeError."""
    script = Script([anthropic_stream_error(kind), stream_ok("anthropic")])

    with pytest.raises(anthropic.APIStatusError, match="broken"):
        await _ask(monkeypatch, script, [])

    assert len(script.requests) == 1

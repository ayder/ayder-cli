"""A provider retry shows a notice in the chat before its backoff sleep.

Before 2.5.9 retries were only logged, so a busy server left the chat silent
for minutes. The notice names the reason, the wait and the attempt coming up,
and ends with the error's own text on one line, as the failed turn would show it;
for an evren concurrency refusal it names the code and the reported limit.
"""

from __future__ import annotations

import functools

import httpx as ollama_httpx
import httpx2 as httpx
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers.evren import concurrency_limit_from
from ayder_cli.providers.impl.openai import OpenAIProvider
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.loops.turn_fakes import RecordingCallbacks, make_loop, run_turn
from tests.providers import ollama_http
from tests.providers.facts_suite import make_provider
from tests.providers.llm_http_fakes import (
    OMLX_TOO_LARGE,
    RecordingSleep,
    Script,
    patch_openai,
    status,
    stream_ok,
)
from tests.providers.test_evren_limits import CAPTURED_429, EVREN

FIXED = {"initial_delay_seconds": 2, "max_delay_seconds": 2, "jitter": False}
TOO_LARGE = f"Error code: 507 - {OMLX_TOO_LARGE['error']['message']}"
# nginx's own page, seven lines.
NGINX_503 = (
    "<html>\r\n<head><title>503 Service Temporarily Unavailable</title></head>\r\n<body>\r\n"
    "<center><h1>503 Service Temporarily Unavailable</h1></center>\r\n<hr><center>nginx</center>"
    "\r\n</body>\r\n</html>\r\n"
)


def _loop(monkeypatch, script: Script, base_url: str = "https://llm.test/v1",
          callbacks: RecordingCallbacks | None = None, **retry):
    patch_openai(monkeypatch, script)
    inner = OpenAIProvider(Config(provider="p", driver="openai", base_url=base_url,
                                  api_key="k", model="m"))
    provider = RetryingProvider(
        inner, RetryConfig(**retry), sleep=RecordingSleep(),
        limit_from=functools.partial(concurrency_limit_from, base_url),
    )
    return make_loop(provider, model="m", callbacks=callbacks)


@pytest.mark.parametrize("refusal, notice", [
    pytest.param(
        lambda: status(507, OMLX_TOO_LARGE),
        f"InternalServerError: retrying in 2 s (attempt 2 of 6). {TOO_LARGE}", id="omlx-507"),
    pytest.param(
        lambda: httpx.Response(503, text=NGINX_503, headers={"content-type": "text/html"}),
        "InternalServerError: retrying in 2 s (attempt 2 of 6). Error code: 503 - <html> "
        "<head><title>503 Service Temporarily Unavailable</title></head> <body> "
        "<center><h1>503 Service Temporarily Unavailable</h1></center> <hr><center>nginx</center> "
        "</body> </html>", id="html-page"),
    pytest.param(
        lambda: status(429, headers={"Retry-After": "1"}),
        "RateLimitError: retrying in 1 s (attempt 2 of 6). Error code: 429 - status 429",
        id="retry-after"),
])
def test_a_retried_error_is_announced(monkeypatch, refusal, notice):
    """Baseline regression: the notice ends after the attempt, and the reason comes with the last
    one only."""
    loop = _loop(monkeypatch, Script([refusal(), stream_ok("openai")]), **FIXED)

    run_turn(loop)

    assert loop.cb.system == [notice]
    assert loop.outcome.status == "completed"


def test_every_notice_names_the_reason(monkeypatch):
    """Baseline regression: none of the five does."""
    loop = _loop(monkeypatch, Script([status(507, OMLX_TOO_LARGE)]), **FIXED)

    run_turn(loop)

    assert loop.cb.system[:-1] == [
        f"InternalServerError: retrying in 2 s (attempt {n} of 6). {TOO_LARGE}" for n in range(2, 7)
    ]


def test_a_model_that_does_not_fit_is_asked_for_six_times(monkeypatch):
    """Preservation: a 507 is retried, since the memory may be free a moment later, and the failed
    turn shows the server's text."""
    script = Script([status(507, OMLX_TOO_LARGE)])
    loop = _loop(monkeypatch, script, **FIXED)

    run_turn(loop)

    assert len(script.requests) == 6
    assert loop.llm._sleep.delays == [2.0] * 5
    assert len(loop.cb.system) == 6
    assert (loop.outcome.status, loop.outcome.stage) == ("failed", "llm")
    assert loop.outcome.message == loop.cb.system[-1] == f"Error: {TOO_LARGE}"


def test_an_error_without_a_text_is_announced_by_its_name(monkeypatch):
    """Preservation: nothing follows the attempt where the error has nothing to say."""
    ollama_http.OllamaServer(
        ollama_httpx.ReadTimeout(""), ollama_http.stream(ollama_http.event("ok", done=True))
    ).patch(monkeypatch)
    loop = make_loop(RetryingProvider(
        make_provider("ollama", chat_protocol="ollama"), RetryConfig(**FIXED), sleep=RecordingSleep()
    ))

    run_turn(loop)

    assert loop.cb.system == ["ReadTimeout: retrying in 2 s (attempt 2 of 6)."]
    assert loop.outcome.status == "completed"


def test_an_evren_refusal_names_its_code_and_limit(monkeypatch):
    refusal = status(429, body=CAPTURED_429, headers={"Retry-After": "15"})
    loop = _loop(monkeypatch, Script([refusal, stream_ok("openai")]), base_url=EVREN)

    run_turn(loop)

    assert ("Provider busy (429 concurrency_limit_exceeded, limit 8): "
            "retrying in 15 s (attempt 2 of 6).") in loop.cb.system


def test_an_empty_response_is_announced(monkeypatch):
    empty = httpx.Response(200, text="data: [DONE]\n\n", headers={"content-type": "text/event-stream"})
    loop = _loop(monkeypatch, Script([empty, stream_ok("openai")]),
                 initial_delay_seconds=2, max_delay_seconds=2, jitter=False)

    run_turn(loop)

    assert "Empty response: retrying in 2 s (attempt 2 of 6)." in loop.cb.system


def test_a_failing_notice_does_not_stop_the_retry(monkeypatch):
    """The notice is best effort: a chat that cannot show it still gets the reply
    (Fable review, finding 3)."""
    callbacks = RecordingCallbacks(raises={"on_system_message": RuntimeError("ui down")})
    loop = _loop(monkeypatch, Script([status(429, headers={"Retry-After": "1"}),
                                      stream_ok("openai")]), callbacks=callbacks)

    run_turn(loop)

    assert loop.outcome.status == "completed"
    assert [args for _, args in loop.cb.of("on_assistant_content")] == [("ok",)]

"""A provider retry shows a notice in the chat before its backoff sleep.

Before 2.5.9 retries were only logged, so a busy server left the chat silent
for minutes. The notice names the reason, the wait and the attempt coming up;
for an evren concurrency refusal it names the code and the reported limit.
"""

from __future__ import annotations

import functools

import httpx2 as httpx

from ayder_cli.core.config import Config
from ayder_cli.providers.evren import concurrency_limit_from
from ayder_cli.providers.impl.openai import OpenAIProvider
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.loops.turn_fakes import RecordingCallbacks, make_loop, run_turn
from tests.providers.llm_http_fakes import RecordingSleep, Script, patch_openai, status, stream_ok
from tests.providers.test_evren_limits import CAPTURED_429, EVREN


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


def test_a_retried_error_is_announced(monkeypatch):
    loop = _loop(monkeypatch, Script([status(429, headers={"Retry-After": "1"}),
                                      stream_ok("openai")]))

    run_turn(loop)

    assert "RateLimitError: retrying in 1 s (attempt 2 of 6)." in loop.cb.system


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

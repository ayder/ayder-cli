"""Evren's concurrency refusals: recognised by host and code, read for their limit.

``CAPTURED_429`` is a live answer from 2026-12-02 (plan step 4.1). The notice of
17 Nov 2026 names a second code, ``FAIR_SHARE_LIMIT_EXCEEDED``; no live sample
exists, so its test reuses the captured shape with that code.
"""

from __future__ import annotations

import copy

import openai
import pytest

from ayder_cli.providers.evren import concurrency_limit_from
from tests.providers.llm_http_fakes import Script, status

EVREN = "https://evren-llmapi.ssyz.org.tr/v1"
CAPTURED_429 = {"error": {
    "message": "Eşzamanlı istek sınırınız doldu, devam eden isteklerden biri tamamlanınca "
               "tekrar deneyin.",
    "type": "rate_limit_error", "param": None, "code": "concurrency_limit_exceeded",
    "evren": {"resets_at": "2026-12-02T00:09:01.006162Z", "limit_scope": "account",
              "concurrency_limit": 8},
    "request_id": "2b592798-9ecd-47a7-b7b6-2a7591c1d2c2",
}}


def evren_429(limit: int = 8, code: str = "concurrency_limit_exceeded") -> dict:
    body = copy.deepcopy(CAPTURED_429)
    body["error"]["code"] = code
    body["error"]["evren"]["concurrency_limit"] = limit
    return body


async def _error_from(base_url: str, body: dict) -> openai.APIStatusError:
    script = Script([status(429, body=body, headers={"Retry-After": "15"})])
    client = openai.AsyncOpenAI(base_url=base_url, api_key="k", max_retries=0,
                                http_client=script.http_client())
    with pytest.raises(openai.APIStatusError) as info:
        await client.chat.completions.create(model="m", messages=[], stream=True)
    return info.value


@pytest.mark.asyncio
async def test_the_captured_refusal_gives_its_limit():
    assert concurrency_limit_from(EVREN, await _error_from(EVREN, CAPTURED_429)) == 8


@pytest.mark.asyncio
async def test_the_fair_share_code_gives_its_limit():
    exc = await _error_from(EVREN, evren_429(3, "fair_share_limit_exceeded"))

    assert concurrency_limit_from(EVREN, exc) == 3


@pytest.mark.asyncio
async def test_another_host_gives_none():
    other = "https://llm.test/v1"

    assert concurrency_limit_from(other, await _error_from(other, CAPTURED_429)) is None


@pytest.mark.asyncio
async def test_another_429_code_gives_none():
    exc = await _error_from(EVREN, evren_429(8, "daily_token_limit_exceeded"))

    assert concurrency_limit_from(EVREN, exc) is None

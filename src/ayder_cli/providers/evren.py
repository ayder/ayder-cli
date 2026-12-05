"""evren LLM gateway: terms-of-use acceptance and concurrency refusals.

The gateway (https://evren-llmapi.ssyz.org.tr) is OpenAI-compatible but refuses every
call with HTTP 403 ``terms_not_accepted`` until the account accepts the current terms.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final
from urllib.parse import urlsplit

from openai import AsyncOpenAI, PermissionDeniedError, RateLimitError

from ayder_cli.core.config import Config

EVREN_HOST: Final[str] = "evren-llmapi.ssyz.org.tr"
# The 429 codes of the concurrency limits announced on 17 Nov 2026.
_CONCURRENCY_CODES: Final = frozenset({"concurrency_limit_exceeded", "fair_share_limit_exceeded"})


@dataclass(frozen=True)
class EvrenTerms:
    """One published version of the evren terms of use."""

    version: int
    content: str


def is_evren_terms_error(base_url: str | None, exc: BaseException) -> bool:
    """True when ``exc`` is evren refusing a call until its terms are accepted."""
    if not is_evren_url(base_url):
        return False
    return isinstance(exc, PermissionDeniedError) and exc.code == "terms_not_accepted"


def is_evren_url(base_url: str | None) -> bool:
    """True when ``base_url`` points at the evren gateway."""
    return bool(base_url) and urlsplit(base_url).hostname == EVREN_HOST


def concurrency_limit_from(base_url: str | None, exc: BaseException) -> int | None:
    """The limit an evren concurrency refusal reports; None for any other error.

    evren refuses a request over the account's concurrency limit, or over its
    share of a busy model, with 429 and ``error.code`` naming the limit; the
    limit is in ``error.evren.concurrency_limit`` (live answer, 2026-12-02).
    """
    if not is_evren_url(base_url) or not isinstance(exc, RateLimitError):
        return None
    if str(exc.code or "").lower() not in _CONCURRENCY_CODES or not isinstance(exc.body, dict):
        return None
    details = exc.body.get("evren")
    limit = details.get("concurrency_limit") if isinstance(details, dict) else None
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None


def make_client(config: Config) -> AsyncOpenAI:
    """Build a client for the provider's configured base URL and key."""
    return AsyncOpenAI(base_url=config.base_url, api_key=config.api_key)


async def fetch_terms(client: AsyncOpenAI) -> EvrenTerms:
    """Fetch the current terms text.

    Raises the SDK's ``APIError`` on a failed request and ``ValueError`` on a
    response without an integer ``version`` and a string ``content``.
    """
    data = await client.get("terms/text", cast_to=object)
    if not isinstance(data, dict):
        raise ValueError(f"unexpected evren terms response: {data!r}")
    version, content = data.get("version"), data.get("content")
    if not isinstance(version, int) or not isinstance(content, str):
        raise ValueError(f"unexpected evren terms response: {data!r}")
    return EvrenTerms(version, content)


async def accept_terms(client: AsyncOpenAI, version: int) -> int:
    """Accept terms ``version``; return the version the server recorded.

    Falls back to ``version`` when the response does not name one. Raises the
    SDK's ``APIError`` on a failed request.
    """
    data = await client.post("terms/accept", body={"version": version}, cast_to=object)
    accepted = data.get("accepted_version") if isinstance(data, dict) else None
    return accepted if isinstance(accepted, int) else version


async def fetch_quota(client: AsyncOpenAI) -> dict:
    """Read the account's quota and concurrency (``GET /v1/quota``).

    Raises the SDK's ``APIError`` on a failed request and ``ValueError`` on a
    response that is not a JSON object.
    """
    data = await client.get("quota", cast_to=object)
    if not isinstance(data, dict):
        raise ValueError(f"unexpected evren quota response: {data!r}")
    return data


def _count(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return f"{value:,}"


def _reset_time(value: object) -> str:
    """An ISO reset time as ``2026-12-01 23:51 UTC``; anything else as given."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return f"{moment:%Y-%m-%d %H:%M} UTC"


def format_quota(quota: dict) -> str:
    """The quota as Markdown; a line whose fields evren left out is skipped."""
    lines = ["**evren quota**", ""]
    now, limit = _count(quota.get("concurrent_requests")), _count(quota.get("concurrency_limit"))
    if now and limit:
        lines.append(f"- Concurrent requests: {now} of {limit}")
    model_now = _count(quota.get("model_concurrent_requests"))
    model_limit = _count(quota.get("model_concurrency_limit"))
    if model_now and model_limit:
        model = quota.get("model")
        name = f" ({model})" if isinstance(model, str) and model else ""
        share = ", fair share active" if quota.get("fair_share_active") is True else ""
        lines.append(f"- This model{name}: {model_now} of {model_limit}{share}")
    used, cap = _count(quota.get("used_tokens")), _count(quota.get("cap"))
    minutes = quota.get("window_minutes")
    if used and cap and isinstance(minutes, int):
        lines.append(f"- {minutes}-minute window: {used} of {cap} tokens"
                     f" (resets {_reset_time(quota.get('reset_at'))})")
    daily, daily_limit = _count(quota.get("daily_used_tokens")), _count(quota.get("daily_limit_tokens"))
    if daily and daily_limit:
        lines.append(f"- Daily tokens: {daily} of {daily_limit} (resets {_reset_time(quota.get('daily_reset_at'))})")
    return "\n".join(lines)

"""C2: Qwen provider must not block the event loop with the SDK's blocking calls and streams."""

import asyncio
import io
import json
import threading
import weakref
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
import requests


def _make_provider():
    from ayder_cli.providers.impl.qwen import QwenNativeProvider

    config = MagicMock()
    config.api_key = "test-key"
    p = QwenNativeProvider.__new__(QwenNativeProvider)
    p.config = config
    p.api_key = "test-key"
    return p


def test_qwen_chat_uses_asyncio_to_thread():
    """C2: chat() must wrap Generation.call in asyncio.to_thread, not call it directly."""
    provider = _make_provider()

    mock_response = MagicMock()
    mock_response.status_code = 200

    async def _run():
        with (
            patch(
                "ayder_cli.providers.impl.qwen.asyncio.to_thread",
                new=AsyncMock(return_value=mock_response),
            ) as mock_to_thread,
            patch(
                "ayder_cli.providers.impl.qwen.QwenNativeProvider._normalize_response",
                return_value=MagicMock(),
            ),
        ):
            await provider.chat(
                messages=[{"role": "user", "content": "hi"}],
                model="qwen-turbo",
            )
            return mock_to_thread.call_count

    call_count = asyncio.run(_run())
    assert call_count == 1, "asyncio.to_thread was not called — Generation.call blocks the event loop"


class _PausingBody(io.RawIOBase):
    """A streamed reply of two events. The server is silent before the second one, until
    ``go_on`` is set or a second has passed."""

    def __init__(self) -> None:
        self._loop, self._reads = asyncio.get_running_loop(), 0
        self.silent, self.go_on, self.left = asyncio.Event(), threading.Event(), threading.Event()
        self.told_to_go_on: bool | None = None

    def read(self, size: int = -1) -> bytes:
        self._reads += 1
        if self._reads == 1:
            return self._event("ta", "null")
        if self._reads > 2:
            return b""
        self._loop.call_soon_threadsafe(self.silent.set)
        self.told_to_go_on = self.go_on.wait(1)
        return self._event("mam", "stop")

    @staticmethod
    def _event(text: str, finish: str) -> bytes:
        choice = {"finish_reason": finish, "message": {"role": "assistant", "content": text}}
        return f"data:{json.dumps({'request_id': 'r', 'output': {'choices': [choice]}})}\n\n".encode()


@pytest_asyncio.fixture
async def body(monkeypatch) -> _PausingBody:
    """The reply to the next request of the real SDK; only the adapter of ``requests`` is faked."""
    pausing = _PausingBody()

    def send(self, request, **kwargs):
        answer = requests.Response()
        answer.status_code, answer.url, answer.request = 200, request.url, request
        answer.headers["Content-Type"] = "text/event-stream"
        answer.raw = pausing
        # The SDK closes no stream: the connection goes when the last user of the answer does.
        weakref.finalize(answer, pausing.left.set)
        return answer

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return pausing


async def _read_stream(heard: list[str]) -> None:
    messages = [{"role": "user", "content": "hi"}]
    async for chunk in _make_provider().stream_with_tools(messages=messages, model="qwen-turbo"):
        heard.append(chunk.content)


@pytest.mark.asyncio
async def test_the_loop_runs_while_the_server_is_silent(body):
    """Baseline regression: the event loop stands still until the next event is there."""

    async def app():
        await body.silent.wait()
        body.go_on.set()

    heard: list[str] = []
    await asyncio.gather(_read_stream(heard), app())

    assert "".join(heard) == "tamam"
    assert body.told_to_go_on is True


@pytest.mark.asyncio
async def test_a_stream_is_cancelled_while_the_server_is_silent(body):
    """Baseline regression: the cancellation is not heard before the reply has ended."""
    heard: list[str] = []
    turn = asyncio.create_task(_read_stream(heard))
    await body.silent.wait()
    turn.cancel()
    await asyncio.wait({turn})

    assert turn.cancelled()
    assert (heard, body.told_to_go_on) == (["ta"], None)
    # The worker leaves the connection as soon as its read returns.
    body.go_on.set()
    assert await asyncio.to_thread(body.left.wait, 2)


@pytest.mark.parametrize(
    "message,expected_chars",
    [
        pytest.param(
            "InvalidApiKey: sk-QWEN-CANARY-hunter2 is not authorized", 55,
            id="sentinel-text",
        ),
        pytest.param(None, 0, id="none-message"),
        pytest.param(0, 1, id="falsy-non-none-message"),
    ],
)
def test_non_200_response_logs_status_and_chars_only(
    loguru_caplog, message, expected_chars
):
    """A failed Qwen chunk logs its status and the message SIZE, never the text.

    `None` measures 0 (not "None"), and a falsy-but-present value such as `0`
    still measures its real length — an `if message:` guard would report 0 for
    both and silently lose the distinction.
    """
    provider = _make_provider()

    mock_chunk = MagicMock()
    mock_chunk.status_code = 401
    mock_chunk.message = message

    async def _run():
        with patch("dashscope.Generation.call", return_value=[mock_chunk]):
            return [
                c
                async for c in provider.stream_with_tools(
                    messages=[{"role": "user", "content": "hi"}],
                    model="qwen-turbo",
                )
            ]

    # R13: a non-200 status raises (it used to end the stream quietly), with the status and the
    # upstream text on the exception, and nothing but its size in the log.
    from ayder_cli.providers.impl.qwen import QwenStreamError

    with pytest.raises(QwenStreamError) as raised:
        asyncio.run(_run())
    assert raised.value.status_code == 401
    assert raised.value.body == ("" if message is None else str(message))
    assert str(raised.value) == "Error code: 401"

    hits = [r for r in loguru_caplog.records
            if r["message"].startswith("Qwen streaming error:")]
    assert hits, "Qwen error record never emitted"
    assert hits[0]["level"].name == "ERROR"
    assert hits[0]["message"] == (
        f"Qwen streaming error: status=401 message_chars={expected_chars}"
    )
    if isinstance(message, str):
        assert message not in loguru_caplog.text
        assert "hunter2" not in loguru_caplog.text
        assert len(message) == expected_chars

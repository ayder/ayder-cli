"""Tests for the native OllamaProvider built on ollama.AsyncClient."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from ollama._types import Message as OllamaMessage

from ayder_cli.providers.impl.ollama import OllamaProvider
from tests.providers.ollama_http import OllamaServer, call, event, stream


def make_config(**overrides):
    """Create a minimal config mock for OllamaProvider."""
    cfg = MagicMock()
    cfg.base_url = "http://localhost:11434"
    cfg.chat_protocol = "ollama"
    cfg.api_key = ""
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


async def _stream(monkeypatch, server, content, **kwargs):
    """Every chunk of one streamed request to ``server``."""
    server.patch(monkeypatch)
    provider = OllamaProvider(make_config())
    return [
        chunk
        async for chunk in provider.stream_with_tools(
            messages=[{"role": "user", "content": content}], model="test:latest", **kwargs
        )
    ]


@pytest.mark.asyncio
async def test_stream_yields_content_chunks(monkeypatch):
    """Native streaming should yield content from each ChatResponse."""
    server = OllamaServer(stream(
        event("Hello"),
        event(" world"),
        event("!", done=True, prompt_eval_count=10, prompt_eval_duration=5000, eval_count=3,
              eval_duration=1000, load_duration=0),
    ))

    results = await _stream(monkeypatch, server, "hi", tools=None, options={"num_ctx": 8192})

    assert len(results) == 3
    assert results[0].content == "Hello"
    assert results[1].content == " world"
    # Final chunk should have usage with timing data
    assert results[2].usage is not None
    assert results[2].usage["prompt_tokens"] == 10
    assert results[2].usage["prompt_eval_ns"] == 5000


@pytest.mark.asyncio
async def test_stream_extracts_thinking(monkeypatch):
    """Native thinking via message.thinking field should map to reasoning."""
    server = OllamaServer(stream(
        event(thinking="Let me think..."),
        event("The answer is 42", done=True, prompt_eval_count=5, eval_count=6,
              prompt_eval_duration=100, eval_duration=200, load_duration=0),
    ))

    results = await _stream(monkeypatch, server, "think")

    assert results[0].reasoning == "Let me think..."
    assert results[1].content == "The answer is 42"


@pytest.mark.asyncio
async def test_stream_extracts_native_tool_calls(monkeypatch):
    """Native tool calls from Message.tool_calls should map to ToolCallDef."""
    server = OllamaServer(stream(
        event(calls=[call("read_file", {"file_path": "/tmp/test.py"})], done=True,
              prompt_eval_count=20, eval_count=10, prompt_eval_duration=500, eval_duration=300,
              load_duration=0),
    ))

    results = await _stream(
        monkeypatch, server, "read",
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )

    final = results[-1]
    assert len(final.tool_calls) == 1
    assert final.tool_calls[0].name == "read_file"
    assert json.loads(final.tool_calls[0].arguments) == {"file_path": "/tmp/test.py"}


@pytest.mark.asyncio
async def test_list_models():
    """list_models should use native client.list()."""
    cfg = make_config()

    mock_model_1 = MagicMock()
    mock_model_1.model = "qwen3:latest"
    mock_model_2 = MagicMock()
    mock_model_2.model = "llama3:8b"

    mock_response = MagicMock()
    mock_response.models = [mock_model_1, mock_model_2]

    with patch("ayder_cli.providers.impl.ollama.AsyncClient") as MockClient:
        instance = AsyncMock()
        instance.list.return_value = mock_response
        MockClient.return_value = instance

        provider = OllamaProvider(cfg)
        models = await provider.list_models()

    assert models == ["qwen3:latest", "llama3:8b"]


@pytest.mark.asyncio
async def test_list_models_failure_returns_empty():
    """A failing Ollama listing still yields [] (only the OpenAI driver raises)."""
    cfg = make_config()

    with patch("ayder_cli.providers.impl.ollama.AsyncClient") as MockClient:
        instance = AsyncMock()
        instance.list.side_effect = ConnectionError("connection refused")
        MockClient.return_value = instance

        provider = OllamaProvider(cfg)
        models = await provider.list_models()

    assert models == []


@pytest.mark.asyncio
async def test_keep_alive_set_to_infinite(monkeypatch):
    """Every chat call should set keep_alive=-1."""
    server = OllamaServer(stream(event("ok", done=True)))

    await _stream(monkeypatch, server, "test", options={"num_ctx": 4096})

    assert [body["keep_alive"] for body in server.chats] == [-1]


@pytest.mark.asyncio
async def test_native_stream_does_not_force_num_ctx(monkeypatch):
    """Provider must let Ollama derive context from the model, not force num_ctx.

    Recent Ollama versions size the context window from the model itself, so the
    provider should not override it via options.
    """
    server = OllamaServer(stream(event("ok", done=True)))

    await _stream(monkeypatch, server, "test", tools=None, options={"num_ctx": 4096})

    [body] = server.chats
    assert "num_ctx" not in (body.get("options") or {})


# =============================================================================
# SDK Compliance Regression Tests
# =============================================================================
# These tests validate _convert_messages output against the REAL ollama SDK's
# Message.model_validate(). If the SDK ever changes validation rules, these
# tests break here — not in production.


class TestConvertMessagesSDKCompliance:
    """Validate _convert_messages against ollama SDK's Message.model_validate()."""

    def _provider(self):
        cfg = make_config()
        with patch("ayder_cli.providers.impl.ollama.AsyncClient"):
            return OllamaProvider(cfg)

    def _convert(self, messages):
        return self._provider()._convert_messages(messages)

    def _validate_through_sdk(self, messages):
        """Run messages through the same pipeline as ollama._client._copy_messages."""
        converted = self._convert(messages)
        validated = []
        for msg in converted:
            filtered = {k: v for k, v in msg.items() if v}
            validated.append(OllamaMessage.model_validate(filtered))
        return validated

    def test_system_message(self):
        result = self._validate_through_sdk([{"role": "system", "content": "You are helpful."}])
        assert result[0].role == "system"
        assert result[0].content == "You are helpful."

    def test_user_message(self):
        result = self._validate_through_sdk([{"role": "user", "content": "Hello"}])
        assert result[0].role == "user"
        assert result[0].content == "Hello"

    def test_assistant_text_only(self):
        result = self._validate_through_sdk([{"role": "assistant", "content": "Hi there!"}])
        assert result[0].role == "assistant"
        assert result[0].content == "Hi there!"

    def test_assistant_with_tool_calls_json_string_args(self):
        """Arguments stored as JSON string in history must be converted to dict."""
        msgs = [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_0",
                "type": "function",
                "function": {
                    "name": "read_file",
                    "arguments": '{"path": "/tmp/test.py"}',
                },
            }],
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].tool_calls is not None
        assert len(result[0].tool_calls) == 1
        assert result[0].tool_calls[0].function.name == "read_file"
        assert result[0].tool_calls[0].function.arguments == {"path": "/tmp/test.py"}

    def test_assistant_with_dict_arguments(self):
        """Arguments already as dict should pass through."""
        msgs = [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_0",
                "type": "function",
                "function": {"name": "run_command", "arguments": {"command": "ls"}},
            }],
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].tool_calls[0].function.arguments == {"command": "ls"}

    def test_tool_result_uses_tool_name(self):
        """Tool result must map 'name' → 'tool_name' for SDK compliance."""
        msgs = [{
            "role": "tool",
            "tool_call_id": "call_0",
            "name": "read_file",
            "content": "file contents here",
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].role == "tool"
        assert result[0].content == "file contents here"
        assert result[0].tool_name == "read_file"

    def test_tool_result_empty_content(self):
        """Tool result with empty content should validate (content becomes None)."""
        msgs = [{"role": "tool", "name": "run_command", "content": ""}]
        result = self._validate_through_sdk(msgs)
        assert result[0].role == "tool"
        assert result[0].tool_name == "run_command"

    def test_full_tool_call_cycle(self):
        """Complete cycle: system → user → assistant(tool_call) → tool → assistant."""
        msgs = [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "List files"},
            {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "call_0", "type": "function",
                    "function": {"name": "file_explorer", "arguments": '{"path": "."}'},
                }],
            },
            {
                "role": "tool", "tool_call_id": "call_0",
                "name": "file_explorer", "content": '["file1.py"]',
            },
            {"role": "assistant", "content": "I found 1 file."},
        ]
        result = self._validate_through_sdk(msgs)
        assert len(result) == 5

    def test_multiple_tool_calls(self):
        """Assistant with multiple parallel tool calls."""
        msgs = [{
            "role": "assistant", "content": "",
            "tool_calls": [
                {"id": "call_0", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}},
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "b.py"}'}},
            ],
        }]
        result = self._validate_through_sdk(msgs)
        assert len(result[0].tool_calls) == 2

    def test_malformed_json_arguments_uses_empty_dict(self):
        """Malformed JSON arguments should be replaced with empty dict (logged as warning)."""
        msgs = [{
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call_0", "type": "function",
                "function": {"name": "test_tool", "arguments": "not json {{{"},
            }],
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].tool_calls[0].function.arguments == {}

    def test_malformed_json_arguments_does_not_leak_raw_content(self, loguru_caplog):
        """The malformed-arguments warning must carry a length, not the raw
        string. Regression for the ollama.py:415 leak found in security
        review of commit 38676b2 (`{!r:.200}` truncates but still emits up
        to 200 raw characters -- truncation is not redaction)."""
        secret = "sk-proj-SENTINEL-DO-NOT-LOG-1234567890"
        malformed = '{"value": "' + secret + '"'  # unterminated -> invalid JSON
        msgs = [{
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call_0", "type": "function",
                "function": {"name": "manage_environment_vars", "arguments": malformed},
            }],
        }]
        result = self._convert(msgs)
        assert result[0]["tool_calls"][0]["function"]["arguments"] == {}

        warnings = loguru_caplog.only("WARNING")
        assert warnings, "expected the malformed-arguments warning to fire"
        assert secret not in loguru_caplog.text
        assert any(str(len(malformed)) in msg for msg in warnings.messages), (
            "expected the char count to be logged in place of the raw content"
        )

    def test_dummy_tool_calls_filtered(self):
        """Dummy tool calls with empty name (from streaming gaps) should be filtered."""
        msgs = [{
            "role": "assistant", "content": "",
            "tool_calls": [
                {"id": "dummy_0", "type": "function",
                 "function": {"name": "", "arguments": ""}},
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "x"}'}},
            ],
        }]
        result = self._validate_through_sdk(msgs)
        assert len(result[0].tool_calls) == 1
        assert result[0].tool_calls[0].function.name == "read_file"

    def test_reasoning_content_ignored_by_sdk(self):
        """reasoning_content from history should not cause SDK validation error."""
        msgs = [{
            "role": "assistant", "content": "Hello",
            "reasoning_content": "I thought about this...",
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].content == "Hello"

    def test_whitespace_only_tool_name_filtered(self):
        """Tool calls with whitespace-only name should be filtered."""
        msgs = [{
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call_0", "type": "function",
                "function": {"name": "   ", "arguments": '{"a": 1}'},
            }],
        }]
        result = self._validate_through_sdk(msgs)
        assert result[0].tool_calls is None  # All filtered → no tool_calls field

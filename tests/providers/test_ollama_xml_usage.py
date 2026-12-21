"""Regression: XML fallback streamer must preserve usage metadata on the
final done chunk even when content is empty.

Opus47 finding #5: usage was gated behind `if content_text or thinking_text`
so done=True chunks with no text dropped usage on the floor. This corrupted
OllamaContextManager state (stale _real_prompt_tokens → wrong compaction).
"""
import asyncio
from unittest.mock import MagicMock

from ayder_cli.providers.impl.ollama import OllamaProvider
from tests.providers.ollama_http import OllamaServer, event, stream


def _make_provider():
    cfg = MagicMock()
    cfg.chat_protocol = "xml"
    cfg.base_url = "http://localhost:11434"
    cfg.api_key = "test"
    return OllamaProvider(cfg)


def test_xml_fallback_emits_usage_on_empty_final_chunk(monkeypatch):
    """When the final done chunk has no text, usage must still be yielded."""
    OllamaServer(stream(
        # First chunk carries XML content, no done flag
        event("<tool_call><function=read_file><parameter=p>x</parameter></function></tool_call>"),
        # Second chunk is done but empty (the bug-triggering case)
        event("", done=True, prompt_eval_count=123, prompt_eval_duration=456_000, eval_count=10,
              eval_duration=200_000, load_duration=0),
    )).patch(monkeypatch)

    async def _run():
        provider = _make_provider()
        return [
            out.usage
            async for out in provider.stream_with_tools(
                messages=[{"role": "user", "content": "go"}],
                model="test-model",
                tools=[{"type": "function", "function": {"name": "read_file"}}],
            )
            if out.usage is not None
        ]

    usages = asyncio.run(_run())

    assert usages, "Expected at least one chunk carrying usage data"
    last = usages[-1]
    assert last["prompt_tokens"] == 123
    assert last["prompt_eval_ns"] == 456_000
    assert last["completion_tokens"] == 10
    assert last["eval_ns"] == 200_000

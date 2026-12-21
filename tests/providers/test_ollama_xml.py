"""C1: Ollama XML protocol path builds ToolCallDef from parser output format."""

import asyncio
import json
from unittest.mock import MagicMock

from ayder_cli.providers.impl.ollama import OllamaProvider
from tests.providers.ollama_http import OllamaServer, event, stream


def _chat(monkeypatch, xml_content, prompt, tools):
    """One ``chat()`` over the XML protocol whose whole reply is ``xml_content``."""
    OllamaServer(stream(event(
        xml_content, done=True, prompt_eval_count=5, prompt_eval_duration=100, eval_count=3,
        eval_duration=50, load_duration=0,
    ))).patch(monkeypatch)
    cfg = MagicMock()
    cfg.chat_protocol = "xml"
    cfg.base_url = "http://localhost:11434"
    cfg.api_key = "test"
    return asyncio.run(OllamaProvider(cfg).chat(
        messages=[{"role": "user", "content": prompt}], model="test-model", tools=tools,
    ))


def test_xml_protocol_correctly_maps_parser_output_to_tool_call_def(monkeypatch):
    """C1: parser returns {name, arguments} — code must NOT use tc['function']['name']."""
    xml_content = (
        "<tool_call><function=read_file>"
        "<parameter=file_path>foo.py</parameter>"
        "</function></tool_call>"
    )

    result = _chat(
        monkeypatch, xml_content, "read foo.py",
        [{"type": "function", "function": {"name": "read_file"}}],
    )

    assert len(result.tool_calls) == 1
    tc = result.tool_calls[0]
    assert tc.name == "read_file"
    assert json.loads(tc.arguments) == {"file_path": "foo.py"}


def test_xml_protocol_assigns_fallback_id_when_parser_omits_it(monkeypatch):
    """C1: parser never returns 'id', so a generated id must be used (not KeyError)."""
    xml_content = (
        "<tool_call><function=run_tool>"
        "<parameter=cmd>ls</parameter>"
        "</function></tool_call>"
    )

    result = _chat(monkeypatch, xml_content, "run ls", [])

    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id  # must not be empty / None

"""The size of a tool's result while the model's window is not known (see ``loops/chat_loop.py``)."""

from __future__ import annotations

import json
from typing import Any

# Generic hard cap for tool results that do not declare their own
# ``max_result_chars`` override. Sized to fit a full search/grep page or a
# moderate file dump without truncation while still bounding pathological output.
DEFAULT_TOOL_RESULT_MAX_CHARS = 65535


def truncate_tool_result(content: str, max_chars: int = DEFAULT_TOOL_RESULT_MAX_CHARS) -> str:
    """Truncate a tool result at insertion time.

    ``max_chars=0`` is the explicit "exempt" sentinel — used by tools whose
    output is already bounded by their own pagination (e.g. ``read_file``).
    Generic head+tail truncation would silently corrupt such payloads.
    """
    if max_chars == 0:
        return content
    if not content or len(content) <= max_chars:
        return content

    if content.strip().startswith(("{", "[")):
        try:
            data = json.loads(content)
            summary = _summarize_structure(data)
            return (
                f"[Tool result compressed - {len(content)} chars]\n"
                f"Summary: {summary}"
            )
        except json.JSONDecodeError:
            pass

    head_len = int(max_chars * 0.4)
    tail_len = int(max_chars * 0.1)
    head = content[:head_len]
    tail = content[-tail_len:] if tail_len > 0 else ""
    removed = len(content) - head_len - tail_len

    return (
        f"{head}\n\n"
        f"--- [TRUNCATED {removed} CHARS FOR CONTEXT EFFICIENCY] ---\n\n"
        f"{tail}"
    )


def _summarize_structure(data: Any, max_depth: int = 2) -> str:
    """Summarize JSON structure for compressed tool results."""
    if max_depth <= 0:
        return "..."
    if isinstance(data, dict):
        if not data:
            return "{}"
        items = []
        for k, v in list(data.items())[:5]:
            items.append(f"{k}: {_summarize_structure(v, max_depth - 1)}")
        if len(data) > 5:
            items.append(f"... ({len(data) - 5} more keys)")
        return "{" + ", ".join(items) + "}"
    if isinstance(data, list):
        if not data:
            return "[]"
        item_summary = _summarize_structure(data[0], max_depth - 1)
        return f"[{len(data)} items, e.g.: {item_summary}]"
    if isinstance(data, str):
        if len(data) > 50:
            return f'"{data[:50]}..."'
        return f'"{data}"'
    return str(data)

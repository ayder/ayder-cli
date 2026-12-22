"""What the tests of ``ayder_cli/context/`` share: messages, and access to a module by its name.

The commit before the one that adds a module has none to import. ``part`` states that as the
failed assertion, so the tests of every step are collected and fail there for their reason.
"""

from __future__ import annotations

import importlib
import importlib.util
from types import ModuleType
from typing import Any


def part(name: str) -> ModuleType:
    """``ayder_cli/context/<name>.py``."""
    path = f"ayder_cli.context.{name}"
    assert importlib.util.find_spec(path) is not None, f"the package has no {name}.py"
    return importlib.import_module(path)


def user(content: str) -> dict[str, Any]:
    return {"role": "user", "content": content}


def reply(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def calls(*names: str, content: str = "", prefix: str = "") -> dict[str, Any]:
    """An assistant message that calls each tool once. A call's id is ``prefix`` and the name."""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": prefix + name, "type": "function",
             "function": {"name": name, "arguments": "{}"}}
            for name in names
        ],
    }


def result(name: str, content: str, prefix: str = "") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": prefix + name, "name": name, "content": content}


def ask(conversation: Any, text: str) -> int:
    """Append a prompt the user typed."""
    return conversation.append(user(text), request=(0, len(text)))


def answered(conversation: Any, text: str) -> int:
    """The server answered with ``text``, and the turn is over."""
    conversation.accept_request()
    index = conversation.append(reply(text))
    conversation.close_request()
    return index

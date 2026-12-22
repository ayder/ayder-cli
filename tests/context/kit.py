"""What the tests of ``ayder_cli/context/`` share: a module by its name, messages, and sizes.

The commit before the one that adds a module has none to import. ``part`` states that as the
failed assertion, so the tests of every step are collected and fail there for their reason.

Sizes are those of a real request body, ``body_chars``, with its wrappers and the tools. At four
characters a token, which ``calibrate`` measures, ``filled(…, 400)`` adds exactly 100 tokens.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from collections.abc import Callable
from types import ModuleType
from typing import Any


TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]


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


def body_chars(view: list[dict[str, Any]]) -> int:
    """Characters of the request body that carries ``view`` and the tools."""
    body = {"messages": view, "tools": TOOLS}
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")))


def filled(message: dict[str, Any], chars: int) -> dict[str, Any]:
    """``message`` with its content padded until it takes ``chars`` of a request body."""
    missing = chars - (body_chars([message, message]) - body_chars([message]))
    assert missing >= 0, f"the message alone takes {chars - missing}"
    return {**message, "content": message["content"] + "x" * missing}


def system_of(chars: int) -> str:
    """A system prompt that makes a body with nothing else ``chars`` long."""
    return "s" * (chars - body_chars([{"role": "system", "content": ""}]))


def usage(prompt: int | None = None, completion: int | None = None, **more: Any) -> Any:
    from ayder_cli.context.facts import Usage

    return Usage(prompt, completion, None, None, more.pop("stop", None), **more)


def calibrate(conversation: Any, chars: int = 4000, tokens: int = 1000) -> None:
    """The model in use counted ``tokens`` for a request of ``chars`` characters."""
    assert conversation.measure(usage(tokens), chars, conversation.revision)


def window(tokens: int | None, max_input: int | None = None) -> Any:
    from ayder_cli.context.facts import Limits

    return Limits(tokens, max_input, None, {"window": "model list"})


class Model:
    """Answers each summary request with the next item of its script, and keeps the requests.

    An item is the summary's text, a ``Summary``, an exception to raise, or a function of the
    request that returns one of these, or a coroutine with it.
    """

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.requests: list[list[dict[str, Any]]] = []

    async def __call__(self, view: list[dict[str, Any]]) -> Any:
        self.requests.append(view)
        assert self.script, "a summary request nobody expected"
        item = self.script.pop(0)
        if callable(item):
            item = item(view)
        if hasattr(item, "__await__"):
            item = await item
        if isinstance(item, BaseException):
            raise item
        return part("compaction").Summary(item) if isinstance(item, str) else item


def compactor(conversation: Any, model: Model, **more: Any) -> Any:
    """A compactor over ``conversation``; its outcomes are kept in ``.seen``."""
    module = part("compaction")
    budget = more.pop("budget", None) or part("budget").Budget(conversation, body_chars)
    seen: list[Any] = []
    made = module.Compactor(budget, model, emit=seen.append, **more)
    made.seen = seen
    return made


def summary_that(conversation: Any, covered: int, fits: Callable[[Any], bool]) -> str:
    """The longest run of one letter for which the conversation, folded with it, ``fits``."""
    low, high = 0, 1_000_000
    while high - low > 1:
        middle = (low + high) // 2
        inside = fits(conversation.snapshot.folded(covered, "s" * middle))
        low, high = (middle, high) if inside else (low, middle)
    return "s" * low


def ask(conversation: Any, text: str) -> int:
    """Append a prompt the user typed."""
    return conversation.append(user(text), request=(0, len(text)))


def answered(conversation: Any, text: str) -> int:
    """The server answered with ``text``, and the turn is over."""
    conversation.accept_request()
    index = conversation.append(reply(text))
    conversation.close_request()
    return index

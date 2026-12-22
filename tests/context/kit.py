"""What the tests of ``ayder_cli/context/`` share: a module by its name, messages, and sizes.

The commit before the one that adds a module has none to import. ``part`` states that as the
failed assertion, so the tests of every step are collected and fail there for their reason.

Sizes are those of a real request body, ``body_chars``, with its wrappers and the tools. At four
characters a token, which ``calibrate`` measures, ``filled(…, 400)`` adds exactly 100 tokens.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
from collections.abc import Callable
from dataclasses import replace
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


class Talk:
    """A conversation built from sizes, with a model that follows a script."""

    def __init__(
        self, system: int, limit: int | None = None, *, cap: int | None = None,
        counted: bool = True, conversation: Any = None,
    ) -> None:
        self.conversation = conversation or part("conversation").Conversation(
            system_of(4 * system), ("p", "m")
        )
        budget = part("budget")
        self.budget = budget.Budget(self.conversation, body_chars, budget.Caps(output=cap))
        self.model = Model()
        self.folding = compactor(self.conversation, self.model, budget=self.budget)
        if counted:
            calibrate(self.conversation)
        if limit:
            self.conversation.learn(window(limit))

    @property
    def now(self) -> Any:
        return self.conversation.snapshot

    @property
    def size(self) -> float:
        return body_chars(self.now.view()) / 4

    def asks(self, tokens: int, *, accepted: bool = False) -> int:
        index = ask(self.conversation, filled(user(""), 4 * tokens)["content"])
        if accepted:
            self.conversation.accept_request()
        return index

    def says(self, tokens: int) -> int:
        """A reply that ends its turn."""
        self.conversation.close_request()
        return self.conversation.append(filled(reply(""), 4 * tokens))

    def batch(self, tokens: int, *names: str) -> int:
        """Calls with their results, the last of which holds what is left of ``tokens``."""
        names = names or ("read_file",)
        messages = [calls(*names), *(result(name, "") for name in names)]
        used = sum(body_chars([m, m]) - body_chars([m]) for m in messages[:-1])
        for message in [*messages[:-1], filled(messages[-1], 4 * tokens - used)]:
            index = self.conversation.append(message)
        return index

    def folds(self, tokens: int) -> None:
        """Everything so far is behind a checkpoint of this size."""
        end = len(self.now)
        self.conversation.install(self.now.folded(end, self._text(end, tokens)).checkpoint)

    def switches(self, limit: int) -> None:
        self.conversation.retarget(("p", "smaller"))
        self.conversation.learn(window(limit))

    def ends(self) -> list[int]:
        """Up to which message each summary request went."""
        return [end for end, _ in self._asked]

    def answers(self, *items: Any) -> None:
        """What the model says to each summary request: a checkpoint of so many tokens, or an
        exception, or a function of the size of the request that returns a ``Summary``."""
        self._asked: list[tuple[int, int]] = []

        def item(answer: Any) -> Any:
            def given(view: Any) -> Any:
                now, size = self.now, body_chars(view)
                end = next(
                    e for e in range(now.covered + 1, len(now) + 1) if now.view(e) == view[:-1]
                )
                self._asked.append((end, -(-size // 4)))
                if isinstance(answer, int):
                    counted = usage(size, 4, request_chars=4 * size)  # four characters each
                    return part("compaction").Summary(self._text(end, answer), counted)
                return answer(size) if callable(answer) else answer
            return given

        self.model.script = [item(answer) for answer in items]

    def _text(self, end: int, tokens: int) -> str:
        empty = self.now.folded(end, "").view(end)
        return "s" * (4 * tokens - body_chars(empty) + body_chars(self.now.view()[:1]))

    def automatic(self) -> Any:
        return asyncio.run(self.folding.automatic())

    def manual(self) -> Any:
        return asyncio.run(self.folding.manual())


class Ends:
    """The turn ends while the application measures something for the ``nth`` time: the user
    cancels it, ``/clear`` is accepted and about to run, or it has run."""

    HOW = ("cancelled", "about to be cleared", "cleared")

    def __init__(self, talk: Talk, how: str, nth: int, watched: Callable[[], Any]) -> None:
        self.talk, self.how, self.nth, self.watched = talk, how, nth, watched
        self.count, self.over, self.then = 0, False, None
        talk.folding.stopped = lambda: self.over and how == "cancelled"
        talk.budget.render = self

    def __call__(self, view: Any) -> int:
        self.count += 1
        if self.count == self.nth:
            self.over = True
            if self.how == "about to be cleared":
                self.talk.conversation.invalidate()
            elif self.how == "cleared":
                self.talk.conversation.clear("cleared")
            self.then = self._state()
        return body_chars(view)

    def _state(self) -> Any:
        # ``Budget.trigger`` notes the limits it went by, and lets the folds start again when
        # one is higher than the last it saw. Both are true whatever becomes of the turn. The
        # notes are left out here, and no conversation built for this learns of a higher limit.
        return replace(self.talk.now, limits_seen=(None, None)), self.watched()

    @property
    def quiet(self) -> bool:
        """Whether nothing has happened since."""
        return self.over and self._state() == self.then

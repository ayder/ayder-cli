"""How long the next request is, and whether it is over the line.

Every figure is one the server reported, one it counted in this conversation, or one the user
set. Where a figure is missing, whatever needs it does not apply, and the server decides.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction

from .conversation import LOADED, Conversation, Message

# Characters of the request the driver would send for these messages, with the model, tools and
# options in use when it is called.
Render = Callable[[list[Message]], int]

_SHORTEST_PROMPT: Message = {"role": "user", "content": "x"}


class Trigger(Enum):
    """Why a request is over the line."""

    HARD = "hard"  # it is longer than the model takes
    ROOM = "room"  # it fits, and a reply beside it may not


@dataclass(frozen=True)
class Caps:
    """The user's own bounds, in tokens. None: not set."""

    context: int | None = None
    output: int | None = None


class Budget:
    """The figures of one conversation. ``render`` and ``caps`` follow the profile in use."""

    def __init__(self, conversation: Conversation, render: Render, caps: Caps = Caps()) -> None:
        self.conversation = conversation
        self.render = render
        self.caps = caps
        self._warned: set[str | None] = set()  # the profiles whose user knows the cap is too large

    @property
    def window(self) -> int | None:
        """What prompt and reply share."""
        return _least(self._served()[0], self.caps.context)

    @property
    def window_source(self) -> str | None:
        """Who says so."""
        served, source = self._served()
        return source if self.window == served else "max_context_tokens"

    @property
    def ceiling(self) -> int | None:
        """The longest prompt."""
        return _least(self.window, self.conversation.snapshot.served.max_input)

    @property
    def room(self) -> int:
        """What the next reply may take: the user's cap, or the longest reply since the last
        fold."""
        if self.caps.output is not None:
            return self.caps.output
        return self.conversation.snapshot.progress.largest_reply

    @property
    def estimated(self) -> bool:
        """Whether sizes go by a count of another model, or of an earlier session."""
        measured = self.conversation.snapshot.measured
        return measured is not None and measured.estimated

    def tokens(self, chars: int) -> Fraction | None:
        """``chars`` rendered characters in tokens. None before the first count."""
        measured = self.conversation.snapshot.measured
        if measured is None:
            return None
        return Fraction(chars * measured.prompt_tokens, measured.request_chars)

    def size(self, view: list[Message]) -> Fraction | None:
        return self.tokens(self.render(view))

    def left(self, view: list[Message]) -> Fraction | None:
        """The tokens below the ceiling that ``view`` leaves. None where a figure is missing."""
        size, ceiling = self.size(view), self.ceiling
        return None if size is None or ceiling is None else ceiling - size

    def admits_prompt(self, view: list[Message]) -> bool | None:
        """Whether a request can start with ``view``: the shortest prompt after it stays below
        the ceiling. None where a figure is missing."""
        left = self.left([*view, _SHORTEST_PROMPT])
        return None if left is None else left > 0

    def trigger(self) -> Trigger | None:
        """Why the next request calls for a fold, or None: also where a fold cannot help."""
        snapshot = self.conversation.snapshot
        size, fixed = self.size(snapshot.view()), self.size(snapshot.fixed())
        if size is None or fixed is None or not self.foldable(fixed):
            return None
        window = self.window
        if _over(size, snapshot.served.max_input) or _over(size, window):
            return Trigger.HARD
        if _over(size + self.room, window) and not self._cap_never_fits(fixed):
            return Trigger.ROOM
        return None

    def foldable(self, fixed: Fraction) -> bool:
        """Whether a fold can bring a request with this fixed part under the limits."""
        window = self.window
        return not _over(fixed, self.conversation.snapshot.served.max_input) and (
            window is None or fixed < window
        )

    def cap_warning(self) -> str | None:
        """That the user's reply cap leaves no room for a prompt, once for each profile."""
        cap, window, target = self.caps.output, self.window, self.conversation.snapshot.target
        profile = target and target[0]
        fixed = self.size(self.conversation.snapshot.fixed()) or Fraction(0)
        if cap is None or window is None or profile in self._warned:
            return None
        if cap < window and not self._cap_never_fits(fixed):
            return None
        self._warned.add(profile)
        return (
            f"max_output_tokens ({cap:,}) leaves too little of the {window:,}-token context "
            "for a prompt, so the conversation is not compacted to make room for a reply."
        )

    def _cap_never_fits(self, fixed: Fraction) -> bool:
        return self.caps.output is not None and _over(fixed + self.caps.output, self.window)

    def _served(self) -> tuple[int | None, str | None]:
        """The server's window: a refusal knows better than the model loaded now, and that
        better than any other report."""
        served = self.conversation.snapshot.served
        if served.refusal is not None:
            return served.refusal, "named by the server in a refusal"
        if served.loaded is not None:
            return served.loaded, LOADED
        return served.reported, served.reported_by


def _least(first: int | None, second: int | None) -> int | None:
    return min((n for n in (first, second) if n is not None), default=None)


def _over(size: Fraction, limit: int | None) -> bool:
    return limit is not None and size > limit

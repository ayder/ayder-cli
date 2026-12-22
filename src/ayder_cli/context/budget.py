"""How long the next request is, and whether it is over the line.

Every figure is one the server reported, one it counted in this conversation, or one the user
set. Where a figure is missing, whatever needs it does not apply, and the server decides.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction

from .conversation import LOADED, Conversation, Message, Progress
from .facts import UNKNOWN_LIMITS, Limits, Usage

# Characters of the request the driver would send for these messages, with the model, tools and
# options in use when it is called.
Render = Callable[[list[Message]], int]

_SHORTEST_PROMPT: Message = {"role": "user", "content": "x"}


class Trigger(Enum):
    """Why a request is over the line."""

    HARD = "hard"  # it is longer than the model takes
    ROOM = "room"  # it fits, and a reply beside it may not
    REFUSED = "refused"  # the server says so


@dataclass(frozen=True)
class Caps:
    """The user's own bounds, in tokens. None: not set."""

    context: int | None = None
    output: int | None = None


@dataclass(frozen=True)
class Reading:
    """What a session shows of its context, all of one moment."""

    messages: int = 0
    reply: Usage | None = None  # the last one
    limits: Limits = UNKNOWN_LIMITS  # the window is the one in effect
    room: int | None = None  # for the next reply
    room_source: str | None = None
    compactions: int = 0
    summary: Usage | None = None  # of the last one's summary request, if a model wrote it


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
    def room_source(self) -> str | None:
        if self.caps.output is not None:
            return "max_output_tokens"
        return "longest reply since the last compaction" if self.room else None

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

    def used(self) -> tuple[int | None, bool]:
        """The tokens of the conversation, and whether that is an estimate. It is the prompt of
        the last reply until a compaction, another model or a resume changes what is sent."""
        now = self.conversation.snapshot
        if now.counted is not None:
            return now.counted, False
        size = self.size(now.view())
        return (None if size is None else round(size)), True

    def reading(self, reply: Usage | None, served: Limits) -> Reading:
        """The figures now. ``reply`` is the last one, ``served`` the newest lookup's answer."""
        now, source = self.conversation.snapshot, dict(served.source)
        if self.window_source:
            source["window"] = self.window_source
        return Reading(
            len(now), reply, replace(served, window=self.window, source=source),
            self.room or None, self.room_source,
            now.compactions, now.checkpoint.summary_usage if now.checkpoint else None,
        )

    def left(self, view: list[Message]) -> Fraction | None:
        """The tokens below the ceiling that ``view`` leaves. None where a figure is missing."""
        size, ceiling = self.size(view), self.ceiling
        return None if size is None or ceiling is None else ceiling - size

    def admits_prompt(self, view: list[Message]) -> bool | None:
        """Whether a request can start with ``view``: the shortest prompt after it stays below
        the ceiling. None where a figure is missing."""
        left = self.left([*view, _SHORTEST_PROMPT])
        return None if left is None else left > 0

    def over_input(self, size: Fraction) -> bool:
        """Whether a prompt of this size is longer than the model takes."""
        return _over(size, self.ceiling)

    def trigger(self) -> Trigger | None:
        """Why the next request calls for a fold, or None: also where a fold cannot help, or
        brought nothing the last time and nothing has changed since."""
        snapshot = self.conversation.snapshot
        fixed_chars = self.render(snapshot.fixed())
        progress = self._rearmed(fixed_chars)
        size, fixed = self.size(snapshot.view()), self.tokens(fixed_chars)
        if size is None or fixed is None or not self.foldable(fixed):
            return None
        if self.over_input(size):
            return None if progress.hard_failed_key else Trigger.HARD
        if progress.room_suppressed or self._cap_never_fits(fixed):
            return None
        return Trigger.ROOM if _over(size + self.room, self.window) else None

    def failed(self, trigger: Trigger, covered: int) -> Progress:
        """What the folds go by after an automatic one that did not get to its end. ``covered``
        messages were behind the checkpoint when it began: if there are more now it did help,
        and the window can start another."""
        snapshot = self.conversation.snapshot
        fixed = self.render(snapshot.fixed())
        progress = _suppressed(snapshot.progress, fixed)
        if trigger is Trigger.HARD and snapshot.covered == covered:
            progress = replace(progress, hard_failed_key=(covered, fixed))
        return progress

    def completed(self, trigger: Trigger | None, room: int) -> Progress:
        """What the folds go by after one that folded everything. ``trigger`` is None where
        somebody asked for it, and ``room`` is the one it started with."""
        snapshot = self.conversation.snapshot
        progress, fixed = snapshot.progress, self.render(snapshot.fixed())
        size, last = self.size(snapshot.view()), progress.last_compacted_size
        if size is not None and last is not None and size < last:
            progress = replace(progress, room_suppressed=False, room_suppressed_fixed_chars=None)
        if trigger and size is not None:
            still_over = self.over_input(size) or _over(size + room, self.window)
            if still_over or (trigger is Trigger.ROOM and _in_circles(progress, size, fixed)):
                progress = _suppressed(progress, fixed)
        return replace(
            progress,
            requests_since_compaction=0,
            last_compacted_size=size,
            last_compacted_fixed_chars=fixed,
        )

    def _rearmed(self, fixed_chars: int) -> Progress:
        """What the folds go by, after whatever changed since they brought nothing."""
        snapshot, limits = self.conversation.snapshot, (self.window, self.ceiling)
        progress, pairs = snapshot.progress, list(zip(limits, snapshot.limits_seen))
        higher = any(new and old and new > old for new, old in pairs)
        stopped_at, key = progress.room_suppressed_fixed_chars, progress.hard_failed_key
        if higher or (stopped_at is not None and fixed_chars < stopped_at):
            progress = replace(progress, room_suppressed=False, room_suppressed_fixed_chars=None)
        if key and (higher or key[0] != snapshot.covered or fixed_chars < key[1]):
            progress = replace(progress, hard_failed_key=None)
        # A limit that is not known right now is not a lower one.
        window, ceiling = (old if new is None else new for new, old in pairs)
        self.conversation.decided(progress, (window, ceiling))
        return progress

    def foldable(self, fixed: Fraction) -> bool:
        """Whether a fold can bring a request with this fixed part under the limits."""
        window = self.window
        return not self.over_input(fixed) and (window is None or fixed < window)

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


def _suppressed(progress: Progress, fixed_chars: int) -> Progress:
    return replace(progress, room_suppressed=True, room_suppressed_fixed_chars=fixed_chars)


def _in_circles(progress: Progress, size: Fraction, fixed_chars: int) -> bool:
    """Whether a fold for the room of a reply left as much as the one right before it."""
    last_size, last_fixed = progress.last_compacted_size, progress.last_compacted_fixed_chars
    return (
        progress.requests_since_compaction <= 1
        and last_size is not None and size >= last_size
        and last_fixed is not None and fixed_chars >= last_fixed
    )


def _over(size: Fraction, limit: int | None) -> bool:
    return limit is not None and size > limit

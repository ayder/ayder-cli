"""One ordinary request, from the check before it to the last word on a refusal.

Whoever sends the requests asks here first, and comes back when the server refuses one for its
length. A refused request is sent once more at most, after a fold that made it shorter. When that
does not help either, the prompt that was not accepted leaves the view, so that the next one finds
the conversation as it was.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from .compaction import Compaction, Compactor, Status
from .facts import ContextOverflow
from .settlement import drop_unfitting


class Next(Enum):
    SEND = "send"  # the conversation's view, now
    STOP = "stop"  # the turn ends here, and has failed
    CANCELLED = "cancelled"  # the turn ends here: taken back, or the conversation was cleared


@dataclass(frozen=True)
class Verdict:
    """What to do with a request. ``reason`` is the line for the user where the turn stops."""

    next: Next
    reason: str = ""


class Requests:
    """The ordinary requests of one conversation. ``tell`` gets a line for the user about what
    changed on the way."""

    def __init__(self, compactor: Compactor, tell: Callable[[str], None] = lambda line: None):
        self.compactor = compactor
        self.tell = tell
        self._fold: Compaction | None = None  # the one made for the request
        self._replayed = False

    async def prepare(self) -> Verdict:
        """Before each request, and once the limits are known if they are being looked up."""
        self._fold, self._replayed = None, False
        budget = self.compactor.budget
        if warning := budget.cap_warning():
            self.tell(warning)
        if stop := self._stored_or_asked_too_much():
            return stop
        self._fold = fold = await self.compactor.automatic()
        if fold and fold.status is Status.INTERRUPTED:
            return Verdict(Next.CANCELLED)
        if fold and fold.status in (Status.STOPPED, Status.FULL):
            return self._stop(fold.reason)
        return self._send()

    async def refused(self, refusal: ContextOverflow, revision: int) -> Verdict:
        """After the server refused the request that was sent at ``revision``."""
        compactor, budget = self.compactor, self.compactor.budget
        conversation = budget.conversation
        window, sent = budget.window, budget.render(conversation.snapshot.view())
        if not conversation.refused(refusal, revision):
            return Verdict(Next.CANCELLED)
        # The prompt was not accepted, so a fold that holds it does not count.
        conversation.unstage()
        if stop := self._stored_or_asked_too_much():
            return stop
        said = f"the server refused the request for its length ({refusal})"
        if not self._replayed and self._may_fold(refusal, window):
            fold = await compactor.recover(refusal)
            if fold and fold.status is Status.INTERRUPTED:
                return Verdict(Next.CANCELLED)
            if fold and fold.status is Status.FULL:
                return self._stop(fold.reason)
            if fold and fold.status is Status.STOPPED:
                # With a note in place of what was too long, the prompt is not to blame.
                return self._stop(fold.reason, exclude=not self._shorter_than(sent))
        if not self._replayed and self._shorter_than(sent):
            self._replayed = True
            return self._send()
        return self._stop(said, exclude=True)

    async def compact(self) -> Compaction:
        """Fold between two turns, because somebody asked for it."""
        self._make_room()
        return await self.compactor.manual()

    def _stored_or_asked_too_much(self) -> Verdict | None:
        """Stop where no fold can help: what every request carries leaves no room for a prompt,
        or it leaves too little for this one, which then goes out of the view."""
        self._make_room()
        if reason := self.compactor.no_room():
            return self._stop(reason)
        budget = self.compactor.budget
        now = budget.conversation.snapshot
        if now.pending is None:
            return None
        carried = now.prefix(request=False)
        asked = now.alone(now.pending, now.pending + 1)[-1]
        left = budget.left([*carried, asked])
        if left is None or left > 0:
            return None
        load = now.loads.get(now.pending)
        what = f"the prompt with the skill '{load.name}'" if load else "the prompt"
        tokens = (budget.size([*carried, asked]) or 0) - (budget.size(carried) or 0)
        return self._stop(
            f"{what}, ~{round(tokens):,} tokens, does not fit in the {budget.ceiling:,}-token "
            f"context beside ~{round(budget.size(carried) or 0):,} that every request carries",
            exclude=True,
        )

    def _make_room(self) -> None:
        """Let go of what no longer has to be carried, if a prompt would not fit otherwise."""
        budget = self.compactor.budget
        if self.compactor.no_room():
            budget.conversation.refresh()
        for skill in drop_unfitting(budget):
            self.tell(
                f"Skill '{skill.name}' is not active any more: its text does not fit in the "
                f"{budget.ceiling:,}-token context."
            )

    def _may_fold(self, refusal: ContextOverflow, window: int | None) -> bool:
        """One fold for a request. One that brought nothing does not count when the refusal
        names no window, or a smaller one than was known."""
        if self._fold is None:
            return True
        known = self.compactor.budget.window
        news = refusal.window is None or window is None or (known is not None and known < window)
        return not self._fold.folded and news

    def _shorter_than(self, chars: int) -> bool:
        """Whether the view is shorter than ``chars`` and not known to be too long."""
        view = self.compactor.budget.conversation.snapshot.view()
        return self.compactor.budget.render(view) < chars and not self.compactor.beyond(view)

    def _send(self) -> Verdict:
        self.compactor.budget.conversation.sent()
        return Verdict(Next.SEND)

    def _stop(self, reason: str, *, exclude: bool = False) -> Verdict:
        conversation = self.compactor.budget.conversation
        if exclude:
            conversation.exclude_request()
        conversation.close_request()
        return Verdict(Next.STOP, reason)

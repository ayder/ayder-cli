"""One ordinary request, from the check before it to the last word on a refusal.

Whoever sends the requests asks here first, and comes back when the server refuses one for its
length. A refused request is sent once more at most, after a fold, or without a skill or a closed
request that made way. When that does not help either, the prompt that was not accepted leaves the
view, so that the next one finds the conversation as it was.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum

from .compaction import Compaction, Compactor, Status
from .conversation import Message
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


async def _nothing_to_wait_for() -> None:
    pass


class Requests:
    """The ordinary requests of one conversation. ``tell`` gets a line for the user about what
    changed on the way. ``known`` waits until the limits are known, if they are being looked up.
    ``charge`` is called for each request that is to be sent, and raises where no more may be."""

    def __init__(
        self,
        compactor: Compactor,
        tell: Callable[[str], None] = lambda line: None,
        known: Callable[[], Awaitable[None]] = _nothing_to_wait_for,
        charge: Callable[[], None] = lambda: None,
    ) -> None:
        self.compactor = compactor
        self.tell = tell
        self.known = known
        self.charge = charge
        self._revision = compactor.budget.conversation.revision  # when the request was asked for
        self._sent: list[Message] = []
        self._window: int | None = None  # as it was known then
        self._fold: Compaction | None = None  # the one made for the request
        self._replayed = False

    async def prepare(self) -> Verdict:
        """Before each request."""
        await self.known()
        self._fold = None
        compactor = self.compactor
        self._revision = compactor.budget.conversation.revision
        if compactor.stopped():
            return Verdict(Next.CANCELLED)
        if warning := compactor.budget.cap_warning():
            self.tell(warning)
        if stop := self._too_much():
            return stop
        if self._too_late():
            return Verdict(Next.CANCELLED)
        self._fold = fold = await compactor.automatic()
        if fold:
            if fold.status is Status.INTERRUPTED:
                return Verdict(Next.CANCELLED)
            if fold.status in (Status.STOPPED, Status.FULL):
                return self._stop(fold.reason)
            # The system prompt or the count may have changed while the summary was written.
            if stop := self._too_much():
                return stop
        return self._send()

    async def refused(self, refusal: ContextOverflow, revision: int) -> Verdict:
        """After the server refused the request that was sent at ``revision``."""
        compactor, conversation = self.compactor, self.compactor.budget.conversation
        window, sent, self._revision = self._window, self._sent, revision
        if compactor.stopped() or not conversation.refused(refusal, revision):
            return Verdict(Next.CANCELLED)
        # The prompt was not accepted, so a fold that holds it does not count.
        conversation.unstage()
        conversation.refresh()
        stop = self._too_much()
        if not stop and not self._replayed:
            await self.known()
            stop = self._too_much()
        if stop:
            return stop
        said = refusal.line
        if self._replayed:
            return self._stop(said, exclude=True)
        # Without a closed request or a skill that made way, it may fit as it is.
        shorter = self._shorter_than(sent)
        if not (shorter and self._fits()) and self._may_fold(refusal, window):
            if self._too_late():
                return Verdict(Next.CANCELLED)
            # A refusal says nothing about messages that are not the ones that were refused.
            same = conversation.snapshot.view() == sent
            fold = await compactor.recover(refusal if same else None)
            if fold:
                if fold.status is Status.INTERRUPTED:
                    return Verdict(Next.CANCELLED)
                if fold.status is Status.FULL:
                    return self._stop(fold.reason)
                shorter = self._shorter_than(sent)
                if fold.status is Status.STOPPED:
                    # With a note in place of what was too long, the prompt is not to blame.
                    return self._stop(fold.reason, exclude=not shorter)
                # After a whole fold only the server can say whether the request fits now.
                shorter = shorter or fold.status is Status.DONE
        if shorter:
            return self._stored_too_much() or self._send(again=True)
        return self._stop(said, exclude=True)

    async def compact(self) -> Compaction:
        """Fold between two turns, because somebody asked for it."""
        await self.known()
        self._revision = self.compactor.budget.conversation.revision
        if not self.compactor.stopped():
            self.compactor.budget.conversation.refresh()
            self._make_room()
        return await self.compactor.manual(self._revision)

    def _too_late(self) -> bool:
        """Whether the turn is over: cancelled, or its conversation cleared or given another
        model. Asked last before anything is sent or changed, since what measures a request
        belongs to the application."""
        conversation = self.compactor.budget.conversation
        return self.compactor.stopped() or conversation.revision != self._revision

    def _too_much(self) -> Verdict | None:
        return self._stored_too_much() or self._asked_too_much()

    def _stored_too_much(self) -> Verdict | None:
        """Stop where what every request carries leaves no room for a prompt. The one that was
        asked is not to blame, and stays."""
        self._make_room()
        reason = self.compactor.no_room()
        return self._stop(reason) if reason else None

    def _asked_too_much(self) -> Verdict | None:
        """Stop where it leaves too little for this prompt, which then goes out of the view. One
        that a fold holds already was found to fit."""
        budget = self.compactor.budget
        now = budget.conversation.snapshot
        if now.pending is None or now.pending < now.covered:
            return None
        carried = now.prefix(request=False)
        asked = now.alone(now.pending, now.pending + 1)[-1]
        left = budget.left([*carried, asked])
        if left is None or left > 0:
            return None
        ceiling = budget.ceiling  # a refusal's is gone once the conversation is cleared
        load = now.loads.get(now.pending)
        what = f"the prompt with the skill '{load.name}'" if load else "the prompt"
        tokens = (budget.size([*carried, asked]) or 0) - (budget.size(carried) or 0)
        return self._stop(
            f"{what}, ~{round(tokens):,} tokens, does not fit in the {ceiling:,}-token "
            f"context beside ~{round(budget.size(carried) or 0):,} that every request carries",
            exclude=True,
        )

    def _make_room(self) -> None:
        """Let go of the newest skills, if a prompt would not fit otherwise and does then."""
        budget = self.compactor.budget
        dropped, ceiling = drop_unfitting(budget, self._too_late), budget.ceiling
        for skill in dropped:
            self.tell(
                f"Skill '{skill.name}' is not active any more: its text does not fit in the "
                f"{ceiling:,}-token context."
            )

    def _may_fold(self, refusal: ContextOverflow, window: int | None) -> bool:
        """One fold for a request. One that brought nothing does not count when the refusal
        names no window, or a smaller one than was known."""
        if self._fold is None:
            return True
        known = self.compactor.budget.window
        news = refusal.window is None or window is None or (known is not None and known < window)
        return not self._fold.folded and news

    def _shorter_than(self, sent: list[Message]) -> bool:
        """Whether the view is shorter than the one that was sent, and not known to be too
        long."""
        render, now = self.compactor.budget.render, self.compactor.budget.conversation.snapshot
        return render(now.view()) < render(sent) and not self.compactor.beyond(now.view())

    def _fits(self) -> bool:
        """Whether the figures say so, be they an estimate."""
        budget = self.compactor.budget
        left = budget.left(budget.conversation.snapshot.view())
        return left is not None and left >= 0

    def _send(self, *, again: bool = False) -> Verdict:
        if self._too_late():
            return Verdict(Next.CANCELLED)
        self.charge()
        self._replayed, self._window = again, self.compactor.budget.window
        conversation = self.compactor.budget.conversation
        conversation.sent()
        self._sent = conversation.snapshot.view()
        return Verdict(Next.SEND)

    def _stop(self, reason: str, *, exclude: bool = False) -> Verdict:
        """The turn ends. Its prompt was not accepted, if it still waits for that, so a fold
        that holds it does not count."""
        if self._too_late():
            return Verdict(Next.CANCELLED)
        conversation = self.compactor.budget.conversation
        if exclude:
            conversation.exclude_request()
        conversation.unstage()
        conversation.close_request()
        return Verdict(Next.STOP, reason)

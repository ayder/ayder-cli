"""What one session knows of its model: the limits it looked up and the last reply.

A lookup runs beside the session, so nothing waits for it unless it must. Each one has a tag,
``(epoch, seq)``: a switch of the profile or model starts a new epoch, a second lookup of the same
model the next ``seq``. Only the newest tag may publish, so an answer that comes late is dropped,
whatever it says and whether or not its lookup obeyed the cancellation.

Everything runs on the session's event loop; ``snapshot`` may be read from any thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from ayder_cli.context.facts import UNKNOWN_LIMITS, Limits, Usage
from ayder_cli.log import get_logger
from ayder_cli.providers.retry import RetryingProvider, limits_within, unwrapped

logger = get_logger("llm")

_NOTHING_REPORTED = Usage(None, None, None, None, None)


class ModelSwitched(Exception):
    """The session left the model while a request to it still waited for its limits. Nothing was
    sent."""


@dataclass(frozen=True)
class FactsSnapshot:
    """The facts at one moment. The reply has a count of its own: a lookup never touches it."""

    epoch: int = 1
    seq: int = 0
    limits: Limits = UNKNOWN_LIMITS
    pending: bool = False  # a lookup is on its way
    reply: Usage | None = None  # None until the model has replied
    reply_revision: int = 0


class FactsSession:
    """The lookups and the last reply of one running session. Building one starts nothing."""

    def __init__(
        self, provider: Any, model: str, *, driver: object = None, timeout: object = 0.0
    ) -> None:
        self._lock = threading.Lock()
        self._snapshot = FactsSnapshot()
        self._running = False
        self._answered = asyncio.Event()  # of the newest lookup
        self._entered = asyncio.Event()  # the newest lookup is with the driver, or over
        self._tasks: set[asyncio.Task[None]] = set()
        # The drivers' calls that outlive their task: cancelled, and not ended yet.
        self._left: set[asyncio.Task[Limits]] = set()
        self._waiting: set[asyncio.Task[Any] | None] = set()
        self._first_request = True  # still to come in this epoch
        self.published: Callable[[], object] = lambda: None  # called after each answer that counts
        self._use(provider, model, driver, timeout)

    @property
    def snapshot(self) -> FactsSnapshot:
        with self._lock:
            return self._snapshot

    def start(self) -> None:
        """Look the model's limits up, on the running event loop."""
        self._running = True
        self._issue(self._snapshot.epoch, self._snapshot.seq + 1)

    def switch(
        self, provider: Any, model: str, *, driver: object = None, timeout: object = 0.0
    ) -> None:
        """Take over another profile or model: nothing known of the earlier one is kept."""
        self._use(provider, model, driver, timeout)
        self._first_request = True
        self._retire()

    async def asked(self) -> None:
        """Return once the driver has the newest lookup, however long its answer takes. A lookup
        is a task, which a session that ends right after issuing it would cancel unstarted."""
        while self._snapshot.pending and not self._entered.is_set():
            await self._entered.wait()

    async def aclose(self) -> None:
        """End the session's lookups. Returns when the last one has ended."""
        self._running = False
        self._retire()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.gather(*self._left, return_exceptions=True)

    @contextmanager
    def bound(self) -> Iterator[None]:
        """Let the requests made inside share this session's lookup, see ``request_limits``. The
        caller is the one who waits for it, also where a task of its own makes the request."""
        token = _bound.set((self, self._snapshot.epoch, asyncio.current_task()))
        try:
            yield
        finally:
            _bound.reset(token)

    def looks_up(self, driver: Any, model: str) -> bool:
        """Whether this session's lookups are about ``driver``'s ``model``."""
        return self._running and self._provider is driver and self._model == model

    async def wait(self, epoch: int, task: asyncio.Task[Any] | None = None) -> Limits:
        """The limits, once the newest lookup of ``epoch`` has answered. Unknown when the session
        has left that epoch. Cancelling the caller leaves the lookup to everyone else. ``task`` is
        who is held up, if not the caller."""
        task = task or asyncio.current_task()
        self._waiting.add(task)
        try:
            while self._snapshot.pending and self._snapshot.epoch == epoch:
                await self._answered.wait()
        finally:
            self._waiting.discard(task)
        return self._snapshot.limits if self._snapshot.epoch == epoch else UNKNOWN_LIMITS

    def left(self, epoch: int) -> bool:
        """Whether the session goes on with another model than that of ``epoch``."""
        return self._running and epoch != self._snapshot.epoch

    def is_waiting(self, task: asyncio.Task[Any]) -> bool:
        """Whether ``task`` is held up by a lookup right now."""
        return task in self._waiting

    def record_reply(self, epoch: int, facts: Usage | None, revision: int | None = None) -> None:
        """Keep a complete reply's facts; a driver that reports none still replied. ``revision``
        is the reply's at the request's start: the reply is dropped if another change came first."""
        if epoch == self._snapshot.epoch and revision in (None, self._snapshot.reply_revision):
            self._replace(
                reply=facts or _NOTHING_REPORTED,
                reply_revision=self._snapshot.reply_revision + 1,
            )

    def forget_reply(self) -> None:
        """The conversation starts anew: no reply yet. The model and what is known of it stay."""
        self._replace(reply=None, reply_revision=self._snapshot.reply_revision + 1)

    def request_ended(self, epoch: int) -> None:
        """A request of ``epoch`` got its reply or a refusal for length, and its slot is free.

        An Ollama server loads the model for the first one, with a window that may differ from
        what it reported before: that figure stops counting and is looked up again, once.
        """
        if epoch != self._snapshot.epoch or not self._first_request:
            return
        self._first_request = False
        if self._driver == "ollama":
            self._issue(epoch, self._snapshot.seq + 1)

    def _use(self, provider: Any, model: str, driver: object, timeout: object) -> None:
        # A wrapper brings its own timeout; the session asks the driver inside it, with that
        # one timer, and so keeps hold of the call.
        if isinstance(provider, RetryingProvider):
            provider, timeout = unwrapped(provider)
        self._provider, self._model = provider, model
        self._driver = driver if isinstance(driver, str) else None
        self._seconds = float(timeout) if isinstance(timeout, (int, float)) else 0.0

    def _retire(self) -> None:
        self._issue(
            self._snapshot.epoch + 1, 1,
            reply=None, reply_revision=self._snapshot.reply_revision + 1,
        )

    def _issue(self, epoch: int, seq: int, **changes: Any) -> None:
        """Make ``(epoch, seq)`` the only tag that may publish, then start its lookup."""
        for task in (*self._tasks, *self._left):
            task.cancel()
        self._replace(
            epoch=epoch, seq=seq, limits=UNKNOWN_LIMITS, pending=self._running, **changes
        )
        # Whoever waits on the earlier lookup looks again, even if that one never ends.
        self._answered.set()
        self._entered.set()
        self._answered, self._entered = asyncio.Event(), asyncio.Event()
        if self._running:
            lookup = asyncio.create_task(self._look_up(
                epoch, seq, self._provider, self._model, self._seconds, self._entered
            ))
            self._tasks.add(lookup)
            lookup.add_done_callback(self._tasks.discard)

    async def _look_up(
        self, epoch: int, seq: int, provider: Any, model: str, seconds: float,
        entered: asyncio.Event,
    ) -> None:
        limits = UNKNOWN_LIMITS
        try:
            limits = await limits_within(provider, model, seconds, self._left, entered.set)
        except Exception:
            # The built-in drivers answer their client's errors with unknown limits; this is a
            # plugin's own fault, and it must not end the session.
            logger.exception("Model limits lookup failed")
        finally:
            entered.set()  # however it ended, nobody waits for it to start
            if (epoch, seq) == (self._snapshot.epoch, self._snapshot.seq):
                self._replace(limits=limits, pending=False)
                self._answered.set()
                self.published()

    def _replace(self, **changes: Any) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, **changes)


# The session whose request is being made, its epoch when the request started, and who asked.
_bound: ContextVar[tuple[FactsSession, int, asyncio.Task[Any] | None] | None] = ContextVar(
    "facts_session", default=None
)


async def request_limits(
    driver: Any, model: str, lookup: Callable[[str], Awaitable[Limits]]
) -> Limits:
    """The limits a driver needs before it can send a request: the bound session's, which may
    still be on their way, or one ``lookup`` for this request where no session is bound."""
    if bound := _bound.get():
        session, epoch, task = bound
        if epoch != session.snapshot.epoch or session.looks_up(driver, model):
            limits = await session.wait(epoch, task)
            if session.left(epoch):
                raise ModelSwitched
            return limits
    return await lookup(model)

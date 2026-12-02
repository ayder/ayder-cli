"""Per-profile pools of request slots: how many LLM requests may be in flight at once.

A profile's pool is shared by every provider built for it in this process (the
main chat and its agents), so together they stay within the profile's
``max_concurrent_requests``. Separate ayder processes do not share a pool.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import TracebackType
from typing import Optional


LimitFrom = Callable[[BaseException], Optional[int]]


class RequestSlots:
    """A pool of request slots, sized by the configured limit and the server's.

    ``limit`` is the profile's ``max_concurrent_requests`` (0 = none). A server
    limit N, read from a refusal, sets the pool to N and starts a new epoch.
    Only requests that took their slot in the current epoch count; after N of
    them complete the server limit rises by one, and once it reaches the
    configured limit it no longer applies. Capacity 0 means unlimited.

    Waiters are plain futures created on the running loop at each wait, so one
    pool serves any event loop over the process's lifetime.
    """

    def __init__(self, limit: int = 0) -> None:
        self._limit = limit
        self._server: Optional[int] = None
        self._epoch = 0  # advanced by each refusal
        self._counted = 0  # completions toward the next rise, this epoch
        self._in_use = 0
        self._waiters: list[asyncio.Future[None]] = []

    @property
    def capacity(self) -> int:
        limits = [n for n in (self._limit, self._server) if n]
        return min(limits) if limits else 0

    @property
    def in_use(self) -> int:
        return self._in_use

    def set_limit(self, limit: int) -> None:
        """Set the configured limit; requests already in flight keep their slots."""
        self._limit = limit
        self._wake()

    def server_limit(self, limit: int) -> None:
        """Set the pool to the limit the server reported; requests already in
        flight no longer count toward growing it back."""
        self._server = limit
        self._epoch += 1
        self._counted = 0

    def _completed(self, epoch: int) -> None:
        if self._server is None or epoch != self._epoch:
            return
        self._counted += 1
        if self._counted < self._server:
            return
        self._server += 1
        self._counted = 0
        if self._limit and self._server >= self._limit:
            self._server = None
        self._wake()

    def _has_room(self) -> bool:
        capacity = self.capacity
        return capacity <= 0 or self._in_use < capacity

    def _wake(self) -> None:
        # Every waiter re-checks for room; pools are small, so waking all is cheap.
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _acquire(self) -> int:
        while not self._has_room():
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except asyncio.CancelledError:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                raise
        self._in_use += 1
        return self._epoch

    def _release(self) -> None:
        self._in_use -= 1
        self._wake()

    def hold(self, limit_from: Optional[LimitFrom] = None) -> "_Hold":
        """Hold one slot for the duration of an ``async with`` block.

        A block that ends cleanly counts as a completed request. A block that
        raises lowers the pool when ``limit_from`` reads a limit from the error.
        """
        return _Hold(self, limit_from)


class _Hold:
    """One request's slot; see ``RequestSlots.hold``."""

    def __init__(self, pool: RequestSlots, limit_from: Optional[LimitFrom]) -> None:
        self._pool = pool
        self._limit_from = limit_from
        self._epoch = 0

    async def __aenter__(self) -> None:
        self._epoch = await self._pool._acquire()

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self._pool._release()
        if exc is None:
            self._pool._completed(self._epoch)
        elif self._limit_from is not None:
            limit = self._limit_from(exc)
            if limit:
                self._pool.server_limit(limit)


_POOLS: dict[str, RequestSlots] = {}


def slots_for(profile: str, limit: int) -> RequestSlots:
    """The process-wide pool for ``profile``, with its configured ``limit``."""
    pool = _POOLS.get(profile)
    if pool is None:
        pool = _POOLS[profile] = RequestSlots(limit)
    else:
        pool.set_limit(limit)
    return pool

"""Per-profile pools of request slots: how many LLM requests may be in flight at once.

A profile's pool is shared by every provider built for it in this process (the
main chat and its agents), so together they stay within the profile's
``max_concurrent_requests``. Separate ayder processes do not share a pool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class RequestSlots:
    """A resizable pool of request slots. Capacity 0 means unlimited.

    Waiters are plain futures created on the running loop at each wait, so one
    pool serves any event loop over the process's lifetime.
    """

    def __init__(self, capacity: int = 0) -> None:
        self._capacity = capacity
        self._in_use = 0
        self._waiters: list[asyncio.Future[None]] = []

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def in_use(self) -> int:
        return self._in_use

    def set_capacity(self, capacity: int) -> None:
        """Resize the pool; requests already in flight keep their slots."""
        self._capacity = capacity
        self._wake()

    def _has_room(self) -> bool:
        return self._capacity <= 0 or self._in_use < self._capacity

    def _wake(self) -> None:
        # Every waiter re-checks for room; pools are small, so waking all is cheap.
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Hold one slot for the duration of the block, waiting for one if needed."""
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
        try:
            yield
        finally:
            self._in_use -= 1
            self._wake()


_POOLS: dict[str, RequestSlots] = {}


def slots_for(profile: str, capacity: int) -> RequestSlots:
    """The process-wide pool for ``profile``, resized to ``capacity``."""
    pool = _POOLS.get(profile)
    if pool is None:
        pool = _POOLS[profile] = RequestSlots(capacity)
    else:
        pool.set_capacity(capacity)
    return pool

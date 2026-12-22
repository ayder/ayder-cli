"""One wait for the tests that drive a mounted app."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


async def until(pilot: Any, condition: Callable[[], Any]) -> None:
    """Let the app work until ``condition`` holds; it never coming true fails the test here."""
    for _ in range(300):
        if condition():
            return
        await pilot.pause()
    raise AssertionError("the app never got to what the test waits for")

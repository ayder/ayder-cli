"""Preserved agent conversations owned by one session registry."""

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ayder_cli.core.context import _owned_private_dir


@dataclass
class AgentContext:
    id: str
    names: set[str]
    branch: str | None
    scratch_dir: Path | None
    messages: list[dict] = field(default_factory=list)

    def summary(self, run_id: int | None) -> dict:
        """Measure the full history before any provider-specific trimming."""
        encoded = json.dumps(self.messages, ensure_ascii=False, separators=(",", ":"))
        return {
            "id": self.id,
            "branch": self.branch,
            "message_count": len(self.messages),
            "characters": len(encoded),
            "run_id": run_id,
        }


@dataclass
class LiveContext:
    """Loop-local coordination and prompt comparison, never session data."""

    history: AgentContext
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    prompt_inputs: tuple | None = None


def new_context(
    existing: dict[str, LiveContext], name: str, branch: str | None, parent: Path | None
) -> AgentContext:
    """Reserve a fresh short id and a private child of the session scratch."""
    while True:
        raw = uuid.uuid4().hex[:8]
        key = f"{raw[:4]}-{raw[4:]}"
        if key in existing:
            continue
        scratch = None
        try:
            if parent is not None and _owned_private_dir(parent):
                (parent / key).mkdir(mode=0o700)
                scratch = parent / key
        except FileExistsError:
            continue
        except OSError:
            pass  # As for a temp run, scratch is optional.
        return AgentContext(key, {name}, branch, scratch)

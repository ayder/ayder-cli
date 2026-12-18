"""Public agent types. File commands run before tool discovery."""

from typing import Any

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.run import AgentRun

__all__ = ["AgentDefinition", "AgentRun", "AgentRunner", "AgentRunOutcome", "AgentRegistry"]


def __getattr__(name: str) -> Any:
    if name == "AgentRegistry":
        from ayder_cli.agents.registry import AgentRegistry

        return AgentRegistry
    if name in {"AgentRunner", "AgentRunOutcome"}:
        from ayder_cli.agents import runner

        return getattr(runner, name)
    raise AttributeError(name)

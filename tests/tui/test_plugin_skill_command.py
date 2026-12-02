"""/skill loads a plugin's skill and completes its name (GitHub #20).

Layer: tui, the real AyderApp under ``run_test()``; no turn reaches a provider.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.core.skills import active_skills
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from tests.loops.turn_fakes import ScriptedProvider


@pytest.mark.anyio
async def test_skill_command_loads_and_completes_a_plugin_skill(
    install_global_plugins, monkeypatch, tmp_path
):
    install_global_plugins(dict(name="demo", tags=("demo",), skills=("demo-skill",)))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core", "metadata", "demo"]))
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([])

    assert "/skill plugin:demo-skill" in app.commands
    async with app.run_test() as pilot:
        app._handle_command("/skill plugin:demo-skill")
        for _ in range(100):
            if active_skills(app.messages):
                break
            await pilot.pause(0.01)

    assert [load.name for load in active_skills(app.messages)] == ["plugin:demo-skill"]

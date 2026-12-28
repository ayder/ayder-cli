import pytest

import ayder_cli.tui as tui
from ayder_cli.core import config as config_module
from ayder_cli.providers import ProviderUnavailableError


def test_run_tui_exits_when_provider_unavailable(monkeypatch, capsys, tmp_path):
    """run_tui() prints the actionable error and raises SystemExit(1)."""
    def boom(*a, **k):
        raise ProviderUnavailableError(
            "anthropic", "anthropic",
            {"openai": True, "ollama": True, "deepseek": True,
             "anthropic": False, "google": False, "glm": False},
        )
    # run_tui constructs AyderApp (module-global in ayder_cli.tui); patch it to raise.
    monkeypatch.setattr(tui, "AyderApp", boom)
    monkeypatch.setattr(tui, "get_log_dir", lambda: tmp_path)  # stderr.log goes here

    with pytest.raises(SystemExit) as ei:
        tui.run_tui(permissions=set())
    assert ei.value.code == 1
    assert "pip install ayder-cli[anthropic]" in capsys.readouterr().err


@pytest.mark.parametrize("default, resumed", [("old", None), ("now", "old")],
                         ids=["default-profile", "resumed-session"])
def test_run_tui_does_not_start_with_another_model_for_a_removed_driver(
    monkeypatch, capsys, tmp_path, default, resumed
):
    """Baseline regression: the profile starts with the native driver. Its replacement is the
    user's to set: ayder must not go on with a provider they did not choose."""
    path = tmp_path / "config.toml"
    path.write_text(f'''config_version = "2.0"
[app]
provider = "{default}"
[llm.now]
driver = "openai"
[llm.old]
driver = "qwen"
api_key = "CANARY"
''')
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(tui, "get_log_dir", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tui.AyderApp, "run", lambda *a, **k: pytest.fail("the TUI started"))

    with pytest.raises(SystemExit) as raised:
        tui.run_tui(permissions=set(), provider=resumed)

    said = capsys.readouterr().err
    assert raised.value.code == 1
    assert "the 'qwen' driver was removed" in said and "CANARY" not in said

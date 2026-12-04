"""`ayder plugin install` takes an official plugin's name (spec S3).

``ayder plugin install browser-tools`` installs from the official repository
(https://github.com/ayder/ayder-plugins); ``name@ref`` installs it at a branch,
tag or commit. GitHub is scripted (``tests.tools.fake_github``); the version in
each installed plugin.toml says which commit it came from.
"""

from __future__ import annotations

import pytest

from ayder_cli.tools.plugin_manager import (
    PluginError,
    RefNotFoundError,
    install_plugin,
    read_plugins_json,
    shadowed_folder_notice,
)
from tests.tools.fake_github import FakeGitHub
from tests.tools.plugin_fixtures import write_plugin

OFFICIAL = "https://github.com/ayder/ayder-plugins"


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr("ayder_cli.tools.plugin_github.urlopen", fake)
    return fake


@pytest.fixture
def global_dir(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "global_plugins"
    monkeypatch.setattr("ayder_cli.tools.plugin_manager.GLOBAL_PLUGINS_DIR", plugins_dir)
    return plugins_dir


@pytest.fixture
def cwd(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def _entry(global_dir, name="browser-tools") -> dict:
    return read_plugins_json(global_dir)["plugins"][name]


def _installed_version(global_dir, name="browser-tools") -> str:
    toml = (global_dir / name / "plugin.toml").read_text(encoding="utf-8")
    return toml.split('version = "', 1)[1].split('"', 1)[0]


# Step 10: a bare name


def test_a_bare_name_installs_the_official_plugin(github, global_dir, cwd):
    """Baseline regression: f7496e7 read the name as a missing local path."""
    install_plugin("browser-tools")
    entry = _entry(global_dir)
    assert entry["source"] == f"{OFFICIAL}/browser-tools"
    assert entry["source_type"] == "github" and entry["ref"] is None
    assert _installed_version(global_dir) == "1.0.0"  # the default branch


def test_an_unknown_name_names_the_url_it_looked_in(github, global_dir, cwd):
    """Baseline regression: f7496e7 reported a missing local plugin.toml."""
    with pytest.raises(PluginError, match=f"{OFFICIAL}/no-such-plugin"):
        install_plugin("no-such-plugin")


@pytest.mark.parametrize("source", ["browser-tools", "./browser-tools"])
def test_a_folder_in_the_working_directory_wins(github, global_dir, cwd, source):
    """Preservation (D6): an existing local folder installs as before."""
    write_plugin(cwd, "browser-tools", version="7.0.0")
    install_plugin(source)
    assert _entry(global_dir)["source_type"] == "local"
    assert _installed_version(global_dir) == "7.0.0"
    assert github.urls == []


# Step 11: name@ref


@pytest.mark.parametrize(
    "ref, version",
    [("dev", "1.1.0"), ("feat/zdt-1.2-p4-tabs", "1.2.0")],
)
def test_name_at_ref_installs_the_official_plugin_at_that_ref(
    github, global_dir, cwd, ref, version
):
    """Baseline regression: aa08378 read "browser-tools@<ref>" as a name or path."""
    install_plugin(f"browser-tools@{ref}")
    entry = _entry(global_dir)
    assert entry["ref"] == ref
    assert entry["source"] == f"{OFFICIAL}/tree/{ref}/browser-tools"
    assert _installed_version(global_dir) == version


def test_name_at_nothing_says_the_ref_is_missing(github, global_dir, cwd):
    """Baseline regression: aa08378 looked for a plugin named "browser-tools@"."""
    with pytest.raises(PluginError, match="Missing ref after '@'"):
        install_plugin("browser-tools@")
    assert github.urls == []


# Step 12: name@v<version> (D9)


def test_a_release_shorthand_installs_the_per_plugin_tag(github, global_dir, cwd):
    """Baseline regression: 163a6f6 took the repo-wide v1.2.0 (version 1.1.5)."""
    install_plugin("browser-tools@v1.2.0")
    entry = _entry(global_dir)
    assert entry["ref"] == "browser-tools-v1.2.0"
    assert entry["source"] == f"{OFFICIAL}/tree/browser-tools-v1.2.0/browser-tools"
    assert _installed_version(global_dir) == "1.2.0"


def test_a_release_whose_version_differs_is_refused(github, global_dir, cwd):
    """Baseline regression: 163a6f6 installed v9.0.0, whose plugin is 1.1.2."""
    with pytest.raises(PluginError) as raised:
        install_plugin("browser-tools@v9.0.0")
    message = str(raised.value)
    assert "1.1.2" in message and "9.0.0" in message and "<plugin>-v<version>" in message
    assert not (global_dir / "browser-tools").exists()
    assert not (global_dir / "plugins.json").exists()


def test_a_release_falls_back_to_the_repo_wide_tag(github, global_dir, cwd):
    """Preservation: with no per-plugin tag, v1.3.0 (version 1.3.0) installs."""
    install_plugin("browser-tools@v1.3.0")
    assert _entry(global_dir)["ref"] == "v1.3.0"
    assert _installed_version(global_dir) == "1.3.0"


# Review round 1 (ayder-cli-reviewer): C1, C2


@pytest.mark.parametrize("source", ["browser-tools#dev", "browser-tools?x=1"])
def test_a_name_with_url_characters_is_looked_up_as_written(
    github, global_dir, cwd, source
):
    """Baseline regression (C1): 0bcb1cb cut the name at "#" or "?" and
    installed browser-tools from the default branch."""
    with pytest.raises(PluginError, match="No official plugin named"):
        install_plugin(source)
    assert not (global_dir / "browser-tools").exists()


@pytest.mark.parametrize(
    "source", ["some/dir", "some\\dir", "./missing", ".hidden", "~x", "c:x"]
)
def test_a_source_that_is_no_bare_name_stays_a_local_path(
    github, global_dir, cwd, source
):
    """Preservation (C2): separators and a leading . or ~ mean a path."""
    with pytest.raises(PluginError, match="plugin.toml not found"):
        install_plugin(source)
    assert github.urls == []


def test_name_at_ref_goes_to_github_even_beside_a_folder_of_that_name(
    github, global_dir, cwd
):
    """Preservation (C2, C4): D6 compares the whole source with the files."""
    write_plugin(cwd, "browser-tools", version="7.0.0")
    install_plugin("browser-tools@dev")
    assert _entry(global_dir)["ref"] == "dev"
    assert _installed_version(global_dir) == "1.1.0"


def test_name_at_an_unknown_ref_is_refused(github, global_dir, cwd):
    """Preservation (C2): S2's error for a ref that matches nothing."""
    with pytest.raises(RefNotFoundError, match="No branch, tag or commit"):
        install_plugin("browser-tools@nosuch")


def test_an_unknown_name_at_a_ref_names_the_url(github, global_dir, cwd):
    """Preservation (C2): a name missing at that ref says where it looked."""
    with pytest.raises(PluginError) as raised:
        install_plugin("no-such-plugin@dev")
    assert "No official plugin named 'no-such-plugin'" in str(raised.value)
    assert f"{OFFICIAL}/tree/dev/no-such-plugin" in str(raised.value)


# The notice beside a same-named folder (user, 2026-12-04)


def test_name_at_ref_beside_a_folder_says_which_copy_installs(cwd):
    """New interface: `ayder plugin install` prints this line before installing."""
    write_plugin(cwd, "browser-tools", version="7.0.0")
    assert shadowed_folder_notice("browser-tools@dev") == (
        "Installing browser-tools from GitHub at dev; ./browser-tools is not used."
    )


@pytest.mark.parametrize("source", ["browser-tools@dev", "browser-tools", "./browser-tools"])
def test_no_notice_without_a_shadowed_folder(cwd, source):
    """Preservation: no folder beside name@ref, or a local install, says nothing."""
    if source != "browser-tools@dev":
        write_plugin(cwd, "browser-tools", version="7.0.0")
    assert shadowed_folder_notice(source) is None

"""A plugin install leaves out tests and caches (2.5.13 plan, step 3).

Both installs copied the plugin's whole folder: a local install brought
``.git``, ``.venv`` and ``__pycache__`` along, and a GitHub install the
plugin's ``tests/``. ayder loads only the definitions module plugin.toml
names and ``skills/``.
"""

from __future__ import annotations

import pytest

from ayder_cli.tools.plugin_manager import (
    PluginError,
    install_plugin_from_github,
    install_plugin_from_local,
    load_plugin_definitions,
)
from tests.tools.fake_github import FakeGitHub
from tests.tools.plugin_fixtures import write_plugin

EXCLUDED = ("tests", ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache")


@pytest.fixture
def global_dir(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "global_plugins"
    monkeypatch.setattr("ayder_cli.tools.plugin_manager.GLOBAL_PLUGINS_DIR", plugins_dir)
    return plugins_dir


@pytest.fixture
def source(tmp_path):
    """A working plugin folder as a developer has it: tests, a venv, caches."""
    folder = write_plugin(tmp_path / "src", "demo-tools", skills=("demo",))
    for name in EXCLUDED:
        (folder / name).mkdir()
        (folder / name / "x.txt").write_text("x")
    (folder / "__pycache__" / "demo.cpython-312.pyc").write_bytes(b"\x00")
    (folder / "stale.pyc").write_bytes(b"\x00")
    (folder / "pytest.ini").write_text("[pytest]\n")
    return folder


def test_a_local_install_leaves_out_tests_and_caches(global_dir, source):
    """Baseline regression: copytree had no ignore list."""
    install_plugin_from_local(source)
    installed = global_dir / "demo-tools"
    left = sorted(p.name for p in installed.iterdir())
    assert not [name for name in EXCLUDED if name in left]
    assert "stale.pyc" not in left
    assert {"plugin.toml", "skills", "pytest.ini"} <= set(left)


def test_a_plugin_installed_without_them_still_loads(global_dir, source):
    """Preservation: the definitions module and its tools come through."""
    install_plugin_from_local(source)
    definitions, handlers = load_plugin_definitions(global_dir / "demo-tools")
    assert definitions and handlers
    assert (global_dir / "demo-tools" / "skills" / "demo" / "SKILL.md").is_file()


def test_a_github_install_leaves_out_tests_and_caches(global_dir, monkeypatch):
    """Baseline regression: the plugin's tests/ came along from GitHub."""
    monkeypatch.setattr("ayder_cli.tools.plugin_github.urlopen", FakeGitHub())
    install_plugin_from_github("https://github.com/ayder/ayder-plugins/tree/dev/zendriver-tools")
    left = {p.name for p in (global_dir / "zendriver-tools").iterdir()}
    assert "tests" not in left and "__pycache__" not in left
    assert left == {"plugin.toml", "defs.py", "pytest.ini"}


def test_tests_folders_below_the_top_level_are_kept(global_dir, source):
    """Baseline regression (review m1): "tests" at any depth dropped a skill
    named tests and a package's tests module the plugin imports."""
    (source / "skills" / "tests").mkdir()
    (source / "skills" / "tests" / "SKILL.md").write_text("---\nname: tests\n---\nRun them.\n")
    (source / "helpers" / "tests").mkdir(parents=True)
    (source / "helpers" / "tests" / "fixtures.py").write_text("DATA = 1\n")
    install_plugin_from_local(source)
    installed = global_dir / "demo-tools"
    assert (installed / "skills" / "tests" / "SKILL.md").is_file()
    assert (installed / "helpers" / "tests" / "fixtures.py").is_file()
    assert not (installed / "tests").exists()


def test_links_in_a_local_plugin_are_not_installed(global_dir, source):
    """Baseline regression (review M1): copytree followed links, and a
    dangling one failed the copy halfway. A plugin holds no links."""
    (source / "current").symlink_to("build/out.txt")  # dangling
    (source / "LICENSE").symlink_to(source.parent / "LICENSE-shared")
    (source.parent / "LICENSE-shared").write_text("MIT\n")
    install_plugin_from_local(source)
    installed = global_dir / "demo-tools"
    assert not (installed / "current").exists() and not (installed / "current").is_symlink()
    assert not (installed / "LICENSE").exists()
    assert (installed / "plugin.toml").is_file()


def test_a_failed_copy_keeps_the_installed_version(global_dir, source):
    """Baseline regression (review M1a): --force removed the installed copy
    before copying, so a copy that failed left new files under the old record
    or nothing at all."""
    install_plugin_from_local(source)
    installed = global_dir / "demo-tools"
    before = sorted(p.name for p in installed.iterdir())
    old_toml = (installed / "plugin.toml").read_text()
    (source / "plugin.toml").write_text(old_toml + "# the next version\n")
    unreadable = source / "secret.py"
    unreadable.write_text("x = 1\n")
    unreadable.chmod(0)
    try:
        with pytest.raises(OSError):
            install_plugin_from_local(source, force=True)
    finally:
        unreadable.chmod(0o644)
    assert sorted(p.name for p in installed.iterdir()) == before
    assert (installed / "plugin.toml").read_text() == old_toml  # not the half-copied version
    assert [p.name for p in global_dir.iterdir() if p.name.startswith(".")] in ([], [".installing"])
    assert not any((global_dir / ".installing").glob("*"))


@pytest.mark.parametrize("linked", ["plugin.toml", "demo_tools_defs.py"])
def test_a_linked_manifest_or_definitions_module_is_refused(global_dir, source, linked):
    """Baseline regression (review 2, m3): links are left out, so the install
    reported success for a plugin that cannot load."""
    real = source.parent / f"real-{linked}"
    (source / linked).rename(real)
    (source / linked).symlink_to(real)
    with pytest.raises(PluginError, match=f"'{linked}' is a link"):
        install_plugin_from_local(source)
    assert not (global_dir / "demo-tools").exists()

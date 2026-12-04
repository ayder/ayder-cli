"""The missing-module warning names the plugin's recorded source (2.5.12 G11, D6).

A global plugin whose module imports a package that isn't installed is
skipped with a warning naming the reinstall command. Reinstalling from the
installed folder re-records the plugin as a local copy of itself, which loses
its GitHub source and ref, so the command names the source plugins.json
records. Real discover_global_plugins() on fixture folders; no network
(environment: local-faked).
"""
from __future__ import annotations

import shlex

from tests.tools.plugin_fixtures import module_stem, record_install

SOURCE = "https://github.com/ayder/ayder-plugins/tree/needy-v1.0.0/needy"


def _install_needy(install_global_plugins, tmp_path):
    """Install ``needy``, whose definitions import a package that isn't installed."""
    install_global_plugins()  # patch the global folder; nothing installed yet
    from tests.tools.plugin_fixtures import write_plugin

    folder = write_plugin(tmp_path / "global-plugins", "needy")
    (folder / f"{module_stem('needy')}_defs.py").write_text(
        "import ayder_test_absent_module\nTOOL_DEFINITIONS = ()\n", encoding="utf-8"
    )
    return folder


def _warnings(loguru_caplog) -> list[str]:
    return [r["message"] for r in loguru_caplog.only("WARNING").records
            if "missing a dependency" in r["message"]]


def test_the_warning_names_the_recorded_source(install_global_plugins, tmp_path, loguru_caplog):
    """Baseline regression: the warning named the installed folder."""
    _install_needy(install_global_plugins, tmp_path)
    record_install(tmp_path / "global-plugins", "needy", version="1.0.0",
                   source=SOURCE, source_type="github")
    from ayder_cli.tools import plugin_manager

    plugin_manager.discover_global_plugins()

    [message] = _warnings(loguru_caplog)
    assert f"`ayder plugin install {SOURCE} --force`" in message, message
    assert "'ayder_test_absent_module'" in message


def test_without_a_record_the_warning_names_the_folder(install_global_plugins, tmp_path, loguru_caplog):
    """Baseline regression: the warning said `ayder install-plugin`; with no
    record it still names the installed folder, shell-quoted."""
    folder = _install_needy(install_global_plugins, tmp_path)
    from ayder_cli.tools import plugin_manager

    plugin_manager.discover_global_plugins()

    [message] = _warnings(loguru_caplog)
    assert f"`ayder plugin install {shlex.quote(str(folder))} --force`" in message, message


def test_a_recorded_source_with_a_space_is_quoted(install_global_plugins, tmp_path, loguru_caplog):
    """Preservation (review n2): a local source with a space is shell-quoted."""
    _install_needy(install_global_plugins, tmp_path)
    source = tmp_path / "my plugins" / "needy"
    record_install(tmp_path / "global-plugins", "needy", version="1.0.0", source=str(source))
    from ayder_cli.tools import plugin_manager

    plugin_manager.discover_global_plugins()

    [message] = _warnings(loguru_caplog)
    assert f"`ayder plugin install {shlex.quote(str(source))} --force`" in message, message

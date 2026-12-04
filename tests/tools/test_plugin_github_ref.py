"""`ayder plugin install` honours the ref in a /tree/<ref>/ or /blob/<ref>/ URL (spec S2).

The ref was dropped: a branch with a slash broke the path ("Plugin not found
at …/contents/zdt-1.2-p4-tabs/zendriver-tools?ref=main") and any other ref
silently installed the default branch's copy. GitHub is scripted
(``tests.tools.fake_github``); the version in each installed plugin.toml says
which commit it came from.
"""

from __future__ import annotations

import tarfile

import pytest

from ayder_cli.tools.plugin_manager import (
    PluginError,
    install_plugin_from_github,
    read_plugins_json,
    update_plugin,
)
from tests.tools.fake_github import API, RAW, SHA40, FakeGitHub, plugin_toml

REPO = "https://github.com/ayder/ayder-plugins"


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


def _installed_version(global_dir, name="zendriver-tools") -> str:
    toml = (global_dir / name / "plugin.toml").read_text(encoding="utf-8")
    return toml.split('version = "', 1)[1].split('"', 1)[0]


@pytest.mark.parametrize(
    "ref, version",
    [
        ("feat/zdt-1.2-p4-tabs", "1.2.0"),  # a branch with a slash
        ("dev", "1.1.0"),  # a branch without one
        ("v1.2.0", "1.1.5"),  # a tag
        (SHA40, "0.9.0"),  # a commit
    ],
)
def test_a_tree_url_installs_the_plugin_at_its_ref(github, global_dir, ref, version):
    """Baseline regression: fba679a dropped the ref (main's 1.0.0, or a 404)."""
    install_plugin_from_github(f"{REPO}/tree/{ref}/zendriver-tools")
    assert _installed_version(global_dir) == version


def test_a_blob_url_names_its_ref_the_same_way(github, global_dir):
    """Baseline regression: /blob/<ref>/ is read like /tree/<ref>/."""
    install_plugin_from_github(f"{REPO}/blob/dev/zendriver-tools")
    assert _installed_version(global_dir) == "1.1.0"


def test_files_come_from_the_resolved_commit(github, global_dir):
    """Baseline regression: files came from the contents API, one request each
    (2.5.13); before 2.5.12 they were read by branch name, not by commit."""
    install_plugin_from_github(f"{REPO}/tree/dev/zendriver-tools")
    assert f"{API}/tarball/{'d' * 40}" in github.urls
    assert not [u for u in github.urls if "/contents/" in u or u.startswith(RAW)]


def test_an_install_makes_one_archive_request(github, global_dir):
    """Baseline regression: a request per file and folder used up GitHub's
    60 an hour; now the ref lookup and one archive."""
    install_plugin_from_github(f"{REPO}/tree/dev/zendriver-tools")
    assert github.urls == [f"{API}/commits/dev", f"{API}/tarball/{'d' * 40}"]


def _member(name: str, *, link: str | None = None) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    if link is not None:
        info.type, info.linkname = tarfile.SYMTYPE, link
    return info


def test_an_unsafe_archive_member_fails_the_install(github, global_dir):
    """Baseline regression: the archive is extracted with tarfile's data
    filter; a member it refuses installs nothing."""
    github.extra_members.append((_member("zendriver-tools/../evil"), b"x"))
    with pytest.raises(PluginError, match="unsafe"):
        install_plugin_from_github(f"{REPO}/tree/dev/zendriver-tools")
    assert not (global_dir / "zendriver-tools").exists()
    assert "zendriver-tools" not in read_plugins_json(global_dir)["plugins"]


def _hard_link(name: str, target: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = tarfile.LNKTYPE, target
    return info


@pytest.mark.parametrize(
    "member",
    [
        _member("zendriver-tools/current", link="build/out.txt"),  # dangling
        _member("zendriver-tools/LICENSE", link="../LICENSE"),  # out of the folder
        _member("zendriver-tools/passwd", link="/etc/passwd"),  # absolute
        _hard_link("zendriver-tools/hosts",  # a hard link out of the folder
                   "ayder-ayder-plugins-ddddddd/browser-tools/plugin.toml"),
    ],
    ids=["dangling", "out-of-folder", "absolute", "hard-link"],
)
def test_links_in_the_archive_are_not_installed(github, global_dir, member):
    """Baseline regression (review M1, n1, n2): a dangling link broke the copy
    and left a half-installed folder; a link out of the folder or a hard link
    failed the install. A plugin holds no links: they are left out."""
    github.extra_members.append((member, b""))
    install_plugin_from_github(f"{REPO}/tree/dev/zendriver-tools")
    installed = global_dir / "zendriver-tools"
    assert sorted(p.name for p in installed.iterdir()) == ["defs.py", "plugin.toml", "pytest.ini"]
    assert read_plugins_json(global_dir)["plugins"]["zendriver-tools"]["version"] == "1.1.0"


def test_a_url_without_a_ref_installs_the_default_branch(github, global_dir):
    """Preservation: owner/repo/path still means the default branch."""
    install_plugin_from_github(f"{REPO}/zendriver-tools")
    assert _installed_version(global_dir) == "1.0.0"


def test_a_tail_that_names_no_ref_is_refused(github, global_dir):
    """Baseline regression: fba679a installed main's copy instead."""
    url = f"{REPO}/tree/nosuch/zendriver-tools"
    with pytest.raises(PluginError, match="No branch, tag or commit") as raised:
        install_plugin_from_github(url)
    assert url in str(raised.value)
    assert not (global_dir / "zendriver-tools").exists()


def test_update_plugin_follows_the_branch_in_its_url(github, global_dir):
    """Baseline regression: `ayder plugin update` re-installed the default branch."""
    url = f"{REPO}/tree/dev/zendriver-tools"
    (global_dir / "zendriver-tools").mkdir(parents=True)
    (global_dir / "zendriver-tools" / "plugin.toml").write_text(
        plugin_toml("zendriver-tools", "1.0.0"), encoding="utf-8"
    )
    (global_dir / "plugins.json").write_text(
        '{"plugins": {"zendriver-tools": {"version": "1.0.0", "api_version": 1, '
        f'"source": "{url}", "source_type": "github", '
        '"installed_at": "2026-12-01T00:00:00+00:00", "commit_sha": null}}}',
        encoding="utf-8",
    )

    assert update_plugin("zendriver-tools") == ["zendriver-tools"]
    assert _installed_version(global_dir) == "1.1.0"
    assert read_plugins_json(global_dir)["plugins"]["zendriver-tools"]["version"] == "1.1.0"


@pytest.mark.parametrize(
    "url, ref, sha",
    [
        (f"{REPO}/tree/feat/zdt-1.2-p4-tabs/zendriver-tools", "feat/zdt-1.2-p4-tabs", "f" * 40),
        (f"{REPO}/zendriver-tools", None, "a" * 40),
    ],
)
def test_the_install_record_keeps_the_ref(github, global_dir, url, ref, sha):
    """Baseline regression: plugins.json had no ref before step 4."""
    install_plugin_from_github(url)
    entry = read_plugins_json(global_dir)["plugins"]["zendriver-tools"]
    assert entry.get("ref", "<absent>") == ref
    assert entry["commit_sha"] == sha and entry["source"] == url


def test_a_ref_whose_last_segment_is_a_github_route_still_installs(github, global_dir):
    """Baseline regression (review B1): a raw "/" sent feat/status to the
    commit-status route of "feat" (404), which aborted the install."""
    install_plugin_from_github(f"{REPO}/tree/feat/status/zendriver-tools")
    assert _installed_version(global_dir) == "1.3.0"


def test_a_percent_encoded_ref_is_read_once(github, global_dir):
    """Baseline regression (review B2): %23 was encoded again as %2523."""
    install_plugin_from_github(f"{REPO}/tree/fix/%2312/zendriver-tools")
    assert _installed_version(global_dir) == "1.4.0"
    assert read_plugins_json(global_dir)["plugins"]["zendriver-tools"]["ref"] == "fix/#12"


def test_the_no_ref_error_names_the_url_as_typed(github, global_dir):
    """Baseline regression (review B4): a blob URL was reported as /tree/."""
    url = f"{REPO}/blob/nosuch/zendriver-tools"
    with pytest.raises(PluginError) as raised:
        install_plugin_from_github(url)
    assert url in str(raised.value)


def test_the_fake_archive_holds_each_plugin_at_its_commit(github):
    """Fixture check: the scripted tarball is what the install tests read."""
    import io
    import tarfile

    from tests.tools.fake_github import API

    body = github(f"{API}/tarball/{'d' * 40}").read()
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        names = tar.getnames()
        member = tar.extractfile("ayder-ayder-plugins-ddddddd/zendriver-tools/plugin.toml")
        assert member is not None
        assert 'version = "1.1.0"' in member.read().decode()
    assert "ayder-ayder-plugins-ddddddd/zendriver-tools/tests/test_defs.py" in names

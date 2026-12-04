"""GitHub URL parsing and plugin download: one archive of the resolved commit."""

from __future__ import annotations

import json
import os
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

from ayder_cli.log import get_logger

logger = get_logger("plugin")


@dataclass(frozen=True)
class GitHubPluginSource:
    """Parsed GitHub plugin source."""

    owner: str
    repo: str
    path: str  # empty string for repo root, or for a tree/blob URL
    # Everything after /tree/ or /blob/, decoded: a ref followed by the path.
    # Which segments are the ref is only known once GitHub resolves them.
    tree_tail: str = ""
    url: str = ""  # as given, for messages


@dataclass(frozen=True)
class ResolvedPlugin:
    """Where a download came from."""

    ref: str | None  # None for the repo's default branch
    path: str
    commit_sha: str


def parse_github_url(url: str) -> GitHubPluginSource:
    """Parse a GitHub URL into owner, repo, and subdirectory path.

    Algorithm: first two path segments after github.com are always
    owner/repo. Everything after is the subdirectory path, except in a
    /tree/... or /blob/... URL: there everything after ``tree``/``blob`` is
    kept whole as ``tree_tail`` (ref, then path) for ``download_plugin`` to
    resolve, since a ref may itself contain ``/``. Its segments are
    percent-decoded, so ``tree_tail`` holds real ref and path names.
    """
    parsed = urlparse(url)
    if not parsed.hostname or "github.com" not in parsed.hostname:
        raise ValueError(f"Not a GitHub URL: {url}")

    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(
            f"GitHub URL must include at least owner/repo: {url}"
        )

    owner = parts[0]
    repo = parts[1]
    rest = parts[2:]

    if len(rest) >= 2 and rest[0] in ("tree", "blob"):
        return GitHubPluginSource(
            owner=owner, repo=repo, path="",
            tree_tail="/".join(unquote(p) for p in rest[1:]), url=url,
        )

    path = "/".join(unquote(p) for p in rest)
    return GitHubPluginSource(owner=owner, repo=repo, path=path, url=url)


def _github_api_request(endpoint: str) -> dict | list:
    """Make an authenticated GitHub API request."""
    url = f"https://api.github.com{endpoint}"
    headers = {"Accept": "application/vnd.github.v3+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except HTTPError as e:
        if e.code == 404:
            raise FileNotFoundError(f"Plugin not found at {url}") from e
        if e.code == 403:
            raise PermissionError(
                "GitHub API rate limited. Set GITHUB_TOKEN for higher limits."
            ) from e
        raise


def _commit_sha(source: GitHubPluginSource, ref: str) -> str:
    """The commit ``ref`` (a branch, tag or commit) names."""
    from ayder_cli.tools.plugin_manager import PluginError

    commit_info = _github_api_request(
        # Every "/" encoded: a raw one lets GitHub route /commits/<a>/status
        # (and others) to a sub-resource of <a>.
        f"/repos/{source.owner}/{source.repo}/commits/{quote(ref, safe='')}"
    )
    if not isinstance(commit_info, dict):
        raise PluginError(
            f"Unexpected response type from GitHub API: {type(commit_info)}"
        )
    return commit_info["sha"]


def _resolve_tree_tail(source: GitHubPluginSource) -> ResolvedPlugin:
    """Split ``tree_tail`` into ref and path: the shortest prefix GitHub knows.

    GitHub answers 422 for a name that is no branch, tag or commit.
    """
    from ayder_cli.tools.plugin_manager import RefNotFoundError

    segments = source.tree_tail.split("/")
    for end in range(1, len(segments) + 1):
        ref = "/".join(segments[:end])
        try:
            sha = _commit_sha(source, ref)
        except HTTPError as e:
            if e.code != 422:
                raise
            continue
        return ResolvedPlugin(ref=ref, path="/".join(segments[end:]), commit_sha=sha)
    raise RefNotFoundError(
        f"No branch, tag or commit in {source.url or source.tree_tail} matches "
        f"a ref of {source.owner}/{source.repo}"
    )


def download_plugin(source: GitHubPluginSource, dest_dir: Path) -> ResolvedPlugin:
    """Download a plugin from GitHub to dest_dir, at a single commit.

    The ref is the one a tree/blob URL names, else the default branch.
    """
    from ayder_cli.tools.plugin_manager import PluginError

    if source.tree_tail:
        resolved = _resolve_tree_tail(source)
    else:
        repo_info = _github_api_request(f"/repos/{source.owner}/{source.repo}")
        if not isinstance(repo_info, dict):
            raise PluginError(
                f"Unexpected response type from GitHub API: {type(repo_info)}"
            )
        sha = _commit_sha(source, repo_info["default_branch"])
        resolved = ResolvedPlugin(ref=None, path=source.path, commit_sha=sha)
    commit_sha = resolved.commit_sha
    logger.info("Downloading '{}' at {}", source.repo, commit_sha[:7])

    _download_archive(source, commit_sha, resolved.path, dest_dir)

    return resolved


def _plugin_members(tar: tarfile.TarFile, path: str) -> list[tarfile.TarInfo]:
    """The archive's members under ``path``, renamed relative to it.

    GitHub's archive holds the commit under one top folder
    (``<owner>-<repo>-<sha7>/``); ``path`` is the plugin's folder below it,
    empty for a plugin at the repository root.
    """
    prefix = f"{path.strip('/')}/" if path.strip("/") else ""
    members = []
    for member in tar.getmembers():
        _, _, name = member.name.partition("/")
        if not name.startswith(prefix) or not name[len(prefix):].strip("/"):
            continue
        relative = name[len(prefix):]
        logger.trace("Extracting {}", relative)
        renamed = member.replace(name=relative, deep=False)
        if member.islnk():  # a hard link names another member of the archive
            _, _, target = member.linkname.partition("/")
            renamed = renamed.replace(linkname=target.removeprefix(prefix), deep=False)
        members.append(renamed)
    return members


def _download_archive(
    source: GitHubPluginSource,
    commit_sha: str,
    path: str,
    dest_dir: Path,
) -> None:
    """Download the archive of ``commit_sha`` and extract ``path`` into ``dest_dir``.

    One request, whatever the plugin's file count. Extraction uses tarfile's
    ``data`` filter: a member it refuses (a path or link out of the folder, an
    absolute path, a device) fails the install before anything is copied.
    """
    from ayder_cli.tools.plugin_manager import PluginError

    url = (
        f"https://api.github.com/repos/{source.owner}/{source.repo}"
        f"/tarball/{commit_sha}"
    )
    headers = {}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    with tempfile.TemporaryFile() as archive:
        try:
            # urllib follows GitHub's redirect to codeload.github.com
            with urlopen(Request(url, headers=headers), timeout=30) as resp:
                shutil.copyfileobj(resp, archive)
        except HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(f"Plugin not found at {url}") from e
            if e.code == 403:
                raise PermissionError(
                    "GitHub API rate limited. Set GITHUB_TOKEN for higher limits."
                ) from e
            raise
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            members = _plugin_members(tar, path)
            if not members:
                raise FileNotFoundError(
                    f"Plugin not found: no folder '{path}' in "
                    f"{source.owner}/{source.repo} at {commit_sha[:7]}"
                )
            dest_dir.mkdir(parents=True, exist_ok=True)
            try:
                tar.extractall(dest_dir, members=members, filter="data")
            except tarfile.FilterError as e:
                member = e.tarinfo.name if e.tarinfo is not None else "?"
                raise PluginError(
                    f"The plugin archive holds an unsafe member '{member}': {e}"
                ) from e

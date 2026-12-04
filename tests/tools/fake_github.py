"""A scripted GitHub for plugin installs: the REST API and the files it links.

It stands in for ``urlopen`` as ``ayder_cli.tools.plugin_github`` imports it,
and answers the way github.com did when probed on 2026-12-04:
``/commits/<x>`` gives 200 for a branch, tag or commit (a branch name's ``/``
raw or as ``%2F``) and 422 for anything else; a missing path is a 404.

Every commit holds the plugins in ``PLUGINS``; the version in each plugin's
``plugin.toml`` says which commit it came from. ``/tarball/<sha>`` answers a
gzipped tar of the commit under ``ayder-ayder-plugins-<sha7>/``, as GitHub's
archive does once its redirect to codeload is followed; each plugin there
also holds tests and caches, which an install leaves out.
"""

from __future__ import annotations

import io
import json
import tarfile
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request

OWNER_REPO = "ayder/ayder-plugins"
API = f"https://api.github.com/repos/{OWNER_REPO}"
RAW = "https://raw.test"

SHA40 = "0123456789abcdef0123456789abcdef01234567"
REFS = {  # ref -> commit sha
    "main": "a" * 40,
    "dev": "d" * 40,
    "feat/zdt-1.2-p4-tabs": "f" * 40,
    "v1.2.0": "e" * 40,
    "feat/status": "5" * 40,  # a last segment GitHub routes as a sub-resource
    "fix/#12": "c" * 40,  # a ref that needs percent-encoding
    "browser-tools-v1.2.0": "b1" * 20,  # a per-plugin release tag (R4)
    "v1.3.0": "13" * 20,  # a repo-wide tag whose plugin.toml says 1.3.0
    "v9.0.0": "90" * 20,  # a repo-wide tag whose plugin.toml says 1.1.2
    SHA40: SHA40,
}
VERSIONS = {  # commit sha -> the version every plugin has there
    "a" * 40: "1.0.0",
    "d" * 40: "1.1.0",
    "f" * 40: "1.2.0",
    "e" * 40: "1.1.5",
    "5" * 40: "1.3.0",
    "c" * 40: "1.4.0",
    "b1" * 20: "1.2.0",
    "13" * 20: "1.3.0",
    "90" * 20: "1.1.2",
    SHA40: "0.9.0",
}
# /commits/<ref>/<one of these>, with a raw "/", is a sub-resource of <ref>
# (probed by ayder-cli-reviewer 2026-12-04 on octocat/Hello-World): status
# answers 404 for an unknown ref, the others 422.
SUB_RESOURCES = ("status", "comments", "pulls", "check-runs")
PLUGINS = ("zendriver-tools", "browser-tools")
DEFAULT_BRANCH = "main"


def _error(url: str, code: int) -> HTTPError:
    return HTTPError(url, code, "scripted", {}, None)  # type: ignore[arg-type]


# Files every plugin holds in the archive besides plugin.toml.
ARCHIVE_FILES = {
    "defs.py": b"TOOL_DEFINITIONS = ()\n",
    "pytest.ini": b"[pytest]\n",
    "tests/test_defs.py": b"def test_nothing():\n    pass\n",
    "__pycache__/defs.cpython-312.pyc": b"\x00pyc",
}


def plugin_toml(name: str, version: str) -> str:
    return (
        f'[plugin]\nname = "{name}"\nversion = "{version}"\napi_version = 1\n'
        'description = "scripted"\nauthor = "test"\n\n'
        '[tools]\ndefinitions = "defs.py"\n'
    )


class FakeGitHub:
    """Callable like ``urlopen``; records every URL it is asked for."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        # Extra archive members, appended after the plugins: (TarInfo, data).
        self.extra_members: list[tuple[tarfile.TarInfo, bytes]] = []

    def __call__(self, request, timeout=None):
        url = request.full_url if isinstance(request, Request) else request
        self.urls.append(url)
        body = self._answer(url)
        return io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())

    def _sha(self, ref: str) -> str | None:
        """A ref's commit; a full commit sha names itself."""
        return ref if ref in VERSIONS else REFS.get(ref)

    def _answer(self, url: str):
        parsed = urlparse(url)
        if url.startswith(RAW):
            _, sha, name, filename = parsed.path.split("/")
            if filename == "plugin.toml":
                return plugin_toml(name, VERSIONS[sha]).encode()
            return b"TOOL_DEFINITIONS = ()\n"
        if url == API:
            return {"default_branch": DEFAULT_BRANCH}
        if url.startswith(f"{API}/tarball/"):
            sha = parsed.path.split("/tarball/", 1)[1]
            if sha not in VERSIONS:
                raise _error(url, 404)
            return self.archive(sha)
        if url.startswith(f"{API}/commits/"):
            raw_ref = parsed.path.split("/commits/", 1)[1]
            base, _, last = raw_ref.rpartition("/")
            if base and last in SUB_RESOURCES:
                sha = self._sha(unquote(base))
                if sha is None:
                    raise _error(url, 404 if last == "status" else 422)
                return {"state": "success"} if last == "status" else []
            sha = self._sha(unquote(raw_ref))
            if sha is None:
                raise _error(url, 422)
            return {"sha": sha}
        if url.startswith(f"{API}/contents/"):
            path = unquote(parsed.path.split("/contents/", 1)[1])
            ref = parse_qs(parsed.query).get("ref", [DEFAULT_BRANCH])[0]
            sha = self._sha(ref)
            if sha is None or path not in PLUGINS:
                raise _error(url, 404)
            return [
                {"name": f, "type": "file", "path": f"{path}/{f}",
                 "download_url": f"{RAW}/{sha}/{path}/{f}"}
                for f in ("plugin.toml", "defs.py")
            ]
        raise _error(url, 404)

    def archive(self, sha: str) -> bytes:
        """The gzipped tar GitHub serves for commit ``sha``."""
        top = f"ayder-ayder-plugins-{sha[:7]}"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in PLUGINS:
                files = {"plugin.toml": plugin_toml(name, VERSIONS[sha]).encode(),
                         **ARCHIVE_FILES}
                for path, data in files.items():
                    info = tarfile.TarInfo(f"{top}/{name}/{path}")
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            for info, data in self.extra_members:
                info.name = f"{top}/{info.name}"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

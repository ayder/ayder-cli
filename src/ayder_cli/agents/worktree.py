"""Git worktree helpers for agent isolation.

Pure subprocess wrappers around system `git`. The registry calls these OFF the
event loop via ``asyncio.to_thread``; they must stay synchronous and dependency
free (stdlib only).
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.log import get_logger

logger = get_logger("agent")

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GIT_TIMEOUT = 120


def slugify_branch(branch: str) -> str:
    """Last path segment of a branch, sanitized to ``[A-Za-z0-9._-]``.

    ``agent/add-auth`` -> ``add-auth``. Falls back to ``agent`` if empty.
    """
    last = branch.rstrip("/").split("/")[-1]
    slug = _SLUG_RE.sub("-", last).strip("-")
    return slug or "agent"


def worktree_root(ctx: ProjectContext) -> Path:
    """Keep both components inside the project even when scratch is allowed."""
    for parts in ((), ("worktrees",)):
        try:
            directory = ctx.harness_dir(*parts)
            if not directory.is_relative_to(ctx.root):
                raise PathOutsideSandboxError()
        except (PathOutsideSandboxError, RuntimeError, OSError) as exc:
            label = "/".join((".ayder", *parts))
            raise ValueError(f"{label}: outside project or inaccessible") from exc
    return directory


def is_git_repo(root: str) -> bool:
    """True iff ``root`` is inside a git work tree and git is on PATH."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _read(root: str, *args: str, optional: bool = False) -> str:
    """Read one Git value or a NUL-delimited listing, preserving path bytes."""
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, timeout=10,
    )
    if result.returncode:
        if optional:
            return ""
        raise ValueError(os.fsdecode(result.stderr).strip() or "git check failed")
    return os.fsdecode(result.stdout).removesuffix("\n")


def _commit(root: str, ref: str) -> str | None:
    return _read(
        root, "rev-parse", "--verify", "--quiet", "--end-of-options",
        f"{ref}^{{commit}}", optional=True,
    ) or None


def detect_base_branch(root: str) -> str:
    """Prefer the local default, then origin's default, main and current HEAD."""
    remote = _read(root, "symbolic-ref", "refs/remotes/origin/HEAD", optional=True)
    if remote.startswith("refs/remotes/origin/"):
        local = remote.removeprefix("refs/remotes/origin/")
        if branch_head(root, local):
            return local
        if _commit(root, remote):
            return remote
    if branch_head(root, "main"):
        return "main"
    return _read(root, "rev-parse", "--abbrev-ref", "HEAD", optional=True) or "HEAD"


@dataclass(frozen=True)
class BranchBinding:
    """A loop snapshot. Only the registry interprets the context identity."""

    root: str
    epoch: int
    identity: object | None
    branch: str | None
    revision: int = field(compare=False)


@dataclass(frozen=True)
class BranchCheck:
    binding: BranchBinding
    existing: bool
    base: str | None
    start: str | None
    checkouts: tuple[str, ...]


def check_branch(binding: BranchBinding, base: str | None) -> BranchCheck:
    """Probe in the handler thread. Admission still belongs to the event loop."""
    root, branch = binding.root, binding.branch
    if not branch:
        return BranchCheck(binding, False, None, None, ())
    if not is_git_repo(root):
        raise ValueError(f"Not a git repository: {root} (or git unavailable)")
    literal = _read(root, "check-ref-format", "--branch", branch, optional=True)
    if literal != branch:
        raise ValueError(f"Invalid branch name: {branch}")

    top = _read(root, "rev-parse", "--show-toplevel")
    listing = _read(root, "worktree", "list", "--porcelain", "-z")
    paths = []
    for record in listing.split("\0\0"):
        path, *fields = record.split("\0")
        if f"branch refs/heads/{branch}" in fields:
            path = path.removeprefix("worktree ")
            if path == top:
                raise ValueError(f"Branch {branch} is checked out in the project at {top}")
            paths.append(path)
    existing = branch_head(root, branch) is not None
    start = None
    # A join already has a pinned commit or requires the local ref on resume.
    if not existing and binding.identity is None:
        if not base:
            base = detect_base_branch(root)
            start = branch_head(root, base)
        start = start or _commit(root, base)
    return BranchCheck(binding, existing, base, start, tuple(paths))


def _identity(path: Path) -> tuple[int, int, int | None]:
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", None)


def _common(root: str) -> Path:
    return Path(_read(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


@dataclass(frozen=True)
class Removal:
    error: str | None
    uncommitted: int | None = None


@dataclass(frozen=True)
class Checkout:
    """A session-owned linked checkout. Never serialized or inferred from a branch."""

    root: str
    relative: str
    branch: str
    admin: Path
    common: Path
    identities: tuple[tuple[int, int, int | None], ...]

    @property
    def path(self) -> str:
        return os.path.join(self.root, self.relative)

    def verify(self) -> None:
        """Require the original directory and registration on the expected branch."""
        path = Path(self.path)
        expected = f"{self.relative} (expected branch {self.branch})"
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"{expected}: linked or redirected path")
        if not path.exists():
            raise ValueError(f"{expected}: missing directory")
        link = path / ".git"
        if (not path.is_dir() or not link.is_file() or link.is_symlink()
                or not self.admin.is_dir() or self.admin.is_symlink()
                or self.identities != tuple(map(_identity, (path, link, self.admin)))):
            raise ValueError(f"{expected}: replaced directory or Git registration")
        if (_common(self.root) != self.common or _common(self.path) != self.common
                or Path(_read(self.path, "rev-parse", "--absolute-git-dir")) != self.admin
                or _read(self.path, "rev-parse", "--show-toplevel") != self.path):
            raise ValueError(f"{expected}: changed repository or admin directory")
        head = _read(self.path, "symbolic-ref", "-q", "HEAD", optional=True)
        if head != f"refs/heads/{self.branch}":
            raise ValueError(f"{expected}: found {head or 'detached HEAD'}")
        listing = _read(self.root, "worktree", "list", "--porcelain", "-z")
        if not any(
            record.startswith(f"worktree {self.path}\0")
            and f"branch {head}" in record.split("\0")
            for record in listing.split("\0\0")
        ):
            raise ValueError(f"{expected}: no matching Git worktree registration")

    def problem(self) -> str | None:
        """Why nothing can work here now, or None. Nothing is made again."""
        try:
            self.verify()
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return str(exc)
        if not branch_head(self.root, self.branch):
            return f"branch not found: {self.branch}"
        return None

    def remove(self, *, inspect: bool = False) -> Removal:
        """Count losses at last release, and report them only on success."""
        count = None
        try:
            self.verify()
            if inspect:
                count = len(changed_files(self))
                self.verify()
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return Removal(f"Cannot remove {self.relative}: {exc}")
        error = remove_worktree(self.root, self.path)
        return Removal(error, None if error else count)


@dataclass(frozen=True)
class Measurement:
    commits: int | None
    files: tuple[str, ...] | None
    error: str | None = None


def changed_files(checkout: Checkout) -> tuple[str, ...]:
    """Read individual paths. Porcelain -z emits a rename destination first."""
    output = _read(
        checkout.path, "status", "--porcelain=v1", "-z",
        "--untracked-files=all", "--renames",
    )
    records = iter(output.split("\0"))
    paths = set()
    for entry in records:
        if not entry:
            break
        if len(entry) < 4 or entry[2] != " ":
            raise ValueError("Malformed git status record")
        paths.add(entry[3:])
        if any(code in "RC" for code in entry[:2]) and not next(records, None):
            raise ValueError("Missing git status rename source")
    return tuple(sorted(paths))


def measure(checkout: Checkout, before: str | None) -> Measurement:
    """Measure the assigned branch and its files together, after the last tool."""
    try:
        checkout.verify()
        after = _read(
            checkout.root, "show-ref", "--verify", "--hash",
            f"refs/heads/{checkout.branch}",
        )
        if not before:
            raise ValueError(f"Missing starting commit for {checkout.branch}")
        count = _read(checkout.root, "rev-list", "--count", f"{before}..{after}")
        return Measurement(int(count), changed_files(checkout))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return Measurement(None, None, f"Cannot measure {checkout.relative}: {exc}")


def add_worktree(
    repo_root: str, worktree_path: str, branch: str, base: str | None,
) -> Checkout:
    """Create from the admitted commit, or check out an existing local branch."""
    if base is None and not branch_head(repo_root, branch):
        raise RuntimeError(f"branch not found: {branch}")
    # Recheck after queueing. Git would accept an occupied empty directory.
    directory = worktree_root(ProjectContext(repo_root))
    if Path(worktree_path).parent != directory or os.path.lexists(worktree_path):
        raise RuntimeError(f"Worktree destination unavailable: {worktree_path}")
    common = _common(repo_root)
    directory.mkdir(parents=True, exist_ok=True)
    args = ["-b", branch, worktree_path, base] if base else [worktree_path, branch]
    result = subprocess.run(
        ["git", "worktree", "add", "--no-guess-remote", *args],
        cwd=repo_root, capture_output=True, text=True, timeout=_GIT_TIMEOUT,
    )
    if result.returncode:
        raise RuntimeError(f"git worktree add failed for '{branch}': {result.stderr.strip()}")
    path = Path(worktree_path)
    admin = Path(_read(worktree_path, "rev-parse", "--absolute-git-dir"))
    checkout = Checkout(
        repo_root, str(path.relative_to(repo_root)), branch, admin, common,
        tuple(map(_identity, (path, path / ".git", admin))),
    )
    checkout.verify()
    return checkout


def remove_worktree(repo_root: str, worktree_path: str) -> str | None:
    """Remove one verified checkout. A single force respects worktree locks."""
    try:
        result = subprocess.run(
            ["git", "worktree", "remove", "--force", worktree_path],
            cwd=repo_root, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.opt(exception=True).warning(
            "worktree remove/prune failed for {}", worktree_path
        )
        return f"Cannot remove {worktree_path}: {exc}"
    if result.returncode:
        return f"Cannot remove {worktree_path}: {os.fsdecode(result.stderr).strip()}"
    return None


def branch_head(repo_root: str, branch: str) -> str | None:
    """Return the commit sha at the tip of ``branch``, or None if it cannot be
    resolved. Used to detect whether an agent actually committed (head moved)."""
    try:
        return _read(
            repo_root, "show-ref", "--verify", "--hash", f"refs/heads/{branch}",
            optional=True,
        ) or None
    except (OSError, subprocess.SubprocessError):
        return None

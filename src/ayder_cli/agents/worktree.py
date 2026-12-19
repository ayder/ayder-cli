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


def add_worktree(
    repo_root: str, worktree_path: str, branch: str, base: str | None,
) -> None:
    """Create from the admitted commit, or check out an existing local branch."""
    if base is None and not branch_head(repo_root, branch):
        raise RuntimeError(f"branch not found: {branch}")
    # Recheck after queueing. Git would accept an occupied empty directory.
    directory = worktree_root(ProjectContext(repo_root))
    if Path(worktree_path).parent != directory or os.path.lexists(worktree_path):
        raise RuntimeError(f"Worktree destination unavailable: {worktree_path}")
    directory.mkdir(parents=True, exist_ok=True)
    args = ["-b", branch, worktree_path, base] if base else [worktree_path, branch]
    result = subprocess.run(
        ["git", "worktree", "add", "--no-guess-remote", *args],
        cwd=repo_root, capture_output=True, text=True, timeout=_GIT_TIMEOUT,
    )
    if result.returncode:
        raise RuntimeError(f"git worktree add failed for '{branch}': {result.stderr.strip()}")


def remove_worktree(repo_root: str, worktree_path: str) -> None:
    """Force-remove a worktree and prune admin files. Best-effort: logs, never raises."""
    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", worktree_path],
            cwd=repo_root, capture_output=True, text=True, timeout=60,
        )
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=repo_root, capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        logger.opt(exception=True).warning(
            "worktree remove/prune failed for {}", worktree_path
        )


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

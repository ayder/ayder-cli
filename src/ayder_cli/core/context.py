import getpass
import hashlib
import os
import secrets
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


def _default_scratch_base() -> Path:
    """``/tmp/ayder-<uid>``: where models already look for temporary space."""
    if hasattr(os, "getuid"):
        return Path("/tmp") / f"ayder-{os.getuid()}"
    return Path(tempfile.gettempdir()) / f"ayder-{getpass.getuser()}"


# Per-user parent of every session scratch directory; tests point it elsewhere.
SCRATCH_BASE = _default_scratch_base()


def _owned_private_dir(path: Path) -> bool:
    """True when ``path`` itself (not a symlink) is a directory this user owns."""
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        return False
    return not hasattr(os, "getuid") or st.st_uid == os.getuid()


def _project_scratch_folder(project_root: Path | str) -> Path:
    """``SCRATCH_BASE/<project>-<hash>``: the parent of one project's session directories."""
    root = Path(project_root).resolve()
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    return SCRATCH_BASE / f"{root.name}-{digest}"


def new_scratch_dir(
    project_root: Path | str, parent: Path | None = None, label: str = "agent"
) -> Path | None:
    """Create a private (0700) scratch directory and return it.

    Without ``parent`` it is a session directory,
    ``SCRATCH_BASE/<project>-<hash>/<YYYYmmdd-HHMMSS>-<hex>``; with ``parent``
    it is ``<parent>/<label>-<hex>``. Returns None when the per-user base is a
    symlink, belongs to someone else, or cannot be created: the session then
    runs without one and the sandbox stays the project root.
    """
    try:
        if parent is None:
            SCRATCH_BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not _owned_private_dir(SCRATCH_BASE):
                return None
            os.chmod(SCRATCH_BASE, 0o700)
            folder = _project_scratch_folder(project_root)
            folder.mkdir(mode=0o700, exist_ok=True)
            name = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        else:
            folder = Path(parent)
            name = f"{label}-{secrets.token_hex(3)}"
        path = folder / name
        path.mkdir(mode=0o700)
        return path
    except OSError:
        return None


def reusable_scratch_dir(project_root: Path | str, candidate: Path | str | None) -> Path | None:
    """The scratch directory a saved session used, if a resumed session may take it back.

    ``candidate`` comes from a session file, so it is trusted only when it is a
    session directory ``new_scratch_dir`` would have made for this project: a
    real directory (not a symlink) this user owns, directly inside
    ``SCRATCH_BASE/<project>-<hash>``. Anything else, including a directory that
    is gone, returns None and the session gets a new one.
    """
    if not candidate:
        return None
    path = Path(candidate)
    folder = _project_scratch_folder(project_root)
    try:
        if not (
            _owned_private_dir(SCRATCH_BASE)
            and _owned_private_dir(folder)
            and _owned_private_dir(path)
        ):
            return None
        if path.resolve().parent != folder.resolve():
            return None
    except OSError:
        return None
    return path


class PathOutsideSandboxError(ValueError):
    """A path resolves outside the project root, scratch dir, or a confined directory."""


@dataclass
class AddedDirectories:
    """Shared by the TUI and its worktrees. Only the TUI replaces the tuple."""

    paths: tuple[Path, ...] = ()


class ProjectContext:
    """Handles path validation and translation between relative and absolute paths.

    Provides sandboxing to prevent path traversal attacks while correctly handling
    macOS ~ paths.
    """

    def __init__(
        self,
        root_dir: str = ".",
        scratch_dir: Path | str | None = None,
        *,
        added_directories: AddedDirectories | None = None,
    ):
        """Initialize ProjectContext with a root directory.

        Args:
            root_dir: Root directory path (defaults to current directory)
            scratch_dir: The session scratch directory, a second root the file
                tools may use (see ``new_scratch_dir``); None for no scratch.
            added_directories: The live TUI grants, shared across agent runs.
        """
        expanded_root = os.path.expanduser(root_dir)
        self.root = Path(expanded_root).resolve()
        self.scratch_dir = Path(scratch_dir).resolve() if scratch_dir is not None else None
        self.added_directories = added_directories

    @property
    def added_paths(self) -> tuple[Path, ...] | None:
        """Snapshot for a prompt or path check. One-shot runs have no /addir."""
        return self.added_directories.paths if self.added_directories is not None else None

    def resolve_path(self, file_path: str) -> Path:
        """Resolve against this working directory without granting access."""
        return (self.root / os.path.expanduser(str(file_path).strip())).resolve()

    def contains(self, target: Path, *, allow_added: bool = True) -> bool:
        """Check a resolved path against this context's allowed roots."""
        if target.is_relative_to(self.root):
            return True
        if self.scratch_dir is not None and target.is_relative_to(self.scratch_dir):
            return True
        return allow_added and any(
            target.is_relative_to(path) for path in self.added_paths or ()
        )

    def validate_path(self, file_path: str, *, allow_added: bool = True) -> Path:
        """Resolve a file tool path, restricting implicit stores to project and scratch."""
        target_path = self.resolve_path(file_path)
        if not self.contains(target_path, allow_added=allow_added):
            message = f"Security Alert: Path '{target_path}' is outside project root '{self.root}'"
            if self.scratch_dir is not None:
                message += f" and scratch directory '{self.scratch_dir}'"
            if allow_added and self.added_directories is not None:
                message += ". Ask the user to add the directory with /addir <directory>."
            raise PathOutsideSandboxError(message)

        return target_path

    def harness_dir(self, *parts: str) -> Path:
        """Resolve project metadata within the project or scratch, excluding grants."""
        return self.validate_path(str(Path(".ayder", *parts)), allow_added=False)

    @staticmethod
    def within(directory: Path, path: Path | str) -> Path:
        """Return ``path`` unchanged if it resolves inside ``directory``.

        The resolved form is only checked, never returned, so names and
        relative paths stay stable when an in-directory symlink is followed.
        ``os.path.realpath`` is used rather than ``Path.resolve``, which also
        stats the final target. Resolving still lstats and reads links along
        the path, including outside components; what it never does is read or
        follow-stat the target's content, so a refused entry stays unread.

        Raises:
            PathOutsideSandboxError: If ``path`` resolves outside ``directory``.
        """
        resolved = Path(os.path.realpath(path))
        if not resolved.is_relative_to(Path(os.path.realpath(directory))):
            raise PathOutsideSandboxError(
                f"Security Alert: Path '{resolved}' is outside '{directory}'"
            )
        return Path(path)

    def to_relative(self, absolute_path: Path) -> str:
        """Convert an absolute path to relative path for LLM output.

        Args:
            absolute_path: Absolute Path object

        Returns:
            Relative path as string, or absolute path string if conversion fails
        """
        try:
            return str(absolute_path.relative_to(self.root))
        except ValueError:
            return str(absolute_path)

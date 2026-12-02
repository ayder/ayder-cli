"""
Codebase search tools for ayder-cli.

search_codebase searches in-process with the `regex` module: no ripgrep or
grep binary is needed, and every machine gives the same answer.
"""

import os
import stat
import subprocess
import time
from pathlib import Path

import regex

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.result import ToolSuccess, ToolError
from ayder_cli.log import get_logger

logger = get_logger("tool")

# Build folders never searched, at any depth, whatever the include flags.
# node_modules is listed because outside a git repo no .gitignore covers it.
_EXCLUDE_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "node_modules",
        "dist",
        "build",
        "htmlcov",
    }
)
_EXCLUDE_DIR_SUFFIXES = (".egg-info",)
_EXCLUDE_SUFFIXES = (".pyc",)

_SEARCH_TIMEOUT_S = 60
# Above this size a file is read line by line, without the whole-file
# precheck, so a huge file can't exhaust memory. Results are the same.
_LARGE_FILE_BYTES = 8 * 1024 * 1024
# A NUL byte in the first block marks a file as binary.
_BINARY_SNIFF_BYTES = 8192
# Pattern text that can make the whole-file MULTILINE precheck miss a line
# the per-line match would find (D6): the precheck is skipped for them.
_PRECHECK_BYPASS = ("\\A", "\\Z", "\\n", "(?!", "(?<!", "(?-")

_TRUNCATION_HINT = (
    "Use output_format='count' for per-file totals, "
    "or narrow the search with file_pattern."
)


class _SearchTimeout(Exception):
    """The search ran past its deadline."""


def search_codebase(
    project_ctx: ProjectContext,
    pattern: str,
    file_pattern: str | None = None,
    case_sensitive: bool = True,
    context_lines: int = 0,
    max_results: int = 50,
    directory: str = ".",
    output_format: str = "full",
    include_hidden: bool = False,
    include_ignored: bool = False,
    literal: bool = False,
    max_line_chars: int = 0,
    offset: int = 0,
) -> str:
    """
    Search for a regex across the codebase.
    Returns matching lines with file paths and line numbers.
    The 'directory' scope may be a directory or a single file.
    Supports output_format: 'full' (default), 'files_only', 'count', 'locations'.
    """
    try:
        if offset < 0:
            raise ValueError("offset must be 0 or more")
        abs_target = project_ctx.validate_path(directory)

        if abs_target.is_file():
            target_is_file = True
        elif abs_target.is_dir():
            target_is_file = False
        else:
            rel_path = project_ctx.to_relative(abs_target)
            return ToolError(
                f"Error: '{rel_path}' does not exist. Pass an existing directory "
                f"or file path in 'directory' (e.g. directory='src/core.py' to "
                f"search one file), or scope with file_pattern.",
                "validation",
            )

        return _search_python(
            pattern,
            file_pattern,
            case_sensitive,
            context_lines,
            max_results,
            abs_target,
            project_ctx,
            output_format,
            target_is_file=target_is_file,
            timeout_s=_SEARCH_TIMEOUT_S,
            include_hidden=include_hidden,
            include_ignored=include_ignored,
            literal=literal,
            max_line_chars=max_line_chars,
            offset=offset,
        )
    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Exception as e:  # noqa: BLE001 - tool boundary: model-supplied search arguments must fail as a ToolError, never as a crash
        return ToolError(f"Error during search: {str(e)}", "execution")


def _search_python(
    pattern,
    file_pattern,
    case_sensitive,
    context_lines,
    max_results,
    abs_target,
    project_ctx,
    output_format="full",
    target_is_file=False,
    timeout_s=_SEARCH_TIMEOUT_S,
    large_file_bytes=_LARGE_FILE_BYTES,
    include_hidden=False,
    include_ignored=False,
    literal=False,
    max_line_chars=0,
    offset=0,
):
    """Search files under abs_target and render the result.

    Hidden and gitignored files below the target are skipped unless the
    include flags say otherwise; the target itself is always searched.
    """
    deadline = time.monotonic() + timeout_s
    flags = 0 if case_sensitive else regex.IGNORECASE
    source = regex.escape(pattern) if literal else pattern
    try:
        line_rx = regex.compile(source, flags)
    except regex.error as e:
        return ToolError(f"Error: invalid regex '{pattern}': {e}", "validation")
    precheck_rx = None
    if not any(token in source for token in _PRECHECK_BYPASS):
        precheck_rx = regex.compile(source, flags | regex.MULTILINE)
    glob = _FileGlob(file_pattern) if file_pattern else None

    context = context_lines if output_format == "full" else 0

    try:
        listed = None
        if not target_is_file and not include_ignored:
            listed = _git_listed(abs_target, deadline)
        skipped = {"hidden": False, "ignored": False}
        found = []
        for path in _candidate_files(
            abs_target, target_is_file, include_hidden, skipped
        ):
            if listed is not None and path not in listed:
                skipped["ignored"] = True
                continue
            if time.monotonic() > deadline:
                raise _SearchTimeout()
            rel = _rel_for_glob(path, project_ctx, abs_target)
            if glob is not None and not target_is_file and not glob.matches(rel):
                continue
            lines = _read_lines(path, precheck_rx, large_file_bytes, deadline)
            if lines is None:
                continue
            hits = [
                i
                for i, line in enumerate(lines)
                if line_rx.search(line, timeout=_remaining(deadline))
            ]
            if not hits:
                continue
            found.append((_to_rel(str(path), project_ctx), str(path), lines, hits))
    except (_SearchTimeout, TimeoutError):
        return ToolError(
            f"Error: Search timed out after {timeout_s} seconds.", "execution"
        )

    if not found:
        if skipped["hidden"] and listed is not None:
            # Hidden folders are pruned before the gitignore check, so ignored
            # files inside them were never counted: name both filters.
            skipped["ignored"] = True
        return ToolSuccess(_no_matches_message(pattern, _skipped_note(skipped)))

    found.sort(key=lambda item: item[0])

    if output_format == "files_only":
        return ToolSuccess(_render_files_only([rel for rel, *_ in found], pattern))
    if output_format == "count":
        return ToolSuccess(
            _render_count([(rel, len(hits)) for rel, _, _, hits in found], pattern)
        )

    # The page: matches offset+1 .. offset+max_results, in path then line order.
    total = sum(len(hits) for *_, hits in found)
    if offset >= total:
        return ToolSuccess(_out_of_range_message(pattern, total, offset))
    page = []
    index = 0
    files_after = 0
    for _, path, lines, hits in found:
        if index >= offset + max_results:
            files_after += 1
        chosen = [
            hit
            for k, hit in enumerate(hits)
            if offset <= index + k < offset + max_results
        ]
        index += len(hits)
        if chosen:
            page.append((path, lines, chosen))
    files = [(path, _entries(lines, chosen, context)) for path, lines, chosen in page]
    if max_line_chars > 0 and output_format == "full":
        try:
            files = [
                (path, [_cut(e, line_rx, max_line_chars, deadline) for e in entries])
                for path, entries in files
            ]
        except (_SearchTimeout, TimeoutError):
            return ToolError(
                f"Error: Search timed out after {timeout_s} seconds.", "execution"
            )
    if output_format == "locations":
        return ToolSuccess(
            _render_locations(
                files, pattern, total, offset, len(found), files_after, project_ctx
            )
        )
    return ToolSuccess(
        _render_full(files, pattern, total, offset, files_after, project_ctx)
    )


def _candidate_files(abs_target, target_is_file, include_hidden, skipped):
    """Regular files to search, in sorted walk order.

    Symlinks and non-regular entries (FIFOs, sockets, devices) are skipped:
    a symlink may lead outside the sandbox, and reading a FIFO blocks.
    Hidden names below the target are skipped unless include_hidden, and
    skipped["hidden"] records that one was.
    """
    if target_is_file:
        yield abs_target
        return
    for dirpath, dirnames, filenames in os.walk(abs_target, followlinks=False):
        kept = []
        for d in dirnames:
            if d in _EXCLUDE_DIRS or d.endswith(_EXCLUDE_DIR_SUFFIXES):
                continue
            if not include_hidden and d.startswith("."):
                skipped["hidden"] = True
                continue
            kept.append(d)
        dirnames[:] = sorted(kept)
        for name in sorted(filenames):
            if name.endswith(_EXCLUDE_SUFFIXES):
                continue
            if not include_hidden and name.startswith("."):
                skipped["hidden"] = True
                continue
            path = Path(dirpath) / name
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode):
                yield path


def _git_listed(abs_target, deadline):
    """The files under abs_target that .gitignore does not exclude.

    None means gitignore does not apply: git is missing, the target is not in
    a work tree, or the target itself is ignored (an explicit target is
    searched whole, as rg does). Submodule contents are not listed by git.
    """
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=abs_target,
            capture_output=True,
            env=env,
            timeout=_remaining(deadline),
        )

    try:
        if git("check-ignore", "-q", ".").returncode != 1:
            return None
        proc = git("ls-files", "-co", "--exclude-standard", "-z")
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    names = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return {abs_target / name for name in names if name}


def _remaining(deadline):
    """Seconds left before the deadline; raises once it has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise _SearchTimeout()
    return left


def _read_lines(path, precheck_rx, large_file_bytes, deadline):
    """The file's lines, or None for a binary, unreadable or non-matching file.

    Lines split on '\\n' only, with a trailing '\\r' dropped, so line numbers
    match rg and editors.
    """
    try:
        size = path.stat().st_size
        if size > large_file_bytes:
            return _read_lines_streamed(path)
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:_BINARY_SNIFF_BYTES]:
        return None
    text = data.decode("utf-8", errors="replace")
    if precheck_rx is not None and not precheck_rx.search(
        text, timeout=_remaining(deadline)
    ):
        return None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _read_lines_streamed(path):
    """Line-by-line read for large files: memory stays bounded by the longest line."""
    with open(path, "rb") as handle:
        if b"\x00" in handle.read(_BINARY_SNIFF_BYTES):
            return None
        handle.seek(0)
        lines = []
        for raw in handle:
            line = raw.decode("utf-8", errors="replace")
            if line.endswith("\n"):
                line = line[:-1]
            if line.endswith("\r"):
                line = line[:-1]
            lines.append(line)
        return lines


def _entries(lines, hits, context):
    """[(line_no, kind, text)] for the hits plus their context lines.

    kind is 'match', 'context' or 'separator'; a separator marks a gap
    between two context groups, as rg's '--' did.
    """
    if context <= 0:
        return [(str(i + 1), "match", lines[i]) for i in hits]
    hit_set = set(hits)
    wanted = sorted(
        {
            j
            for i in hits
            for j in range(max(0, i - context), min(len(lines), i + context + 1))
        }
    )
    entries = []
    previous = None
    for j in wanted:
        if previous is not None and j != previous + 1:
            entries.append((None, "separator", ""))
        kind = "match" if j in hit_set else "context"
        entries.append((str(j + 1), kind, lines[j]))
        previous = j
    return entries


def _cut(entry, line_rx, width, deadline):
    """Cut a long line to `width` characters, marking each cut side.

    A match line keeps a window centred on its first match, widened to show
    the whole match; a context line keeps its start.
    """
    line_no, kind, text = entry
    if len(text) <= width:
        return entry
    start = 0
    span = width
    if kind == "match":
        found = line_rx.search(text, timeout=_remaining(deadline))
        if found is not None:
            match_start, match_end = found.span()
            span = max(width, match_end - match_start)
            centred = match_start - (span - (match_end - match_start)) // 2
            start = max(0, min(centred, len(text) - span))
    end = start + span
    shown = text[start:end]
    if start > 0:
        shown = f"… [+{start} chars] {shown}"
    if end < len(text):
        shown = f"{shown} … [+{len(text) - end} chars]"
    return (line_no, kind, shown)


def _rel_for_glob(path, project_ctx, abs_target):
    """The posix path a file_pattern is matched against."""
    try:
        return Path(path).relative_to(project_ctx.root).as_posix()
    except ValueError:
        return Path(path).relative_to(abs_target).as_posix()


class _FileGlob:
    """A file_pattern: a name glob without '/', a path glob with one.

    A name glob matches the file name in any directory. A path glob matches
    the whole project-relative path ('src/core.py' is that one file, not
    'lib/src/core.py'). A leading '!' negates. Supports *, ?, **, [...] and
    {a,b}.
    """

    def __init__(self, glob):
        self.negate = glob.startswith("!")
        if self.negate:
            glob = glob[1:]
        self.by_name = "/" not in glob
        self.rx = regex.compile(f"^{_glob_to_regex(glob.lstrip('/'))}$")

    def matches(self, rel_path):
        subject = rel_path.rsplit("/", 1)[-1] if self.by_name else rel_path
        return bool(self.rx.match(subject)) != self.negate


def _glob_to_regex(glob):
    """Translate a glob to regex source: '*' and '?' stay inside one segment."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]*/)*")
            i += 3
            continue
        if glob.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        char = glob[i]
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = glob.find("]", i + 2)
            if end == -1:
                out.append(regex.escape(char))
            else:
                body = glob[i + 1 : end].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = end + 1
                continue
        elif char == "{":
            end = glob.find("}", i)
            if end == -1:
                out.append(regex.escape(char))
            else:
                options = glob[i + 1 : end].split(",")
                out.append("(?:" + "|".join(_glob_to_regex(o) for o in options) + ")")
                i = end + 1
                continue
        else:
            out.append(regex.escape(char))
        i += 1
    return "".join(out)


def _range_text(total, offset, shown):
    """Header suffix and truncation notice for a page of `shown` matches."""
    last = offset + shown
    if offset == 0 and last >= total:
        return "", None
    if offset == 0:
        suffix = f" (showing first {shown})"
        shown_range = f"first {shown}"
    else:
        suffix = f" (showing {offset + 1}–{last})"
        shown_range = f"{offset + 1}–{last}"
    if last < total:
        notice = (
            f"[Results truncated: showing {shown_range} of {total} matches; "
            f"next offset={last}. {_TRUNCATION_HINT}]"
        )
    else:
        notice = f"[Last page: showing {shown_range} of {total} matches.]"
    return suffix, notice


def _files_after_text(files_after):
    """How many files with matches come after this page, if any."""
    if not files_after:
        return None
    noun = "file" if files_after == 1 else "files"
    return f"{files_after} more {noun} with matches not shown."


def _render_full(files, pattern, total, offset, files_after, project_ctx):
    """Render a page of results as headed blocks of matching lines."""
    shown = sum(1 for _, entries in files for e in entries if e[1] == "match")
    suffix, notice = _range_text(total, offset, shown)

    formatted = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    formatted.append(f"Matches found: {total}{suffix}")
    formatted.append("")

    for file_path, entries in files:
        rel_file = _to_rel(file_path, project_ctx)
        formatted.append(f"FILE: {rel_file}")
        for line_no, kind, text in entries:
            if kind == "match":
                formatted.append(f"Line {line_no}: {text}")
            elif kind == "separator":
                formatted.append("  --")
            elif line_no is not None:
                formatted.append(f"  {line_no}- {text}")
            else:
                formatted.append(f"  {text}")
        formatted.append("")

    if files_after:
        formatted.append(_files_after_text(files_after))
    if notice:
        formatted.append(notice)
    formatted.append("\n=== END SEARCH RESULTS ===")
    return "\n".join(formatted)


def _render_locations(
    files, pattern, total, offset, file_count, files_after, project_ctx
):
    """Render a page of results as 'file: line, line, ...' — where without what."""
    shown = sum(1 for _, entries in files for e in entries if e[1] == "match")
    _, notice = _range_text(total, offset, shown)

    formatted = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    formatted.append(f"Matches found: {total} in {file_count} file(s)")
    formatted.append("")

    for file_path, entries in files:
        line_numbers = [line_no for line_no, kind, _ in entries if kind == "match"]
        if line_numbers:
            rel_file = _to_rel(file_path, project_ctx)
            formatted.append(f"{rel_file}: {', '.join(line_numbers)}")

    if files_after or notice:
        formatted.append("")
    if files_after:
        formatted.append(_files_after_text(files_after))
    if notice:
        formatted.append(notice)
    formatted.append("\n=== END SEARCH RESULTS ===")
    return "\n".join(formatted)


def _skipped_note(skipped):
    """A 'Not searched' line naming the filters that left files out, if any."""
    parts = []
    if skipped["hidden"]:
        parts.append("hidden paths (include_hidden=true)")
    if skipped["ignored"]:
        parts.append("gitignored files (include_ignored=true)")
    return [f"Not searched: {', '.join(parts)}."] if parts else []


def _no_matches_message(pattern, hints=()):
    parts = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    parts.append("No matches found.")
    parts.extend(hints)
    parts.append("=== END SEARCH RESULTS ===")
    return "\n".join(parts)


def _out_of_range_message(pattern, total, offset):
    parts = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    parts.append(f"No matches in range ({total} total): offset={offset}.")
    parts.append("=== END SEARCH RESULTS ===")
    return "\n".join(parts)


def _render_files_only(rel_files, pattern):
    """The files with matches, one per line."""
    formatted = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    formatted.append(f"Files with matches: {len(rel_files)}\n")
    formatted.extend(rel_files)
    formatted.append("\n=== END SEARCH RESULTS ===")
    return "\n".join(formatted)


def _render_count(counts, pattern):
    """Matching-line counts per file; files without matches are left out."""
    formatted = ["=== SEARCH RESULTS ===", f'Pattern: "{pattern}"']
    formatted.append(f"Total matches: {sum(count for _, count in counts)}\n")
    formatted.extend(f"{rel}: {count}" for rel, count in counts)
    formatted.append("\n=== END SEARCH RESULTS ===")
    return "\n".join(formatted)


def _to_rel(path_str, project_ctx):
    """Best-effort conversion to a project-relative path for display."""
    try:
        return project_ctx.to_relative(Path(path_str))
    except (ValueError, TypeError) as e:
        logger.debug("Failed to convert path to relative: {}", type(e).__name__)
        return str(path_str)

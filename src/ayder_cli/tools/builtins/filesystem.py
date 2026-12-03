"""
Filesystem tools for ayder-cli.
"""

import contextlib
import json
import os
import re
import difflib
import tempfile
import threading
from pathlib import Path

from ayder_cli.core.context import PathOutsideSandboxError, ProjectContext
from ayder_cli.core.result import ToolSuccess, ToolError
from ayder_cli.log import get_logger

logger = get_logger("tool")

# Maximum file size allowed for read_file() to prevent DoS/memory exhaustion
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

# The chat loop executes auto-approved tool calls concurrently (asyncio.to_thread),
# so two edits targeting the same file race read-modify-write. Serialize per
# resolved path; edits to different files still run in parallel.
_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(abs_path) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(str(abs_path), threading.Lock())

# Default page size for read_file when no explicit range is given. Mirrors
# Claude Code's Read tool — large enough for most source files in one shot,
# small enough that small-context LLMs don't drown.
READ_FILE_DEFAULT_LINES = 2000
# A minified bundle is one huge line, so lines and pages are capped by size too.
READ_FILE_MAX_LINE_CHARS = 2000
READ_FILE_MAX_PAGE_CHARS = 100_000
FILE_EXPLORER_MAX_ENTRIES = 500


def _format_size(n_bytes: int) -> str:
    if n_bytes < 1024:
        return f"{n_bytes}B"
    if n_bytes < 1024 * 1024:
        return f"{n_bytes / 1024:.1f}KB"
    return f"{n_bytes / (1024 * 1024):.1f}MB"


def read_file(
    project_ctx: ProjectContext,
    file_path: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """Read a file with explicit pagination semantics.

    Behavior:
    - With no range: reads up to ``READ_FILE_DEFAULT_LINES`` starting at line 1.
      If the file is longer, the result includes a footer naming the total
      line count and the exact follow-up call needed to read the next page.
    - With ``start_line`` / ``end_line``: reads that explicit slice (1-based,
      inclusive). The same pagination footer is appended if more content
      remains beyond the slice.
    - The returned body always uses ``"<line_no>: <text>"`` formatting so the
      caller can never confuse partial output for a complete file.
    """
    try:
        abs_path = project_ctx.validate_path(file_path)

        if not abs_path.exists():
            rel_path = project_ctx.to_relative(abs_path)
            return ToolError(f"Error: File '{rel_path}' does not exist.")

        file_size = os.path.getsize(abs_path)
        if file_size > MAX_FILE_SIZE:
            rel_path = project_ctx.to_relative(abs_path)
            return ToolError(
                f"Error: File '{rel_path}' is too large "
                f"({file_size / (1024 * 1024):.1f}MB). "
                f"Maximum allowed size is {MAX_FILE_SIZE / (1024 * 1024):.0f}MB."
            )

        with open(abs_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        total_lines = len(lines)
        rel_path = str(project_ctx.to_relative(abs_path))

        explicit_range = start_line is not None or end_line is not None

        if explicit_range:
            start = int(start_line) if start_line is not None else 1
            end = int(end_line) if end_line else total_lines
            if start < 1:
                return ToolError(f"Error: start_line must be >= 1 (got {start}).", "validation")
            if end_line and end < start:
                return ToolError(
                    f"Error: start_line ({start}) must be <= end_line ({end}).", "validation"
                )
            if total_lines and start > total_lines:
                return ToolError(
                    f"Error: start_line {start} is past the end of the file "
                    f"({total_lines} lines).",
                    "validation",
                )
        else:
            start = 1
            end = min(total_lines, READ_FILE_DEFAULT_LINES)

        start_idx = max(0, start - 1)
        end_idx = min(total_lines, end)
        selected = lines[start_idx:end_idx]

        parts: list[str] = []
        page_chars = 0
        for i, line in enumerate(selected):
            nl = "\n" if line.endswith("\n") else ""
            text = line[:-1] if nl else line
            if len(text) > READ_FILE_MAX_LINE_CHARS:
                cut = len(text) - READ_FILE_MAX_LINE_CHARS
                text = f"{text[:READ_FILE_MAX_LINE_CHARS]} … [+{cut} chars]"
            entry = f"{start + i}: {text}{nl}"
            if parts and page_chars + len(entry) > READ_FILE_MAX_PAGE_CHARS:
                break
            parts.append(entry)
            page_chars += len(entry)
        body = "".join(parts)

        # Always append a footer so the caller never has to infer completeness
        # from absence. Two shapes:
        #   - more remaining → name the next call to make
        #   - reached EOF    → explicit [COMPLETE] marker
        last_returned = start_idx + len(parts)
        more_remaining = last_returned < total_lines

        if more_remaining:
            footer = (
                f"\n[FILE: {rel_path} | {total_lines} total lines, "
                f"{_format_size(file_size)} | showing lines "
                f"{start_idx + 1}-{last_returned}. "
                f"To read more: read_file(file_path={rel_path!r}, "
                f"start_line={last_returned + 1})]"
            )
        else:
            footer = (
                f"\n[FILE: {rel_path} | COMPLETE: {total_lines} lines, "
                f"{_format_size(file_size)} | showing lines "
                f"{start_idx + 1}-{last_returned}]"
            )
        return ToolSuccess(body + footer)

    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except UnicodeDecodeError:
        return ToolError(
            f"'{project_ctx.to_relative(abs_path)}' is not UTF-8 text "
            f"(binary, {_format_size(file_size)}); use bash (e.g. `file`, `xxd | head`) to inspect it",
            "validation",
        )
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Exception as e:  # noqa: BLE001 - tool boundary: any read failure becomes a ToolError, since tools must not raise into the loop
        return ToolError(f"Error reading file: {str(e)}", "execution")


def file_explorer(project_ctx: ProjectContext, path: str = ".") -> str:
    """List files in a directory or get metadata for a specific file."""
    try:
        abs_path = project_ctx.validate_path(path)
        
        if abs_path.is_dir():
            entries = sorted(
                (item.name + "/" if item.is_dir() else item.name for item in abs_path.iterdir()),
                key=str.lower,
            )
            listing = json.dumps(entries[:FILE_EXPLORER_MAX_ENTRIES])
            if len(entries) > FILE_EXPLORER_MAX_ENTRIES:
                listing += (
                    f"\n[showing {FILE_EXPLORER_MAX_ENTRIES} of {len(entries)} entries; "
                    "list a subdirectory or use bash]"
                )
            return ToolSuccess(listing)
            
        elif abs_path.exists():
            rel_path = project_ctx.to_relative(abs_path)
            stat = abs_path.stat()
            size_bytes = stat.st_size

            # Human-readable size
            if size_bytes < 1024:
                size_human = f"{size_bytes}B"
            elif size_bytes < 1024 * 1024:
                size_human = f"{size_bytes / 1024:.1f}KB"
            else:
                size_human = f"{size_bytes / (1024 * 1024):.1f}MB"

            # Line count (only for files)
            line_count = None
            if abs_path.is_file():
                try:
                    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                        line_count = sum(1 for _ in f)
                except Exception:  # noqa: BLE001 - best-effort metadata: line count is optional, so a failure must omit it, not fail the listing
                    logger.opt(exception=True).debug(
                        "Line count failed for {}", rel_path
                    )
                    line_count = None

            info = {
                "path": str(rel_path),
                "size_bytes": size_bytes,
                "size_human": size_human,
                "line_count": line_count,
                "extension": abs_path.suffix or None,
                "is_file": abs_path.is_file(),
                "is_directory": abs_path.is_dir(),
                "is_symlink": abs_path.is_symlink(),
            }
            return ToolSuccess(json.dumps(info, indent=2))
        else:
            rel_path = project_ctx.to_relative(abs_path)
            return ToolError(f"Error: '{rel_path}' does not exist.")
            
    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Exception as e:  # noqa: BLE001 - tool boundary: any stat or path failure becomes a ToolError, since tools must not raise into the loop
        return ToolError(f"Error exploring path: {str(e)}", "execution")


_NO_FINAL_NEWLINE = "\\ No newline at end of file"


def _diff_lines(text: str) -> list[str]:
    """Lines split on '\\n' only, each keeping it; the last has none if the file
    lacks a final newline. (str.splitlines also splits on \\x0c and the like.)"""
    rows = text.split("\n")
    return [row + "\n" for row in rows[:-1]] + ([rows[-1]] if rows[-1] else [])


def _read_text(abs_path: Path) -> tuple[str, str]:
    """The file read once: its text in LF space (CRLF and a lone CR each end a
    line, as Python's text mode reads it) and its text as stored."""
    raw = abs_path.read_bytes().decode("utf-8")
    return _to_lf(raw), raw


def _to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_crlf(raw: str) -> bool:
    """True when every line end in *raw* is CRLF: no bare LF, no lone CR."""
    crlf = raw.count("\r\n")
    return crlf > 0 and raw.count("\n") == crlf and raw.count("\r") == crlf


def _line_end_counts(text: str) -> dict[str, int]:
    """How many line ends of each kind *text* has, in the order CR, CRLF, LF."""
    crlf = text.count("\r\n")
    counts = {"CR": text.count("\r") - crlf, "CRLF": crlf, "LF": text.count("\n") - crlf}
    return {kind: n for kind, n in counts.items() if n}


def _inventory(counts: dict[str, int], counted: bool) -> str:
    if not counts:
        return "none"
    return ", ".join(f"{n} {kind}" if counted else kind for kind, n in counts.items())


def _line_end_notes(stored: str, written: str, rows_to_lf: bool, whole_file: bool) -> str:
    """Name the line-end changes a diff in LF space does not show, from the file's
    line-end inventory before and after (never from a row alignment, which repeated
    rows make unreliable). *rows_to_lf*: the edit reads the file's line ends as LF
    and writes them back so. *whole_file*: the caller wrote the whole file."""
    if "\r" not in stored and "\r" not in written:
        return ""  # LF only, before and after: the diff shows every line end
    before, after = _line_end_counts(stored), _line_end_counts(written)
    notes = []
    if before.keys() != after.keys():
        notes.append(
            f"The line endings change ({_inventory(before, False)} → {_inventory(after, False)})."
        )
    elif before != after and len(before) > 1:
        notes.append(
            f"The line endings change ({_inventory(before, True)} → {_inventory(after, True)})."
        )
    elif whole_file and len(before) > 1:
        # same counts, but the text changed: the supplied ends may sit on other rows
        # than before, and no row identity can say which, so say it neutrally
        notes.append(
            "This write uses the supplied mixed line endings. "
            "The diff shows all line endings as LF."
        )
    if rows_to_lf and "\r" in stored and "\r" in written:
        notes.append(
            "Existing line endings are read as LF before the edit. "
            "Any carriage-return byte in the output comes from the edit text."
        )
    return "".join(f" {note}" for note in notes)


def _finalize(
    abs_path,
    rel_path,
    old_content: str,
    new_content: str,
    success_msg: str,
    dry_run: bool,
    creates: bool = False,
    keep_crlf: bool = False,
    old_raw: str | None = None,
    whole_file: bool = False,
) -> str:
    """Write *new_content* and return *success_msg*, or, when *dry_run* is set,
    return a unified diff and write nothing. *creates* is the caller's own record
    that the file was absent, so an empty new file is announced, not called a no-op.
    *keep_crlf*: the file's line ends are all CRLF; the edit, made in LF space (the
    caller has already brought the new text into it), is written back with CRLF.
    Otherwise *new_content* is written exactly as given, on every platform.
    *old_raw* is the file as stored, when its line ends may differ from
    *old_content*'s: the diff is shown in LF space, and a change to the line ends
    is announced. *whole_file*: the caller (write) supplied the whole file, so no
    line of it is kept from the stored file."""
    if dry_run:
        stored = old_content if old_raw is None else old_raw
        written = new_content.replace("\n", "\r\n") if keep_crlf else new_content
        old_lf, new_lf = _to_lf(old_content), _to_lf(new_content)
        if stored == written:
            if creates:  # writing "" still creates the file
                return ToolSuccess(
                    f"[DRY RUN] Would create {rel_path} as an empty file. Nothing written."
                )
            return ToolSuccess(f"[DRY RUN] No changes would be made to {rel_path}.")
        if old_lf == new_lf:
            return ToolSuccess(
                f"[DRY RUN] Would rewrite the line endings of {rel_path}; "
                "the text is unchanged. Nothing written."
            )
        old_lines, new_lines = _diff_lines(old_lf), _diff_lines(new_lf)
        note = _line_end_notes(
            stored, written, rows_to_lf=not whole_file and not keep_crlf, whole_file=whole_file
        )
        # A scratch-dir path stays absolute; a/ and b/ prefixes only fit relative ones.
        absolute = Path(str(rel_path)).is_absolute()
        diff = "".join(
            # a row without its newline is the file's unterminated last line: end the
            # row and mark it, as diff -u does, so it never runs into the next row
            row if row.endswith("\n") else f"{row}\n{_NO_FINAL_NEWLINE}\n"
            for row in difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=str(rel_path) if absolute else f"a/{rel_path}",
                tofile=str(rel_path) if absolute else f"b/{rel_path}",
            )
        )
        return ToolSuccess(f"[DRY RUN] No changes written to {rel_path}.{note}\n{diff}")
    _atomic_write(abs_path, new_content, newline="\r\n" if keep_crlf else "")
    return ToolSuccess(success_msg)


def _atomic_write(abs_path: Path, content: str, newline: str | None = None) -> None:
    """Replace *abs_path* with *content* atomically, keeping its mode.

    A crash or encoding error mid-write never leaves a truncated target, and
    concurrent readers see either the old or the new content.
    """
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=str(abs_path.parent), prefix=f".{abs_path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(content)
        if abs_path.exists():
            os.chmod(tmp_name, os.stat(abs_path).st_mode)
        os.replace(tmp_name, str(abs_path))
    except BaseException:  # AYDER-EXC - temporary-file cleanup then unconditional re-raise
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


_HINT_MIN_RATIO = 0.6
_HINT_MAX_FILE_CHARS = 1_000_000
_HINT_MAX_PREVIEW_CHARS = 300


def _closest_match_hint(file_content: str, old_string: str) -> str:
    """Locate the region most similar to a failed 'replace' target.

    Returns a hint naming the line and a repr() of the region (so tabs,
    trailing spaces, and other invisible mismatches become visible), or ''
    when nothing is similar enough to be worth suggesting.
    """
    if len(file_content) > _HINT_MAX_FILE_CHARS:
        return ""
    lines = file_content.splitlines()
    if not lines:
        return ""
    window_size = max(1, len(old_string.splitlines()))
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(old_string)
    best_ratio = 0.0
    best_line = 0
    best_window = ""
    for i in range(max(1, len(lines) - window_size + 1)):
        window = "\n".join(lines[i : i + window_size])
        matcher.set_seq1(window)
        if (
            matcher.real_quick_ratio() <= best_ratio
            or matcher.quick_ratio() <= best_ratio
        ):
            continue
        ratio = matcher.ratio()
        if ratio > best_ratio:
            best_ratio, best_line, best_window = ratio, i + 1, window
    if best_ratio < _HINT_MIN_RATIO:
        return ""
    preview = repr(best_window)
    if len(preview) > _HINT_MAX_PREVIEW_CHARS:
        preview = preview[:_HINT_MAX_PREVIEW_CHARS] + "…"
    return (
        f" Closest match at line {best_line} ({best_ratio:.0%} similar): "
        f"{preview}. old_string must match the file byte-for-byte (repr shown: "
        f"\\t = tab). Retry with the exact text, or dry_run=true to preview."
    )


# A missing parameter whose text was sent under another operation's name:
# missing name -> (the name that arrived instead, what to do).
_STAND_INS = {
    "new_string": ("content", "pass the new text as 'new_string'"),
    "content": ("new_string", "use 'content'"),
}


def _missing_parameters(
    operation: str,
    required: dict[str, object],
    content: str | None = None,
    new_string: str | None = None,
) -> ToolError:
    """A validation error that names only the required parameters that are None,
    in the order given, and points away from a stand-in sent in their place."""
    missing = [name for name, value in required.items() if value is None]
    message = f"Error: '{operation}' requires {' and '.join(repr(n) for n in missing)} (missing)."
    supplied = {"content": content, "new_string": new_string}
    for name in missing:
        if name in _STAND_INS:
            other, advice = _STAND_INS[name]
            if supplied[other] is not None:
                message += f" '{other}' is not used by '{operation}'; {advice}."
    return ToolError(message, "validation")


def file_editor(
    project_ctx: ProjectContext,
    file_path: str,
    operation: str,
    content: str | None = None,
    old_string: str | None = None,
    new_string: str | None = None,
    line_number: int | None = None,
    replace_all: bool = False,
    regex: bool = False,
    dry_run: bool = False,
) -> str:
    """Modify files with specific operations."""
    try:
        # The same ceiling read_file enforces, applied to what we write. It is
        # advertised in the tool description, so it has to be true.
        if content is not None and len(content.encode("utf-8")) > MAX_FILE_SIZE:
            return ToolError(
                f"Error: Content is too large "
                f"({len(content.encode('utf-8')) / (1024 * 1024):.1f}MB). "
                f"Maximum allowed size is {MAX_FILE_SIZE / (1024 * 1024):.0f}MB.",
                "validation",
            )

        abs_path = project_ctx.validate_path(file_path)
        rel_path = project_ctx.to_relative(abs_path)

        with _path_lock(abs_path):
            if operation == "write":
                if content is None:
                    return _missing_parameters("write", {"content": content}, new_string=new_string)
                existed = abs_path.exists()
                old_content, old_raw = _read_text(abs_path) if existed else ("", "")
                if not dry_run:
                    abs_path.parent.mkdir(parents=True, exist_ok=True)
                new_count = len(content.splitlines())
                detail = (
                    f"overwrote, {len(old_content.splitlines())} → {new_count} lines"
                    if existed
                    else f"created, {new_count} lines"
                )
                return _finalize(
                    abs_path, rel_path, old_content, content,
                    f"Successfully wrote to {rel_path} ({detail})", dry_run,
                    creates=not existed, old_raw=old_raw, whole_file=True,
                )

            elif operation == "replace":
                if old_string is None or new_string is None:
                    return _missing_parameters(
                        "replace", {"old_string": old_string, "new_string": new_string},
                        content=content,
                    )
                if not regex and old_string == new_string:
                    return ToolError(
                        "Error: old_string and new_string are identical; nothing to replace.",
                        "validation",
                    )
                if not abs_path.exists():
                    return ToolError(f"Error: File '{rel_path}' does not exist.")
                file_content, raw = _read_text(abs_path)
                crlf = _is_crlf(raw)
                if regex:
                    try:
                        pattern = re.compile(old_string)
                    except re.error as e:
                        return ToolError(f"Invalid regex pattern: {e}", "validation")
                    count = sum(1 for _ in pattern.finditer(file_content))
                else:
                    count = file_content.count(old_string)
                if count == 0:
                    hint = "" if regex else _closest_match_hint(file_content, old_string)
                    return ToolError(
                        f"Error: 'old_string' not found in {rel_path}. No changes made.{hint}"
                    )
                if count > 1 and not replace_all:
                    return ToolError(
                        f"Error: 'old_string' is not unique (found {count} matches) in {rel_path}. "
                        f"Pass replace_all=true to replace all occurrences, or add surrounding "
                        f"context to make it unique. No changes made.",
                        "validation",
                    )
                # a CRLF file is edited in LF space: bring the new text there before it
                # joins the file's text, so a CR it ends with keeps its own line break
                if regex:
                    repl = (
                        (lambda m: _to_lf(m.expand(new_string))) if crlf else new_string
                    )
                    new_content = pattern.sub(repl, file_content, count=0 if replace_all else 1)
                else:
                    new = _to_lf(new_string) if crlf else new_string
                    new_content = (
                        file_content.replace(old_string, new)
                        if replace_all
                        else file_content.replace(old_string, new, 1)
                    )
                noun = "occurrence" if count == 1 else "occurrences"
                return _finalize(
                    abs_path, rel_path, file_content, new_content,
                    f"Successfully replaced {count} {noun} in {rel_path}", dry_run,
                    keep_crlf=crlf, old_raw=raw,
                )

            elif operation == "insert":
                if line_number is None or content is None:
                    return _missing_parameters(
                        "insert", {"line_number": line_number, "content": content},
                        new_string=new_string,
                    )
                if not abs_path.exists():
                    return ToolError(f"Error: File '{rel_path}' does not exist.")
                text, raw = _read_text(abs_path)
                lines = _diff_lines(text)
                if line_number < 1:
                    return ToolError("Error: line_number must be >= 1.", "validation")
                old_content = "".join(lines)
                idx = min(line_number - 1, len(lines))
                ins = _to_lf(content) if _is_crlf(raw) else content
                if ins and not ins.endswith("\n"):
                    ins += "\n"
                if idx == len(lines) and lines and not lines[-1].endswith("\n"):
                    lines[-1] += "\n"  # never glue the insert onto an unterminated last line
                new_content = "".join(lines[:idx] + [ins] + lines[idx:])
                if line_number - 1 > len(lines):
                    msg = (
                        f"Successfully appended content at line {idx + 1} in {rel_path} "
                        f"(the file had {len(lines)} lines)"
                    )
                else:
                    msg = f"Successfully inserted content at line {line_number} in {rel_path}"
                return _finalize(
                    abs_path, rel_path, old_content, new_content, msg, dry_run,
                    keep_crlf=_is_crlf(raw), old_raw=raw,
                )

            elif operation == "append":
                if content is None:
                    return _missing_parameters("append", {"content": content}, new_string=new_string)
                if content == "":
                    return ToolSuccess(f"Nothing appended to {rel_path} (content is empty)")
                existed = abs_path.exists()
                old_content, raw = _read_text(abs_path) if existed else ("", "")
                # never glue the chunk onto an unterminated last line
                separator = "\n" if old_content and not old_content.endswith("\n") else ""
                new_content = old_content + separator + (_to_lf(content) if _is_crlf(raw) else content)
                added = len(content.splitlines())
                detail = (
                    f"{len(old_content.splitlines())} → {len(new_content.splitlines())} lines"
                    if existed
                    else f"created, {added} lines"
                )
                if not dry_run:
                    abs_path.parent.mkdir(parents=True, exist_ok=True)  # like `cat >> file`
                return _finalize(
                    abs_path, rel_path, old_content, new_content,
                    f"Successfully appended {added} lines to {rel_path} ({detail})", dry_run,
                    keep_crlf=_is_crlf(raw), old_raw=raw,
                )

            elif operation == "delete":
                if line_number is None:
                    return _missing_parameters("delete", {"line_number": line_number})
                if not abs_path.exists():
                    return ToolError(f"Error: File '{rel_path}' does not exist.")
                text, raw = _read_text(abs_path)
                lines = _diff_lines(text)
                if line_number < 1 or line_number > len(lines):
                    return ToolError(f"Error: line_number {line_number} is out of range (1-{len(lines)}).", "validation")
                old_content = "".join(lines)
                deleted = lines[line_number - 1]
                new_content = "".join(lines[: line_number - 1] + lines[line_number:])
                preview = deleted.rstrip("\n")[:80]
                return _finalize(
                    abs_path, rel_path, old_content, new_content,
                    f"Deleted line {line_number} from {rel_path}: '{preview}'", dry_run,
                    keep_crlf=_is_crlf(raw), old_raw=raw,
                )

            else:
                return ToolError(f"Error: Unknown operation '{operation}'", "validation")

    except PathOutsideSandboxError as e:
        return ToolError(f"Security Error: {e}", "security")
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Exception as e:  # noqa: BLE001 - tool boundary: model-supplied edit arguments must fail as a ToolError, never as a crash
        return ToolError(f"Error executing file_editor: {str(e)}", "execution")

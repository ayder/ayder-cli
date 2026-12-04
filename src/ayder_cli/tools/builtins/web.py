"""
Web fetching tools for ayder-cli.
"""

from __future__ import annotations

import mimetypes
import os
import secrets
import time
from collections.abc import Mapping
from datetime import datetime
from html.parser import HTMLParser
from http import HTTPStatus
from pathlib import Path
from threading import Lock
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import Cookies, Session
from curl_cffi.requests.exceptions import RequestException, Timeout
from curl_cffi.requests.session import HttpMethod

from ayder_cli.core.context_manager import DEFAULT_TOOL_RESULT_MAX_CHARS
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.log import get_logger
from ayder_cli.tools.builtins.filesystem import READ_FILE_MAX_LINE_CHARS
from ayder_cli.version import __version__

logger = get_logger("tool")

_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_HTML_MEDIA_TYPES = {"text/html", "application/xhtml+xml"}
_HIDDEN_HTML_TAGS = {"script", "style", "noscript", "template", "svg", "iframe"}
_BLOCK_HTML_TAGS = {
    "address", "article", "aside", "blockquote", "body", "caption", "dd", "details",
    "dialog", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li", "main", "menu",
    "nav", "ol", "p", "pre", "search", "section", "summary", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "ul",
}


class _HTMLTextParser(HTMLParser):
    """Collect the title and visible text from an HTML response."""

    def __init__(self, base_url: str, links: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._links = links
        self._hidden_tags: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._line_parts: list[str] = []
        self._lines: list[str] = []
        self._link_url: str | None = None
        self._link_parts: list[str] = []

    def _start_link(self, attrs: list[tuple[str, str | None]]) -> None:
        self._finish_link()
        attributes = dict(attrs)
        if "href" not in attributes:
            return
        try:
            url = urljoin(self._base_url, attributes["href"] or "")
            scheme = urlsplit(url).scheme
        except ValueError:
            # A malformed URL leaves the anchor text in the output.
            return
        # A javascript: href is no link to follow: its text stays plain text.
        # urlsplit drops tabs and newlines, so "java\tscript:" is caught too.
        if scheme.lower() != "javascript":
            self._link_url = url

    def _finish_link(self) -> None:
        if self._link_url is None:
            return
        text = " ".join("".join(self._link_parts).split())
        # A link with no text (an icon) carries nothing readable: it is dropped.
        if text:
            self._line_parts.append(f"[{text}]({self._link_url})")
        self._link_parts.clear()
        self._link_url = None

    def _finish_line(self, *, keep_empty: bool = False) -> None:
        if self._link_url is not None:
            self._link_parts.append(" ")
            return
        line = " ".join("".join(self._line_parts).split())
        self._line_parts.clear()
        if line or (keep_empty and self._lines and self._lines[-1]):
            self._lines.append(line)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_HTML_TAGS:
            self._hidden_tags.append(tag)
        elif self._hidden_tags:
            return
        elif tag == "title":
            self._in_title = True
        elif not self._in_title:
            if tag == "a" and self._links:
                self._start_link(attrs)
            elif tag == "br":
                self._finish_line(keep_empty=True)
            elif tag in _BLOCK_HTML_TAGS:
                self._finish_line()

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_tags:
            if tag in _HIDDEN_HTML_TAGS and tag in self._hidden_tags:
                while self._hidden_tags.pop() != tag:
                    pass
        elif tag == "title":
            self._in_title = False
        elif tag == "a":
            self._finish_link()
        elif tag in _BLOCK_HTML_TAGS and not self._in_title:
            self._finish_line()

    def handle_data(self, data: str) -> None:
        if self._hidden_tags:
            return
        if self._in_title:
            self._title_parts.append(data)
        elif self._link_url is not None:
            self._link_parts.append(data)
        else:
            self._line_parts.append(data)

    def get_text(self) -> str:
        self._finish_link()
        self._finish_line()
        title = " ".join("".join(self._title_parts).split())
        body = "\n".join(self._lines).rstrip("\n")
        return "\n".join(part for part in (title, body) if part)


def _html_to_text(html: str, base_url: str, links: bool) -> str:
    parser = _HTMLTextParser(base_url, links)
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        # Malformed declarations and character references can stop HTMLParser.
        pass
    return parser.get_text()


def _normalize_headers(headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    if not isinstance(headers, Mapping):
        raise ValueError("headers must be an object with string keys and values")
    return {str(k): str(v) for k, v in headers.items()}


_CookieKey = tuple[str, str, str]  # (domain, path, name)


def _cookie_index(cookies: Cookies) -> dict[_CookieKey, Any]:
    return {(c.domain, c.path, c.name): c for c in cookies.jar}


class CookieJar:
    """Cookies kept between fetch_web calls. Each call works on a copy in its own
    Session and merges back only what its responses changed, so a slow call
    cannot restore values a faster one replaced, and an expired cookie goes."""

    def __init__(self) -> None:
        self._cookies = Cookies()
        self._lock = Lock()

    def snapshot(self) -> tuple[Cookies, dict[_CookieKey, Any]]:
        """A copy for one call's Session, and an index of it to merge against."""
        with self._lock:
            copy = Cookies(self._cookies)
        return copy, _cookie_index(copy)

    def merge(self, before: dict[_CookieKey, Any], after: Cookies) -> None:
        """Apply what changed between ``before`` (the call's snapshot) and ``after``
        (its Session's cookies once the request is done)."""
        changed = _cookie_index(after)
        with self._lock:
            for key, cookie in changed.items():
                old = before.get(key)
                if old is None or (old.value, old.expires) != (cookie.value, cookie.expires):
                    self._cookies.jar.set_cookie(cookie)
            current = _cookie_index(self._cookies)
            for key in before.keys() - changed.keys():
                held, old = current.get(key), before[key]
                if held is None:
                    continue
                # A cookie still unexpired can only have gone because the server
                # deleted it: that applies in arrival order. An expired copy, which
                # curl drops itself, deletes only the cookie this call started with;
                # another call may have set a newer one meanwhile.
                if not old.is_expired() or (held.value, held.expires) == (old.value, old.expires):
                    self._cookies.jar.clear(*key)

    def clear(self) -> None:
        with self._lock:
            self._cookies.clear()


class WebState:
    """One agent's fetch_web state, held by its tool registry and injected as
    ``web_state``: its private cookie jar and its own scratch directory."""

    def __init__(self, scratch_dir: Path | None = None) -> None:
        self.cookies = CookieJar()
        self.scratch_dir = scratch_dir


# cookies=session: one jar for the main agent and every sub-agent in the process.
_SESSION_JAR = CookieJar()
_COOKIE_MODES = ("private", "session", "none")


class _SaveRefused(Exception):
    """A save_to path that may not be written; the message says what to do instead."""


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(path))


def _resolve_save_path(
    save_to: Any, session_scratch: Path | None, own_dir: Path | None, overwrite: bool
) -> Path:
    """Check ``save_to`` and return the absolute path to write; writes nothing, so a
    refusal comes before the request. A relative path resolves against the agent's
    own scratch directory (``own_dir``, else the session's); any path must stay
    inside the session scratch directory, symlinks resolved."""
    if session_scratch is None:
        raise _SaveRefused(
            "save_to needs the session scratch directory, and this session has none. "
            "Call again without save_to to get the body inline."
        )
    scratch = _real(session_scratch)
    base = Path(own_dir) if own_dir is not None else scratch
    if not isinstance(save_to, str) or not save_to.strip():
        raise _SaveRefused(f"save_to must be a file path inside the session scratch directory {scratch}.")
    if save_to.startswith("~"):
        raise _SaveRefused(
            f"save_to must not start with ~; give a path relative to {base}, "
            f"or an absolute path inside {scratch}."
        )
    if save_to.endswith(("/", os.sep)):
        raise _SaveRefused(f"save_to {save_to!r} names a folder, not a file; add a file name.")
    target = Path(save_to) if os.path.isabs(save_to) else base / save_to
    real = _real(target)
    if not real.is_relative_to(scratch):
        raise _SaveRefused(
            f"save_to writes only inside the session scratch directory {scratch}. Use a path "
            "inside it; to keep the file in the project, copy it there with file_editor afterwards."
        )
    if real == scratch or real.is_dir():
        raise _SaveRefused(f"save_to {save_to!r} names a folder, not a file; add a file name.")
    for parent in reversed(real.parents):
        if parent.is_relative_to(scratch) and os.path.lexists(parent) and not parent.is_dir():
            raise _SaveRefused(
                f"save_to {save_to!r} runs through {parent}, which is a file, not a folder; "
                "choose another path."
            )
    if overwrite:
        if os.path.lexists(real) and not real.is_file():
            raise _SaveRefused(f"save_to {real} exists and is not a regular file; choose another path.")
        return real
    if os.path.lexists(target) or os.path.lexists(real):
        raise _SaveRefused(
            f"save_to {real} already exists; pass overwrite=true to replace it, "
            "or choose another path."
        )
    return real


def _create(path: Path, data: bytes) -> None:
    """Create ``path`` exclusively, never through a final symlink, and write ``data``."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def _write_new(path: Path, data: bytes) -> None:
    """Write a new file; a file that appeared since the check is not replaced."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _create(path, data)


def _write_replace(path: Path, data: bytes) -> None:
    """Replace ``path`` through a temporary file renamed over it, so a failure
    leaves the old file as it was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    try:
        _create(tmp, data)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:  # the temp file was never created
            pass
        raise


_TEXT_MEDIA_TYPES = {"application/json", "application/xml", "application/javascript", "unknown", ""}


def _is_utf8(data: bytes) -> bool:
    """Whether read_file can open a file holding ``data``."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _decodes_cleanly(response: Any) -> bool:
    """Whether the body decodes in its charset with no character replaced."""
    try:
        (response.content or b"").decode(response.encoding or "utf-8")
    except (UnicodeDecodeError, LookupError):
        return False
    return True


def _is_text_media(media_type: str) -> bool:
    return (
        media_type.startswith("text/")
        or media_type in _TEXT_MEDIA_TYPES
        or media_type in _HTML_MEDIA_TYPES
        or media_type.endswith(("+json", "+xml"))
    )


# Room kept under the loop's result cap for the header lines and the spill message.
_RESULT_HEADROOM = 2000
_MAX_PREVIEW_CHARS = DEFAULT_TOOL_RESULT_MAX_CHARS - _RESULT_HEADROOM
_SPILL_EXTENSIONS = {"application/json": "json", "application/xml": "xml", "text/xml": "xml"}


def _now() -> datetime:
    return datetime.now()


def _spill_extension(media_type: str, extracted: bool, utf8: bool) -> str:
    if extracted:
        return "txt"
    if media_type in ("", "unknown"):
        return "txt" if utf8 else "bin"
    if media_type in _SPILL_EXTENSIONS:
        return _SPILL_EXTENSIONS[media_type]
    if media_type.endswith("+json"):
        return "json"
    if media_type.endswith("+xml"):
        return "xml"
    guessed = mimetypes.guess_extension(media_type) if media_type else None
    if guessed:
        return guessed.lstrip(".")
    return "txt" if _is_text_media(media_type) else "bin"


def _write_spill(base: Path, session_scratch: Path, ext: str, data: bytes) -> Path:
    """Write ``data`` to a new <base>/fetch_web/<YYYYmmdd-HHMMSS>.<ext>, then -2, -3, ...
    when the name is taken. Raises _SaveRefused when the folder leads out of the
    session scratch directory, OSError when the write fails."""
    folder = base / "fetch_web"
    if not _real(folder).is_relative_to(_real(session_scratch)):
        raise _SaveRefused(f"{folder} resolves outside the scratch directory {session_scratch}")
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{_now():%Y%m%d-%H%M%S}"
    n = 1
    while True:
        path = folder / (f"{stem}.{ext}" if n == 1 else f"{stem}-{n}.{ext}")
        try:
            # Exclusive: parallel calls and other agents may pick the same name.
            _create(path, data)
        except FileExistsError:
            n += 1
            continue
        return path


def _read_hint(content: str, can_raise: bool) -> str:
    """How the model reads a spill file: read_file shows the first
    READ_FILE_MAX_LINE_CHARS characters of each line. Its lines end at \\n, \\r\\n
    or \\r only (str.splitlines also splits on \\x0c and the like)."""
    rows = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    longest = max((len(line) for line in rows), default=0)
    if longest <= READ_FILE_MAX_LINE_CHARS:
        hint = "Read it with read_file"
    else:
        hint = (
            f"Its longest line is {longest} characters, and read_file shows the first "
            f"{READ_FILE_MAX_LINE_CHARS:,} of each line; read it with bash (e.g. head -c, jq)"
        )
    if can_raise:
        joiner = ", or" if longest <= READ_FILE_MAX_LINE_CHARS else " or"
        return f"{hint}{joiner} raise max_content_chars to get it inline."
    return f"{hint}. It is too long to return inline at any max_content_chars."


def _reset_cookie_jar_for_tests() -> None:
    """Reset the session cookie jar. Test-only helper."""
    _SESSION_JAR.clear()


def fetch_web(
    url: str,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: str | None = None,
    timeout_seconds: int = 60,
    max_content_chars: int = 20000,
    follow_redirects: bool = True,
    impersonate: str = "chrome",
    parse: bool = True,
    links: bool = False,
    cookies: str = "private",
    save_to: str | None = None,
    overwrite: bool = False,
    preview_chars: int = 500,
    project_ctx: Any = None,
    web_state: WebState | None = None,
) -> str:
    """Fetch a URL with an HTTP request and return a text summary for the LLM."""
    try:
        normalized_method = (method or "GET").strip().upper()
        if normalized_method not in _ALLOWED_METHODS:
            return ToolError(
                "Error: method must be one of GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS",
                "validation",
            )

        if not (url.startswith("http://") or url.startswith("https://")):
            return ToolError(
                "Error: url must start with http:// or https://", "validation"
            )

        if timeout_seconds <= 0:
            return ToolError(
                "Error: timeout_seconds must be a positive integer", "validation"
            )
        if max_content_chars < 1:
            return ToolError(
                "Error: max_content_chars must be at least 1", "validation"
            )
        if impersonate not in ("chrome", "none"):
            return ToolError(
                "Error: impersonate must be one of chrome, none", "validation"
            )

        if (
            isinstance(preview_chars, bool)
            or not isinstance(preview_chars, int)
            or not 0 <= preview_chars <= _MAX_PREVIEW_CHARS
        ):
            return ToolError(
                f"Error: preview_chars must be a whole number from 0 to {_MAX_PREVIEW_CHARS:,}",
                "validation",
            )

        # A refused save_to never costs a request (zendriver-tools §3.1).
        save_path = None
        if save_to is not None:
            if normalized_method == "HEAD":
                return ToolError(
                    "Error: save_to needs a response body, and HEAD has no body; use GET.",
                    "validation",
                )
            session_scratch = getattr(project_ctx, "scratch_dir", None)
            own_dir = web_state.scratch_dir if web_state is not None else None
            try:
                save_path = _resolve_save_path(save_to, session_scratch, own_dir, overwrite)
            except _SaveRefused as e:
                return ToolError(f"Error: {e}", "validation")
            except OSError as e:  # e.g. a file name too long for the disk
                return ToolError(
                    f"Error: save_to {save_to!r} cannot be used ({e.strerror or e}); "
                    "choose another path.",
                    "validation",
                )

        if cookies not in _COOKIE_MODES:
            return ToolError(
                "Error: cookies must be one of private, session, none", "validation"
            )
        if cookies == "none":
            jar = None
        elif cookies == "session":
            jar = _SESSION_JAR
        else:
            # A direct call has no agent state: its private jar lasts one call.
            jar = web_state.cookies if web_state is not None else CookieJar()

        normalized_headers = _normalize_headers(headers)
        if impersonate == "none":
            normalized_headers = normalized_headers or {}
            if not any(name.lower() == "user-agent" for name in normalized_headers):
                normalized_headers["User-Agent"] = f"ayder-cli/{__version__}"

        start_cookies, before = jar.snapshot() if jar is not None else (None, {})
        with Session(cookies=start_cookies) as session:
            started = time.monotonic()
            response = session.request(
                cast(HttpMethod, normalized_method),
                url,
                headers=normalized_headers,
                data=body or None,
                timeout=timeout_seconds,
                allow_redirects=follow_redirects,
                impersonate=None if impersonate == "none" else impersonate,
            )
            elapsed = time.monotonic() - started
            if jar is not None:
                jar.merge(before, session.cookies)

        status_code = response.status_code
        reason = response.reason
        if not reason:
            try:
                reason = HTTPStatus(status_code).phrase
            except ValueError:
                pass
        status = f"{status_code} {reason}" if reason else str(status_code)

        content_type = response.headers.get("content-type", "unknown")
        lines = [
            "=== WEB FETCH RESULT ===",
            f"Method: {normalized_method}",
            f"URL: {url}",
            f"Final URL: {response.url}",
            f"Status: {status}",
            f"Elapsed: {elapsed:.2f} s",
            f"Content-Type: {content_type}",
            f"Impersonate: {impersonate}",
            "",
        ]

        if normalized_method == "HEAD":
            lines.append("Body: (omitted for HEAD request)")
        else:
            content = response.text or ""
            extraction_note = ""
            media_type = content_type.partition(";")[0].strip().lower()
            extracted = parse and media_type in _HTML_MEDIA_TYPES
            if extracted:
                raw_length = len(content)
                content = _html_to_text(content, response.url, links=links)
                extraction_note = f", text extracted from {raw_length} chars of HTML"

            # Text is written as UTF-8, whatever charset the server sent, so read_file
            # opens it. A body of any other type, or text that does not decode in its
            # charset (replacement characters would lose bytes), as the bytes received.
            def as_text() -> bool:
                return extracted or (
                    _is_text_media(media_type)
                    and media_type not in ("", "unknown")
                    and _decodes_cleanly(response)
                )

            def payload() -> bytes:
                return content.encode("utf-8") if as_text() else (response.content or b"")

            # The loop cuts any result over its cap silently, so a body that would
            # push the result past it is saved too (review m1).
            result_room = max(
                0, DEFAULT_TOOL_RESULT_MAX_CHARS - _RESULT_HEADROOM - len("\n".join(lines))
            )
            not_saved = ""
            if save_path is not None:
                data = payload()
                try:
                    (_write_replace if overwrite else _write_new)(save_path, data)
                except OSError as e:
                    lines.append(f"Not saved: {e}.")
                    not_saved = str(e)
                else:
                    if as_text():
                        lines.append(f"Saved {len(content)} characters ({len(data)} bytes) to {save_path}.")
                    else:
                        lines.append(f"Saved {len(data)} bytes to {save_path}.")
                    if preview_chars and (as_text() or _is_utf8(data)):
                        preview = content[:min(preview_chars, result_room)]
                        lines.append(preview)
                        if len(content) > len(preview):
                            lines.append(
                                f"[Preview: the first {len(preview)} of {len(content)} "
                                "characters (preview_chars).]"
                            )
                    lines.append("=== END WEB FETCH RESULT ===")
                    return ToolSuccess("\n".join(lines))

            over_cap = len(content) > max_content_chars
            over_result = len(content) > result_room
            if over_cap or over_result:
                inline_limit = min(max_content_chars, result_room)
                cap_binds = max_content_chars <= result_room
                limit_name = (
                    f"max_content_chars ({max_content_chars})"
                    if cap_binds
                    else f"the room left in this result ({result_room} characters)"
                )
                can_raise = len(content) <= result_room
                session_scratch = getattr(project_ctx, "scratch_dir", None)
                if not not_saved:
                    if session_scratch is None:
                        not_saved = "no session scratch directory"
                    else:
                        base = (
                            web_state.scratch_dir
                            if web_state is not None and web_state.scratch_dir is not None
                            else session_scratch
                        )
                        data = payload()
                        try:
                            spill = _write_spill(
                                Path(base), Path(session_scratch),
                                _spill_extension(media_type, extracted, _is_utf8(data)), data,
                            )
                        except _SaveRefused as e:
                            not_saved = str(e)
                        except OSError as e:
                            not_saved = f"the write failed: {e}"
                        else:
                            if _is_utf8(data):
                                lines.append(
                                    f"Body: {len(content)} characters, more than {limit_name}. "
                                    f"Saved in full to {spill} ({len(data)} bytes). "
                                    + _read_hint(content, can_raise)
                                )
                            else:
                                kind = media_type if media_type not in ("", "unknown") else "an undeclared type"
                                lines.append(
                                    f"Body: {len(data)} bytes of {kind}, which is not UTF-8 text. "
                                    f"Saved in full to {spill} ({len(data)} bytes). read_file "
                                    "cannot open it; inspect it with bash (e.g. file, xxd)."
                                )
                            lines.append("=== END WEB FETCH RESULT ===")
                            return ToolSuccess("\n".join(lines))
                shown = content[:inline_limit]
                lines.extend([f"Body ({len(content)} chars{extraction_note}):", shown])
                shown_by = "max_content_chars" if cap_binds else "the room left in this result"
                raise_part = (
                    "; raise max_content_chars to get more"
                    if max_content_chars < result_room
                    else ""
                )
                lines.append(
                    f"\n[Truncated: the body is {len(content)} characters; showing the first "
                    f"{len(shown)} ({shown_by}). The rest was not saved ({not_saved}){raise_part}.]"
                )
            else:
                lines.extend([f"Body ({len(content)} chars{extraction_note}):", content])

        lines.append("=== END WEB FETCH RESULT ===")
        return ToolSuccess("\n".join(lines))
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except Timeout:
        # curl's timeout covers the whole transfer, not only the first byte.
        return ToolError(
            f"Error fetching URL: the request did not finish within {timeout_seconds} "
            "seconds (timeout_seconds). Raise timeout_seconds to wait longer.",
            "execution",
        )
    except RequestException as e:
        return ToolError(f"Error fetching URL: {e}", "execution")
    except Exception as e:  # noqa: BLE001 - tool boundary: residual after ValueError and RequestException; any fetch or parse failure becomes a ToolError
        return ToolError(f"Error during fetch_web: {e}", "execution")

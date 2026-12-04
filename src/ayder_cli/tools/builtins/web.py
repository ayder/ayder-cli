"""
Web fetching tools for ayder-cli.
"""

from __future__ import annotations

from collections.abc import Mapping
from html.parser import HTMLParser
from http import HTTPStatus
from pathlib import Path
from threading import Lock
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import Cookies, Session
from curl_cffi.requests.exceptions import RequestException
from curl_cffi.requests.session import HttpMethod

from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.log import get_logger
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
            for key in before.keys() - changed.keys():
                try:
                    self._cookies.jar.clear(*key)
                except KeyError:  # already gone from the jar
                    pass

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


def _reset_cookie_jar_for_tests() -> None:
    """Reset the session cookie jar. Test-only helper."""
    _SESSION_JAR.clear()


def fetch_web(
    url: str,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: str | None = None,
    timeout_seconds: int = 30,
    max_content_chars: int = 20000,
    follow_redirects: bool = True,
    impersonate: str = "chrome",
    parse: bool = True,
    links: bool = False,
    cookies: str = "private",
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
            response = session.request(
                cast(HttpMethod, normalized_method),
                url,
                headers=normalized_headers,
                data=body or None,
                timeout=timeout_seconds,
                allow_redirects=follow_redirects,
                impersonate=None if impersonate == "none" else impersonate,
            )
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
            if parse and media_type in _HTML_MEDIA_TYPES:
                raw_length = len(content)
                content = _html_to_text(content, response.url, links=links)
                extraction_note = f", text extracted from {raw_length} chars of HTML"

            truncated = content[:max_content_chars]
            lines.extend(
                [
                    f"Body ({len(content)} chars{extraction_note}):",
                    truncated,
                ]
            )
            if len(content) > max_content_chars:
                lines.append(
                    f"\n[Content truncated to {max_content_chars} characters.]"
                )

        lines.append("=== END WEB FETCH RESULT ===")
        return ToolSuccess("\n".join(lines))
    except ValueError as e:
        return ToolError(f"Error: {e}", "validation")
    except RequestException as e:
        return ToolError(f"Error fetching URL: {e}", "execution")
    except Exception as e:  # noqa: BLE001 - tool boundary: residual after ValueError and RequestException; any fetch or parse failure becomes a ToolError
        return ToolError(f"Error during fetch_web: {e}", "execution")

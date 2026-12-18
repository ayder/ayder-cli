"""Tests for web fetching tool."""

from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from curl_cffi.requests import Cookies
from curl_cffi.requests.exceptions import RequestException

from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.tools.builtins import web
from ayder_cli.tools.builtins.web import fetch_web
from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME
from ayder_cli.version import __version__

_HTML_PAGE = (
    "<html><head><title>Shop</title><style>p{color:red}</style></head>"
    "<body><script>var x=1</script><p>Hello</p><div>Second   line</div></body></html>"
)


@pytest.fixture(autouse=True)
def _reset_cookies():
    web._reset_cookie_jar_for_tests()
    yield
    web._reset_cookie_jar_for_tests()


def _mock_session(
    response: Mock | None = None, side_effect: Exception | None = None
) -> MagicMock:
    session = MagicMock()
    session.__enter__.return_value = session
    session.cookies = Cookies()
    session.request.return_value = response
    session.request.side_effect = side_effect
    return session


@pytest.fixture
def impersonation_session_factory():
    response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com",
        headers={"content-type": "text/plain"},
        text="hello world",
        cookies=Cookies(),
    )
    session = _mock_session(response=response)
    with patch("ayder_cli.tools.builtins.web.Session", return_value=session) as factory:
        yield factory


def test_fetch_web_impersonates_chrome_by_default(impersonation_session_factory):
    result = fetch_web("https://example.com")

    request_kwargs = impersonation_session_factory.return_value.request.call_args.kwargs
    assert request_kwargs.get("impersonate") == "chrome"
    assert "Impersonate: chrome" in result.splitlines()


def test_fetch_web_can_disable_impersonation(impersonation_session_factory):
    result = fetch_web("https://example.com", impersonate="none")

    request_kwargs = impersonation_session_factory.return_value.request.call_args.kwargs
    assert "impersonate" in request_kwargs
    assert request_kwargs["impersonate"] is None
    assert request_kwargs["headers"] == {"User-Agent": f"ayder-cli/{__version__}"}
    assert "Impersonate: none" in result.splitlines()


def test_fetch_web_preserves_caller_user_agent(impersonation_session_factory):
    fetch_web("https://example.com", impersonate="none", headers={"user-agent": "probe/1"})

    request_kwargs = impersonation_session_factory.return_value.request.call_args.kwargs
    assert request_kwargs["headers"] == {"user-agent": "probe/1"}


def test_fetch_web_rejects_unknown_impersonation(impersonation_session_factory):
    result = fetch_web("https://example.com", impersonate="firefox")

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert "chrome" in result and "none" in result
    impersonation_session_factory.assert_not_called()


def test_fetch_web_definition_declares_impersonation():
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]

    assert "impersonate" in properties
    assert properties["impersonate"]["enum"] == ["chrome", "none"]


@pytest.fixture
def web_response():
    response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com",
        headers={"content-type": "text/html"},
        cookies=Cookies(),
    )
    session = _mock_session(response=response)
    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        yield response


def _body_lines(result: str) -> list[str]:
    return result.split("\n\n", 1)[1].splitlines()[:-1]


def test_fetch_web_parses_html_by_default(web_response):
    web_response.headers = {"content-type": "text/html; charset=utf-8"}
    web_response.text = _HTML_PAGE

    result = fetch_web("https://example.com")

    body_heading, *body_lines = _body_lines(result)
    assert body_lines[0] == "Shop"
    assert "Hello" in body_lines
    assert "Second line" in body_lines
    body = "\n".join(body_lines)
    assert "var x=1" not in body
    assert "color:red" not in body
    text_length = len("Shop\nHello\nSecond line")
    assert body_heading == (
        f"Body ({text_length} chars, text extracted from {len(_HTML_PAGE)} chars of HTML):"
    )


@pytest.mark.parametrize("tag", ["script", "style", "noscript", "template", "svg", "iframe"])
def test_fetch_web_omits_hidden_html(web_response, tag):
    web_response.text = f"<p>keep</p><{tag}>drop-me</{tag}>"

    result = fetch_web("https://example.com")

    body = "\n".join(_body_lines(result)[1:])
    assert "keep" in body
    assert "drop-me" not in body


def test_fetch_web_parses_xhtml(web_response):
    web_response.headers = {"content-type": "application/xhtml+xml"}
    web_response.text = "<p>Hello</p>"

    result = fetch_web("https://example.com")

    assert "<p>" not in "\n".join(_body_lines(result)[1:])


def test_fetch_web_decodes_html_references(web_response):
    web_response.text = "<p>a &amp; b&nbsp;&#169;  c</p>"

    result = fetch_web("https://example.com")

    assert "a & b © c" in _body_lines(result)[1:]


def test_fetch_web_recovers_malformed_html(web_response):
    web_response.text = "<p>one<p>two<div>three</span>"

    result = fetch_web("https://example.com")

    assert isinstance(result, ToolSuccess)
    body_lines = _body_lines(result)[1:]
    assert body_lines == ["one", "two", "three"]
    assert "<" not in "\n".join(body_lines)


@pytest.mark.parametrize(
    "invalid_html",
    [
        pytest.param("<![foo [x]]>", id="unknown-marked-section"),
        pytest.param("&#" + "9" * 5000 + ";", id="oversized-decimal-reference"),
    ],
)
def test_fetch_web_preserves_text_recovered_before_parser_error(web_response, invalid_html):
    web_response.text = f"<p>before</p>{invalid_html}<p>after</p>"

    result = fetch_web("https://example.com")

    assert isinstance(result, ToolSuccess)
    # The oversized reference stops every parser after "before". The unknown marked
    # section stops Python 3.12.9's; newer patch releases (3.12.16, 3.13, 3.14) step
    # over it and also return "after".
    assert _body_lines(result)[1:] in (["before"], ["before", "after"])


def test_fetch_web_truncates_after_html_extraction(web_response):
    text = "a" * 300
    web_response.text = f"<script>{'x' * 5000}</script><p>{text}</p>"

    result = fetch_web("https://example.com", max_content_chars=100)

    _, *body_and_note = _body_lines(result)
    assert body_and_note[:-2] == [text[:100]]
    assert body_and_note[-1] == (
        "[Truncated: the body is 300 characters; showing the first 100 (max_content_chars). "
        "The rest was not saved (no session scratch directory); raise max_content_chars "
        "to get more.]")


def test_fetch_web_preserves_html_when_parse_is_false(web_response):
    web_response.headers = {"content-type": "text/html; charset=utf-8"}
    web_response.text = _HTML_PAGE

    result = fetch_web("https://example.com", parse=False)

    assert _body_lines(result) == [f"Body ({len(_HTML_PAGE)} chars):", _HTML_PAGE]


def test_fetch_web_preserves_json(web_response):
    web_response.headers = {"content-type": "application/json"}
    web_response.text = '{"html": "<p>hi</p>"}'

    result = fetch_web("https://example.com")

    assert _body_lines(result)[1:] == [web_response.text]


def test_fetch_web_preserves_body_without_content_type(web_response):
    web_response.headers = {}
    web_response.text = "<p>Hello</p>"

    result = fetch_web("https://example.com")

    assert _body_lines(result)[1:] == [web_response.text]


def test_fetch_web_definition_declares_parse():
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]

    assert "parse" in properties
    assert properties["parse"]["type"] == "boolean"


@pytest.fixture
def linked_web_response(web_response):
    web_response.url = "https://shop.example/list/page2"
    web_response.text = (
        '<a href="p/1">Item one</a> <a href="https://other.example/x">Ext</a>'
    )
    return web_response


def test_fetch_web_renders_links_relative_to_final_url(linked_web_response):
    result = fetch_web("https://shop.example/go/start", links=True)

    body = "\n".join(_body_lines(result)[1:])
    assert "[Item one](https://shop.example/list/p/1)" in body
    assert "[Ext](https://other.example/x)" in body


def test_fetch_web_keeps_link_text_when_links_are_disabled(linked_web_response):
    result = fetch_web("https://shop.example/go/start", links=False)

    body = "\n".join(_body_lines(result)[1:])
    assert "Item one" in body
    assert "p/1" not in body


def test_fetch_web_keeps_plain_text_for_anchor_without_href(web_response):
    web_response.text = '<a name="top">Top</a>'

    result = fetch_web("https://example.com", links=True)

    body = "\n".join(_body_lines(result)[1:])
    assert "Top" in body
    assert "[" not in body


def test_fetch_web_keeps_text_after_malformed_link(web_response):
    web_response.url = "https://shop.example/list/page2"
    web_response.text = '<a href="http://[bad">Broken</a><p>after</p>'

    result = fetch_web("https://shop.example/list/page2", links=True)

    assert isinstance(result, ToolSuccess)
    assert _body_lines(result)[1:] == ["Broken", "after"]


def test_fetch_web_drops_a_link_with_no_text(web_response):
    """Baseline regression (G22 step 1): an icon link rendered as `[](URL)`."""
    web_response.text = '<p>See <a href="/x"><img src="i.png"></a> now</p>'

    result = fetch_web("https://example.com", links=True)

    assert _body_lines(result)[1:] == ["See now"]


@pytest.mark.parametrize(
    "anchor, text",
    [
        ('<a href="javascript:void(0)">Menu</a>', "Menu"),
        ('<a href=" JavaScript:go()">Go</a>', "Go"),
        ('<a href="java&#9;script:x">Tab</a>', "Tab"),
    ],
    ids=["plain", "case-and-space", "tab-inside-scheme"],
)
def test_fetch_web_keeps_javascript_links_as_text(web_response, anchor, text):
    """Baseline regression (G22 step 1): `javascript:` hrefs were rendered as links."""
    web_response.text = anchor

    result = fetch_web("https://example.com", links=True)

    assert _body_lines(result)[1:] == [text]


def test_fetch_web_definition_declares_links():
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]

    assert "links" in properties
    assert properties["links"]["type"] == "boolean"


def test_fetch_web_defaults_to_get():
    response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com",
        headers={"content-type": "text/plain"},
        text="hello world",
        cookies=Cookies(),
    )
    session = _mock_session(response=response)

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web("https://example.com")

    assert isinstance(result, ToolSuccess)
    assert "Method: GET" in result
    assert "Status: 200 OK" in result
    assert "hello world" in result
    session.request.assert_called_once_with(
        "GET",
        "https://example.com",
        headers=None,
        data=None,
        timeout=60,
        allow_redirects=True,
        impersonate="chrome",
    )


def test_fetch_web_falls_back_to_standard_reason():
    response = Mock(
        status_code=200,
        reason="",
        url="https://example.com",
        headers={"content-type": "text/plain"},
        text="hello world",
        cookies=Cookies(),
    )
    session = _mock_session(response=response)

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web("https://example.com")

    assert "Status: 200 OK" in result


def test_fetch_web_omits_empty_reason_for_unknown_status():
    response = Mock(
        status_code=799,
        reason="",
        url="https://example.com",
        headers={"content-type": "text/plain"},
        text="hello world",
        cookies=Cookies(),
    )
    session = _mock_session(response=response)

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web("https://example.com")

    status_line = next(line for line in result.splitlines() if line.startswith("Status:"))
    assert status_line == "Status: 799"


def test_fetch_web_supports_post_with_body_and_headers():
    response = Mock(
        status_code=201,
        reason="Created",
        url="https://example.com/api",
        headers={"content-type": "application/json"},
        text='{"ok":true}',
        cookies=Cookies(),
    )
    session = _mock_session(response=response)

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web(
            "https://example.com/api",
            method="post",
            headers={"Authorization": "Bearer token"},
            body='{"name":"ayder"}',
        )

    assert isinstance(result, ToolSuccess)
    assert "Method: POST" in result
    session.request.assert_called_once_with(
        "POST",
        "https://example.com/api",
        headers={"Authorization": "Bearer token"},
        data='{"name":"ayder"}',
        timeout=60,
        allow_redirects=True,
        impersonate="chrome",
    )


def test_fetch_web_head_omits_body():
    response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com",
        headers={"content-type": "text/html"},
        text="this should not appear",
        cookies=Cookies(),
    )
    session = _mock_session(response=response)

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web("https://example.com", method="HEAD")

    assert "Body: (omitted for HEAD request)" in result
    assert "this should not appear" not in result


def test_fetch_web_rejects_invalid_method():
    result = fetch_web("https://example.com", method="TRACE")
    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert "method must be one of" in result


def test_fetch_web_handles_request_errors():
    session = _mock_session(side_effect=RequestException("network failure"))

    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        result = fetch_web("https://example.com")

    assert isinstance(result, ToolError)
    assert result.category == "execution"
    assert "Error fetching URL" in result


def test_fetch_web_persists_session_cookies_across_calls():
    """cookies=session keeps cookies across calls in the process-wide jar (G22: was the default)."""
    first_response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com/login",
        headers={"content-type": "text/plain"},
        text="logged in",
        cookies=Cookies({"sessionid": "abc123"}),
    )
    second_response = Mock(
        status_code=200,
        reason="OK",
        url="https://example.com/me",
        headers={"content-type": "text/plain"},
        text="profile",
        cookies=Cookies(),
    )

    first_session = _mock_session(response=first_response)
    second_session = _mock_session(response=second_response)
    first_session.cookies = Cookies({"sessionid": "abc123"})

    with patch(
        "ayder_cli.tools.builtins.web.Session",
        side_effect=[first_session, second_session],
    ) as session_factory:
        fetch_web("https://example.com/login", cookies="session")
        fetch_web("https://example.com/me", cookies="session")

    second_call_kwargs = session_factory.call_args_list[1].kwargs
    persisted_cookies = second_call_kwargs.get("cookies")
    assert isinstance(persisted_cookies, Cookies)
    assert persisted_cookies.get("sessionid") == "abc123"


# --- G22: a local HTTP server, so curl_cffi really sends and stores cookies ---

class _LocalSite:
    """A ThreadingHTTPServer on 127.0.0.1. Paths:
    /set?sid=V[&age=S]  sets `sid=V` (for S seconds);  /expire  expires `sid`;
    /echo        returns `cookie=<the request's Cookie header>`;
    /slow[?expire=1]  signals `slow_started`, then waits for `release` (teardown sets
                 it); with expire=1 its response expires `sid`;
    /big?n=N&lines=L&type=T  returns N characters in L lines as T;
    /bytes?n=N&type=T        returns N bytes 0..255 as T.
    """

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit

        site = self
        self.slow_started = threading.Event()
        self.release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body: bytes, ctype="text/plain", cookie=None):
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    if cookie:
                        self.send_header("Set-Cookie", cookie)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:  # the client gave up (a timeout row): no traceback
                    pass

            def do_GET(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                if parts.path == "/set":
                    age = f"; Max-Age={query['age']}" if "age" in query else ""
                    self._send(b"set", cookie=f"sid={query['sid']}; Path=/{age}")
                elif parts.path == "/expire":
                    self._send(b"expired", cookie="sid=; Max-Age=0; Path=/")
                elif parts.path == "/echo":
                    self._send(f"cookie={self.headers.get('Cookie') or ''}".encode())
                elif parts.path == "/slow":
                    site.slow_started.set()
                    site.release.wait(float(query.get("wait", "10")))
                    expire = "sid=; Max-Age=0; Path=/" if query.get("expire") else None
                    self._send(b"slow", cookie=expire)
                elif parts.path == "/big":
                    n, lines = int(query["n"]), int(query.get("lines", "1"))
                    per = n // lines
                    rows = ["x" * (per - 1) for _ in range(lines - 1)]
                    body = "\n".join(rows + ["y" * (n - (per * (lines - 1)))])
                    self._send(body.encode(), query.get("type", "text/plain"))
                elif parts.path == "/bytes":
                    data = bytes(i % 256 for i in range(int(query["n"])))
                    self._send(data, query["type"])
                else:
                    self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def url(self, path: str) -> str:
        return self.base + path

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    local = _LocalSite()
    yield local
    local.close()


@pytest.fixture
def registries(tmp_path):
    """Two agents' tool registries over one project: A and B."""
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    project = ProjectContext(str(tmp_path))
    return create_default_registry(project), create_default_registry(project)


def _fetch(registry, url, **args):
    return registry.execute("fetch_web", {"url": url, "impersonate": "none", **args})


def _echoed_cookie(result) -> str:
    """The Cookie header the server saw, or the whole result when there was no echo."""
    line = next((ln for ln in str(result).splitlines() if ln.startswith("cookie=")), None)
    return line[len("cookie="):] if line is not None else f"<no echo: {result}>"


# cookies=private is the default, so its rows pass no argument: on the parent they
# run against the old process-wide jar (baseline regression); session rows are new.
_JAR_MODES = pytest.mark.parametrize(
    "jar", [{}, {"cookies": "session"}], ids=["private", "session"])


# --- G22 step 2: cookies = private (default), session or none ---

def test_an_agents_cookies_do_not_reach_another_agent_by_default(site, registries):
    """Baseline regression: one process-wide jar, so B got A's cookie."""
    a, b = registries
    _fetch(a, site.url("/set?sid=a1"))

    assert _echoed_cookie(_fetch(b, site.url("/echo"))) == ""


def test_a_sub_agent_starts_without_the_parents_cookies(site, tmp_path, monkeypatch):
    """Baseline regression: a sub-agent runtime shared the parent's jar."""
    from unittest.mock import MagicMock

    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.application import runtime_factory
    from ayder_cli.core.config import Config
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    project = ProjectContext(str(tmp_path))
    parent = create_default_registry(project)
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda c: MagicMock())
    agent = runtime_factory.create_agent_runtime(
        agent_config=AgentDefinition(name="a", system_prompt="Agent base."),
        parent_config=Config(), project_ctx=project,
        session_tags=frozenset({"core", "http"}),
        process_manager=MagicMock(), permissions={"r", "http"},
    )
    _fetch(parent, site.url("/set?sid=p1"))

    assert _echoed_cookie(_fetch(agent.tool_registry, site.url("/echo"))) == ""


def test_one_agents_cookies_persist_across_its_calls(site, registries):
    """Preservation: an agent's own cookies are sent on its next call."""
    a, _ = registries
    _fetch(a, site.url("/set?sid=a1"))

    assert _echoed_cookie(_fetch(a, site.url("/echo"))) == "sid=a1"


def test_session_cookies_are_shared_between_agents(site, registries):
    """New interface: cookies=session uses one jar for every agent."""
    a, b = registries
    _fetch(a, site.url("/set?sid=s1"), cookies="session")

    assert _echoed_cookie(_fetch(b, site.url("/echo"), cookies="session")) == "sid=s1"


def test_a_private_cookie_never_reaches_the_session_jar(site, registries):
    """New interface: a private cookie stays out of the shared jar."""
    a, b = registries
    _fetch(a, site.url("/set?sid=a1"))

    assert _echoed_cookie(_fetch(b, site.url("/echo"), cookies="session")) == ""


def test_cookies_none_sends_no_stored_cookie(site, registries):
    """New interface: cookies=none sends nothing from the agent's jar."""
    a, _ = registries
    _fetch(a, site.url("/set?sid=a1"))

    assert _echoed_cookie(_fetch(a, site.url("/echo"), cookies="none")) == ""


def test_cookies_none_keeps_no_cookie(site, registries):
    """New interface: a cookie a cookies=none response sets is dropped."""
    a, _ = registries
    _fetch(a, site.url("/set?sid=n1"), cookies="none")

    assert _echoed_cookie(_fetch(a, site.url("/echo"))) == ""
    assert _echoed_cookie(_fetch(a, site.url("/echo"), cookies="session")) == ""


def test_an_unknown_cookies_value_is_refused(site, registries):
    """New interface: the error names the three values."""
    a, _ = registries
    result = _fetch(a, site.url("/echo"), cookies="shared")

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert "cookies must be one of private, session, none" in result


@_JAR_MODES
def test_a_slow_call_does_not_restore_an_old_cookie(site, registries, jar):
    """Baseline regression (review m2): a slow call wrote its whole snapshot back,
    so sid=1 replaced the sid=2 a faster call had set meanwhile."""
    import threading

    a, _ = registries
    _fetch(a, site.url("/set?sid=1"), **jar)
    slow = threading.Thread(target=_fetch, args=(a, site.url("/slow")), kwargs=jar)
    slow.start()
    site.slow_started.wait(5)
    _fetch(a, site.url("/set?sid=2"), **jar)
    site.release.set()
    slow.join(10)

    assert _echoed_cookie(_fetch(a, site.url("/echo"), **jar)) == "sid=2"


@_JAR_MODES
def test_a_slow_call_does_not_delete_a_cookie_refreshed_meanwhile(site, registries, jar):
    """Baseline regression (implementation review m1): the slow call's copy of sid=1
    expired, so its merge deleted the sid=2 a faster call had set meanwhile."""
    import threading
    import time

    a, _ = registries
    _fetch(a, site.url("/set?sid=1&age=1"), **jar)
    slow = threading.Thread(target=_fetch, args=(a, site.url("/slow")), kwargs=jar)
    slow.start()
    site.slow_started.wait(5)
    _fetch(a, site.url("/set?sid=2&age=600"), **jar)
    time.sleep(2.2)  # the slow call's sid=1 is now past its expiry
    site.release.set()
    slow.join(10)

    assert _echoed_cookie(_fetch(a, site.url("/echo"), **jar)) == "sid=2"


@_JAR_MODES
def test_a_deletion_a_slow_call_receives_applies_after_a_refresh(site, registries, jar):
    """Baseline regression (follow-up review n1): the slow call's response deleted
    sid, and the merge kept the sid=2 a faster call had set before it arrived."""
    import threading

    a, _ = registries
    _fetch(a, site.url("/set?sid=1"), **jar)
    slow = threading.Thread(target=_fetch, args=(a, site.url("/slow?expire=1")), kwargs=jar)
    slow.start()
    site.slow_started.wait(5)
    _fetch(a, site.url("/set?sid=2"), **jar)
    site.release.set()
    slow.join(10)

    assert _echoed_cookie(_fetch(a, site.url("/echo"), **jar)) == ""


def test_a_call_to_another_host_keeps_the_jars_cookies(site, registries):
    """Preservation (implementation review n8): a call to localhost deletes nothing
    the jar holds for 127.0.0.1."""
    a, _ = registries
    _fetch(a, site.url("/set?sid=a1"))
    _fetch(a, site.url("/echo").replace("127.0.0.1", "localhost"))

    assert _echoed_cookie(_fetch(a, site.url("/echo"))) == "sid=a1"


@_JAR_MODES
def test_an_expired_cookie_is_removed(site, registries, jar):
    """Baseline regression (review m2): `Max-Age=0` never removed the cookie."""
    a, _ = registries
    _fetch(a, site.url("/set?sid=1"), **jar)
    _fetch(a, site.url("/expire"), **jar)

    assert _echoed_cookie(_fetch(a, site.url("/echo"), **jar)) == ""


def test_fetch_web_definition_states_the_cookie_modes():
    """New interface: the model chooses, so the description says what each value does."""
    definition = TOOL_DEFINITIONS_BY_NAME["fetch_web"]
    cookies = definition.parameters["properties"].get("cookies", {})
    assert cookies.get("enum") == ["private", "session", "none"]
    assert "cookies=private (default) uses this agent's own cookie jar" in definition.description
    assert "cookies=session uses one jar shared by the main agent and every sub-agent" in (
        definition.description)
    assert "cookies=none sends no stored cookies and keeps none" in definition.description


# --- G22 step 3: save_to writes the body to a file in the scratch directory ---

@pytest.fixture
def scratch(tmp_path):
    folder = tmp_path / "scratch"
    folder.mkdir()
    return folder.resolve()


@pytest.fixture
def saver(tmp_path, scratch):
    """The main agent's registry over a project with a session scratch dir."""
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    return create_default_registry(ProjectContext(str(tmp_path / "project"), scratch_dir=scratch))


@pytest.fixture
def page():
    """A faked response: set .headers / .text / .content; .session.request records calls."""
    response = Mock(status_code=200, reason="OK", url="https://example.com/p",
                    headers={"content-type": "text/html"}, cookies=Cookies(), encoding="utf-8")
    session = _mock_session(response=response)
    response.session = session
    with patch("ayder_cli.tools.builtins.web.Session", return_value=session):
        yield response


def _html(page, text):
    page.headers = {"content-type": "text/html"}
    page.text = f"<p>{text}</p>"
    page.content = page.text.encode()


def _save(registry, **args):
    return registry.execute("fetch_web", {"url": "https://example.com/p", **args})


def test_save_to_writes_the_whole_body_and_returns_a_preview(saver, scratch, page):
    """New interface: the body is saved, the result names path, size and a preview."""
    _html(page, "a" * 30000)

    result = _save(saver, save_to="docs/page.txt")

    target = scratch / "docs" / "page.txt"
    assert f"Saved 30000 characters (30000 bytes) to {target}." in result
    assert target.read_text() == "a" * 30000
    assert "a" * 500 + "\n[Preview: the first 500 of 30000 characters (preview_chars).]" in result
    assert "a" * 501 not in result


def test_save_to_accepts_an_absolute_path_inside_scratch(saver, scratch, page):
    """New interface: agents see the scratch path, so they may pass it whole."""
    _html(page, "hello")

    result = _save(saver, save_to=str(scratch / "abs.txt"))

    assert f"Saved 5 characters (5 bytes) to {scratch / 'abs.txt'}." in result
    assert (scratch / "abs.txt").read_text() == "hello"


def _refusal_cases(tmp_path, scratch):
    (scratch / "dir").mkdir()
    (scratch / "f.txt").write_text("file")
    (tmp_path / "out").mkdir()
    (scratch / "link").symlink_to(tmp_path / "out")
    (scratch / "old.txt").write_text("old")
    outside = f"save_to writes only inside the session scratch directory {scratch}"
    return {
        "dotdot": ({"save_to": "../x.txt"}, outside),
        "absolute-outside": ({"save_to": str(tmp_path / "x.txt")}, outside),
        "symlink-out": ({"save_to": "link/x.txt"}, outside),
        "tilde": ({"save_to": "~/x.txt"}, "save_to must not start with ~"),
        "empty": ({"save_to": "  "}, "save_to must be a file path"),
        "trailing-slash": ({"save_to": "docs/"}, "names a folder, not a file"),
        "existing-dir": ({"save_to": "dir"}, "names a folder, not a file"),
        "file-as-parent": ({"save_to": "f.txt/x.txt"}, "which is a file, not a folder"),
        "exists": ({"save_to": "old.txt"},
                   f"save_to {scratch / 'old.txt'} already exists; pass overwrite=true"),
        "head": ({"save_to": "h.txt", "method": "HEAD"}, "HEAD has no body"),
    }


@pytest.mark.parametrize("case", ["dotdot", "absolute-outside", "symlink-out", "tilde", "empty",
                                  "trailing-slash", "existing-dir", "file-as-parent", "exists",
                                  "head"])
def test_a_refused_save_to_makes_no_request(saver, scratch, page, tmp_path, case):
    """New interface: each refusal names its reason, before any request is sent."""
    args, reason = _refusal_cases(tmp_path, scratch)[case]
    _html(page, "body")

    result = _save(saver, **args)

    assert isinstance(result, ToolError) and result.category == "validation"
    assert reason in result
    page.session.request.assert_not_called()
    assert (scratch / "old.txt").read_text() == "old"
    assert not (tmp_path / "x.txt").exists() and not (tmp_path / "out" / "x.txt").exists()


def test_save_to_outside_scratch_hints_how_to_keep_the_file(saver, scratch, page, tmp_path):
    """New interface (user): the refusal says what to do instead."""
    _html(page, "body")

    result = _save(saver, save_to=str(tmp_path / "project" / "keep.txt"))

    assert ("Use a path inside it; to keep the file in the project, copy it there "
            "with file_editor afterwards.") in result
    page.session.request.assert_not_called()


def test_save_to_without_a_scratch_dir_is_refused_with_a_hint(tmp_path, page):
    """New interface (user): no scratch dir, no save, and the hint names the inline way."""
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    registry = create_default_registry(ProjectContext(str(tmp_path)))
    _html(page, "body")

    result = _save(registry, save_to="x.txt")

    assert ("save_to needs the session scratch directory, and this session has none. "
            "Call again without save_to to get the body inline.") in result
    page.session.request.assert_not_called()


def test_overwrite_replaces_an_existing_file(saver, scratch, page):
    """New interface: overwrite=true replaces the file."""
    (scratch / "old.txt").write_text("old")
    _html(page, "new")

    result = _save(saver, save_to="old.txt", overwrite=True)

    assert (scratch / "old.txt").read_text() == "new"
    assert "Saved 3 characters" in result


def test_a_failed_overwrite_leaves_the_old_file(saver, scratch, page):
    """New interface: the temp file can't be created, so the old file stays and the
    body comes back inline with the error."""
    (scratch / "ro").mkdir()
    (scratch / "ro" / "old.txt").write_text("old")
    (scratch / "ro").chmod(0o500)
    _html(page, "new body")
    try:
        result = _save(saver, save_to="ro/old.txt", overwrite=True)
    finally:
        (scratch / "ro").chmod(0o700)

    assert (scratch / "ro" / "old.txt").read_text() == "old"
    assert "Not saved:" in result and "new body" in result


def test_a_file_that_appears_before_the_write_is_not_overwritten(saver, scratch, page):
    """New interface: the write is exclusive, so a file created during the request
    survives, and the body comes back inline with the error."""
    _html(page, "fetched")
    page.session.request.side_effect = lambda *a, **k: (
        (scratch / "race.txt").write_text("theirs"), page)[1]

    result = _save(saver, save_to="race.txt")

    assert "Not saved:" in result and "fetched" in result
    assert (scratch / "race.txt").read_text() == "theirs"


def test_preview_chars_zero_shows_no_preview(saver, scratch, page):
    """New interface: preview_chars=0 leaves only the saved line."""
    _html(page, "secret text")

    result = _save(saver, save_to="p.txt", preview_chars=0)

    assert "Saved 11 characters" in result
    assert "secret text" not in result


def test_parse_false_saves_the_raw_html_bytes(saver, scratch, page):
    """New interface: with no extraction the file holds the response's bytes."""
    _html(page, "hello")

    result = _save(saver, save_to="raw.html", parse=False)

    assert f"Saved 12 characters (12 bytes) to {scratch / 'raw.html'}." in result
    assert (scratch / "raw.html").read_bytes() == b"<p>hello</p>"


def test_a_binary_body_is_saved_byte_for_byte(saver, scratch, page):
    """New interface (review m3): an image is saved as received, with no preview."""
    data = bytes(i % 256 for i in range(1024))
    page.headers = {"content-type": "image/png"}
    page.content = data
    page.text = data.decode("utf-8", errors="replace")

    result = _save(saver, save_to="i.png")

    assert f"Saved 1024 bytes to {scratch / 'i.png'}." in result
    assert (scratch / "i.png").read_bytes() == data
    assert "�" not in result


def test_a_sub_agent_saves_into_its_own_scratch_dir(tmp_path, page, monkeypatch):
    """New interface (review m4): a relative save_to resolves against the agent's own
    directory, so it doesn't collide with the main agent's; an absolute path into
    the session scratch is still accepted."""
    from unittest.mock import MagicMock

    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.application import runtime_factory
    from ayder_cli.core.config import Config
    from ayder_cli.core.context import ProjectContext, new_scratch_dir
    from ayder_cli.tools.registry import create_default_registry

    session = new_scratch_dir(tmp_path).resolve()
    project = ProjectContext(str(tmp_path), scratch_dir=session)
    main = create_default_registry(project)
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda c: MagicMock())
    agent = runtime_factory.create_agent_runtime(
        agent_config=AgentDefinition(name="a", system_prompt="Agent base."),
        parent_config=Config(), project_ctx=project,
        session_tags=frozenset({"core", "http"}),
        process_manager=MagicMock(), permissions={"r", "http"},
    ).tool_registry
    _html(page, "body")

    main_result = _save(main, save_to="a.txt")
    agent_result = _save(agent, save_to="a.txt")
    shared_result = _save(agent, save_to=str(session / "shared.txt"))

    assert "Saved" in main_result and "Saved" in agent_result and "Saved" in shared_result
    assert (session / "a.txt").read_text() == "body"
    agent_dirs = [d for d in session.iterdir() if d.name.startswith("agent-a-")]
    assert len(agent_dirs) == 1 and (agent_dirs[0] / "a.txt").read_text() == "body"
    assert (session / "shared.txt").read_text() == "body"


def test_fetch_web_definition_declares_the_save_parameters():
    """New interface: the model sees save_to, overwrite and preview_chars."""
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]
    assert properties.get("save_to", {}).get("type") == "string"
    assert properties.get("overwrite", {}).get("type") == "boolean"
    assert properties.get("preview_chars", {}).get("type") == "integer"


# --- G22 step 4: an over-cap body is saved to scratch, not truncated ---

def _spill_path(result) -> Path:
    import re

    match = re.search(r"Saved in full to (\S+) \(\d+ bytes\)\.", str(result))
    assert match, f"no spill in: {str(result)[:300]}"
    return Path(match.group(1))


def _spilled(scratch):
    folder = scratch / "fetch_web"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def test_an_over_cap_body_is_saved_and_read_back_with_read_file(saver, scratch, site):
    """Baseline regression: the body was cut to max_content_chars and the rest lost.
    Lines within read_file's 2,000-character cut: read_file returns them whole."""
    result = _save(saver, url=site.url("/big?n=50000&lines=500"), max_content_chars=20000)

    assert "Body: 50000 characters, more than max_content_chars (20000). Saved in full to " in result
    assert "Read it with read_file, or raise max_content_chars to get it inline." in result
    assert "x" * 100 not in result
    path = _spill_path(result)
    assert path.parent == scratch / "fetch_web" and path.suffix == ".txt"
    assert f"({path.stat().st_size} bytes)" in result
    read = saver.execute("read_file", {"file_path": str(path)})
    assert str(read).count("x" * 99) == 499 and "chars]" not in str(read)


def test_a_spilled_single_line_body_points_past_read_files_line_cut(saver, scratch, site):
    """Baseline regression (review M1): read_file shows 2,000 characters of a line, so
    a one-line body's hint names its longest line and bash."""
    result = _save(saver, url=site.url("/big?n=50000&type=application/json"),
                   max_content_chars=20000)

    assert ("Its longest line is 50000 characters, and read_file shows the first 2,000 of "
            "each line; read it with bash (e.g. head -c, jq) or raise max_content_chars "
            "to get it inline.") in result
    assert _spill_path(result).suffix == ".json"


def test_a_body_over_the_loops_result_limit_is_saved(saver, scratch, site):
    """Baseline regression (review m1): under max_content_chars but over the loop's
    65,535-character cap, the loop cut the result and nothing was saved."""
    result = _save(saver, url=site.url("/big?n=200000&lines=200"), max_content_chars=200000)

    assert "Body: 200000 characters, more than the room left in this result (" in result
    assert "It is too long to return inline at any max_content_chars." in result
    assert "raise max_content_chars" not in result
    assert _spill_path(result).stat().st_size == 200000
    assert len(str(result)) < 65535


def test_a_spilled_binary_body_keeps_its_bytes(saver, scratch, site):
    """Baseline regression (review m3): a PDF over the cap is spilled as received."""
    result = _save(saver, url=site.url("/bytes?n=30000&type=application/pdf"),
                   max_content_chars=20000)

    path = _spill_path(result)
    assert path.suffix == ".pdf"
    assert path.read_bytes() == bytes(i % 256 for i in range(30000))


@pytest.mark.parametrize(
    "content_type, parse, suffix, saved",
    [("application/json", True, ".json", "raw"),
     ("text/html", True, ".txt", "text"),
     ("text/html", False, ".html", "raw")],
    ids=["json", "html-extracted", "html-raw"],
)
def test_the_spill_file_type_follows_the_body(saver, scratch, page, content_type, parse,
                                              suffix, saved):
    """Baseline regression: extracted text spills as .txt, a raw body as its type."""
    page.headers = {"content-type": content_type}
    page.text = "<p>" + "a" * 30000 + "</p>"
    page.content = page.text.encode()

    result = _save(saver, parse=parse, max_content_chars=20000)

    path = _spill_path(result)
    assert path.suffix == suffix
    assert path.read_text() == ("a" * 30000 if saved == "text" else page.text)


def test_two_spills_in_one_second_get_distinct_names(saver, scratch, page, monkeypatch):
    """Baseline regression: the second spill in the same second ends in -2."""
    from datetime import datetime

    # The spill names come from web._now; fixing the clock puts both in one second.
    monkeypatch.setattr(web, "_now", lambda: datetime(2026, 12, 4, 15, 30, 12), raising=False)
    _html(page, "a" * 30000)

    first = _spill_path(_save(saver, max_content_chars=20000))
    second = _spill_path(_save(saver, max_content_chars=20000))

    assert (first.name, second.name) == ("20261204-153012.txt", "20261204-153012-2.txt")


def test_a_spill_folder_leading_out_of_scratch_is_not_used(saver, scratch, page, tmp_path):
    """Baseline regression (review n5): <scratch>/fetch_web as a symlink out of scratch."""
    (tmp_path / "elsewhere").mkdir()
    (scratch / "fetch_web").symlink_to(tmp_path / "elsewhere")
    _html(page, "a" * 30000)

    result = _save(saver, max_content_chars=20000)

    assert "The rest was not saved (" in result and "resolves outside" in result
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_without_a_scratch_dir_the_body_is_truncated_and_says_so(tmp_path, page):
    """Baseline regression: no scratch dir, so the first max_content_chars inline and a
    message naming the limit, its parameter and why the rest wasn't saved."""
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    registry = create_default_registry(ProjectContext(str(tmp_path)))
    _html(page, "a" * 30000)

    result = _save(registry, max_content_chars=20000)

    assert "a" * 20000 in result and "a" * 20001 not in result
    assert ("[Truncated: the body is 30000 characters; showing the first 20000 "
            "(max_content_chars). The rest was not saved (no session scratch directory); "
            "raise max_content_chars to get more.]") in result


def test_a_spill_holds_the_extracted_text(saver, scratch, page):
    """Baseline regression: the spill file holds the text, not the HTML around it."""
    text = "a" * 300
    page.text = f"<script>{'x' * 5000}</script><p>{text}</p>"
    page.content = page.text.encode()

    result = _save(saver, max_content_chars=100)

    assert _spill_path(result).read_text() == text


def test_a_sub_agent_spills_into_its_own_scratch_dir(tmp_path, page, monkeypatch):
    """Baseline regression (review m4): an agent's spill goes to <its dir>/fetch_web."""
    from unittest.mock import MagicMock

    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.application import runtime_factory
    from ayder_cli.core.config import Config
    from ayder_cli.core.context import ProjectContext, new_scratch_dir

    session = new_scratch_dir(tmp_path).resolve()
    project = ProjectContext(str(tmp_path), scratch_dir=session)
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda c: MagicMock())
    agent = runtime_factory.create_agent_runtime(
        agent_config=AgentDefinition(name="a", system_prompt="Agent base."),
        parent_config=Config(), project_ctx=project,
        session_tags=frozenset({"core", "http"}),
        process_manager=MagicMock(), permissions={"r", "http"},
    ).tool_registry
    _html(page, "a" * 30000)

    path = _spill_path(_save(agent, max_content_chars=20000))

    assert path.parent.name == "fetch_web"
    assert path.parent.parent.parent == session and path.parent.parent.name.startswith("agent-a-")


def test_a_body_under_the_cap_is_inline_and_saves_nothing(saver, scratch, page):
    """Preservation: under the cap, the body is inline and no file is written."""
    _html(page, "short body")

    result = _save(saver)

    assert "short body" in result and "Saved" not in result and "Truncated" not in result
    assert _spilled(scratch) == []


# --- G22 step 5: timeout default 60 s, its message names the limit, Elapsed line ---

def test_a_timeout_names_its_limit_and_parameter(site, registries):
    """Baseline regression: the timeout came back as curl's own text."""
    a, _ = registries

    result = _fetch(a, site.url("/slow?wait=5"), timeout_seconds=1)

    assert isinstance(result, ToolError) and result.category == "execution"
    assert result == ("Error fetching URL: the request did not finish within 1 seconds "
                      "(timeout_seconds). Raise timeout_seconds to wait longer.")


def test_the_result_shows_the_elapsed_time(site, registries):
    """Baseline regression: the result said nothing about how long the fetch took."""
    a, _ = registries

    result = _fetch(a, site.url("/slow?wait=1"), timeout_seconds=5)

    elapsed = next((ln for ln in str(result).splitlines() if ln.startswith("Elapsed: ")), None)
    assert elapsed is not None and elapsed.endswith(" s"), result
    assert float(elapsed.split()[1]) >= 1.0
    lines = str(result).splitlines()
    assert lines.index(elapsed) == next(i for i, ln in enumerate(lines) if ln.startswith("Status:")) + 1


def test_fetch_web_definition_says_the_timeout_default_is_60():
    """Baseline regression: the default was 30 seconds."""
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]
    assert "(default: 60)" in properties["timeout_seconds"]["description"]


# --- G22 implementation review: what a saved body holds and what the result says ---

_LATIN1 = "\n".join(["é" * 99] * 300)


def _latin1(page):
    page.headers = {"content-type": "text/plain; charset=iso-8859-1"}
    page.text = _LATIN1
    page.content = _LATIN1.encode("latin-1")
    page.encoding = "iso-8859-1"


def test_a_binary_spill_points_to_bash_not_read_file(saver, scratch, site):
    """Baseline regression (implementation review m2): a PDF's hint said read_file,
    which refuses it, and raising max_content_chars, which returns U+FFFD."""
    result = _save(saver, url=site.url("/bytes?n=30000&type=application/pdf"),
                   max_content_chars=20000)

    assert "Body: 30000 bytes of application/pdf, which is not UTF-8 text." in result
    assert "read_file cannot open it; inspect it with bash (e.g. file, xxd)." in result
    assert "Read it with read_file" not in result
    assert "raise max_content_chars" not in result
    _spill_path(result)


def test_a_spill_of_text_in_another_charset_is_utf8(saver, scratch, page):
    """Baseline regression (implementation review m2): an iso-8859-1 body was spilled
    as received, and read_file refused the file."""
    _latin1(page)

    result = _save(saver, max_content_chars=20000)

    path = _spill_path(result)
    assert path.read_bytes().decode("utf-8", errors="replace") == _LATIN1
    assert f"Body: {len(_LATIN1)} characters, more than max_content_chars (20000)." in result
    read = saver.execute("read_file", {"file_path": str(path)})
    assert isinstance(read, ToolSuccess) and "é" * 99 in str(read)


def test_save_to_writes_text_in_another_charset_as_utf8(saver, scratch, page):
    """Baseline regression (implementation review m2): save_to kept the iso-8859-1
    bytes, so read_file refused the saved file."""
    _latin1(page)

    result = _save(saver, save_to="l.txt")

    data = (scratch / "l.txt").read_bytes()
    assert data.decode("utf-8", errors="replace") == _LATIN1
    assert f"Saved {len(_LATIN1)} characters ({len(data)} bytes) to {scratch / 'l.txt'}." in result


def test_a_body_just_under_65535_names_the_room_left(saver, scratch, site):
    """Baseline regression (implementation review n1): a 64,000-character body was
    said to be over the 65,535-character result limit."""
    result = _save(saver, url=site.url("/big?n=64000&lines=64"), max_content_chars=1000000)

    assert "Body: 64000 characters, more than the room left in this result (" in result
    assert "65,535" not in result
    _spill_path(result)


def test_without_a_scratch_dir_a_long_body_says_raising_the_cap_helps(tmp_path, page):
    """Baseline regression (implementation review n2): nested parentheses, and no
    "raise max_content_chars" though raising it returns more."""
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    registry = create_default_registry(ProjectContext(str(tmp_path)))
    _html(page, "a" * 100000)

    result = _save(registry)

    assert ("[Truncated: the body is 100000 characters; showing the first 20000 "
            "(max_content_chars). The rest was not saved (no session scratch directory); "
            "raise max_content_chars to get more.]") in result


def test_the_hint_counts_lines_as_read_file_does(saver, scratch, page):
    """Baseline regression (implementation review n3): form feeds split lines for the
    hint but not for read_file, so the hint said read_file for a 57,000-character line."""
    page.headers = {"content-type": "text/plain"}
    page.text = ("a" * 1899 + "\x0c") * 30
    page.content = page.text.encode()

    result = _save(saver, max_content_chars=20000)

    assert "Its longest line is 57000 characters" in result
    assert "Read it with read_file" not in result


def test_a_failed_save_of_a_long_body_truncates_and_names_the_failure(saver, scratch, page):
    """Preservation (implementation review n8): save_to fails, so the body is cut to
    max_content_chars and both messages give the reason."""
    folder = scratch / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    _html(page, "a" * 30000)
    try:
        result = _save(saver, save_to="ro/out.txt", max_content_chars=20000)
    finally:
        folder.chmod(0o700)

    assert "Not saved: [Errno 13] Permission denied" in result
    assert "The rest was not saved ([Errno 13] Permission denied" in result
    assert "a" * 20000 in result and "a" * 20001 not in result


def test_fetch_web_definition_says_a_longer_body_is_saved():
    """New interface (implementation review n6): max_content_chars no longer only cuts."""
    properties = TOOL_DEFINITIONS_BY_NAME["fetch_web"].parameters["properties"]
    assert "a longer body is saved to a file" in properties["max_content_chars"]["description"]


# --- G22 implementation review: refusals that come before the request ---

def test_a_save_to_name_too_long_for_the_disk_is_refused_with_a_hint(saver, scratch, page):
    """Baseline regression (implementation review n4): a raw "[Errno 63] File name
    too long" execution error, with no hint."""
    _html(page, "body")

    result = _save(saver, save_to="a" * 300 + ".txt")

    assert isinstance(result, ToolError) and result.category == "validation"
    assert "File name too long" in result and "choose another path" in result
    page.session.request.assert_not_called()


@pytest.mark.parametrize("value", [2.5, 63536, True], ids=["fraction", "over-room", "bool"])
def test_a_preview_chars_that_cannot_be_shown_is_refused_before_saving(
    saver, scratch, page, value
):
    """Baseline regression (implementation review n5): 2.5 saved the file and then
    failed, so the retry was refused as "already exists"; 63,536 gave a result the
    loop cut."""
    _html(page, "a" * 70000)

    result = _save(saver, save_to="p.txt", preview_chars=value)

    assert isinstance(result, ToolError) and result.category == "validation"
    assert "preview_chars must be a whole number from 0 to 63,535" in result
    assert not (scratch / "p.txt").exists()
    page.session.request.assert_not_called()


def test_the_largest_preview_fits_in_one_result(saver, scratch, page):
    """Preservation (implementation review n5): preview_chars=63,535 returns a result
    under the loop's 65,535-character cap."""
    _html(page, "a" * 70000)

    result = _save(saver, save_to="p.txt", preview_chars=63535)

    assert "Saved 70000 characters" in result
    assert len(str(result)) <= 65535



# --- G22 follow-up review: text that does not decode in its charset keeps its bytes ---

_BYTES = bytes(i % 256 for i in range(30000))


@pytest.mark.parametrize("ctype", ["text/csv", "text/plain; charset=utf-8"],
                         ids=["no-charset", "wrong-charset"])
def test_save_to_keeps_the_bytes_of_text_that_does_not_decode(saver, scratch, site, ctype):
    """Baseline regression (follow-up review m1): every byte that did not decode was
    saved as U+FFFD, and the bytes received were lost."""
    from urllib.parse import quote

    result = _save(saver, url=site.url(f"/bytes?n=30000&type={quote(ctype)}"), save_to="t.csv")

    assert (scratch / "t.csv").read_bytes() == _BYTES
    assert f"Saved 30000 bytes to {scratch / 't.csv'}." in result


def test_a_spill_keeps_the_bytes_of_text_that_does_not_decode(saver, scratch, site):
    """Baseline regression (follow-up review m1): the spill held U+FFFD and said
    read_file."""
    result = _save(saver, url=site.url("/bytes?n=30000&type=text/plain"), max_content_chars=20000)

    assert _spill_path(result).read_bytes() == _BYTES
    assert "Body: 30000 bytes of text/plain, which is not UTF-8 text." in result


def test_an_undeclared_body_that_is_not_utf8_spills_as_bin(saver, scratch, page):
    """Baseline regression (follow-up review n2): it spilled as .txt while the result
    said it was not UTF-8 text."""
    page.headers = {}
    page.content = _BYTES
    page.text = _BYTES.decode("utf-8", errors="replace")

    result = _save(saver, max_content_chars=20000)

    path = _spill_path(result)
    assert path.suffix == ".bin" and path.read_bytes() == _BYTES

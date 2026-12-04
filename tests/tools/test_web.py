"""Tests for web fetching tool."""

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
    assert body_and_note[-1] == "[Content truncated to 100 characters.]"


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
        timeout=30,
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
        timeout=30,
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
    /set?sid=V   sets `sid=V`;  /expire  expires `sid`;
    /echo        returns `cookie=<the request's Cookie header>`;
    /slow        signals `slow_started`, then waits for `release` (teardown sets it);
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
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:  # the client gave up (a timeout row)
                    pass

            def do_GET(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                if parts.path == "/set":
                    self._send(b"set", cookie=f"sid={query['sid']}; Path=/")
                elif parts.path == "/expire":
                    self._send(b"expired", cookie="sid=; Max-Age=0; Path=/")
                elif parts.path == "/echo":
                    self._send(f"cookie={self.headers.get('Cookie') or ''}".encode())
                elif parts.path == "/slow":
                    site.slow_started.set()
                    site.release.wait(float(query.get("wait", "10")))
                    self._send(b"slow")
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

    from ayder_cli.agents.config import AgentConfig
    from ayder_cli.application import runtime_factory
    from ayder_cli.core.config import Config
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    project = ProjectContext(str(tmp_path))
    parent = create_default_registry(project)
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda c: MagicMock())
    agent = runtime_factory.create_agent_runtime(
        agent_config=AgentConfig(name="a", system_prompt="Agent base."),
        parent_config=Config(), project_ctx=project,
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

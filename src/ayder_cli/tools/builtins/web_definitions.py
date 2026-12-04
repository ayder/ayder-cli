"""
Tool definitions for web operations.

Tools: fetch_web
"""

from typing import Tuple

from ..definition import ToolDefinition, parallel_safe_when

TOOL_DEFINITIONS: Tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="fetch_web",
        description=(
            "Fetch a URL over HTTP(S) and return response details and text content. "
            "HTML is returned as extracted text; parse=false returns the raw body "
            "and links=true keeps link URLs. impersonate=chrome sends a Chrome "
            "browser identity, impersonate=none a plain client identity. "
            "cookies=private (default) uses this agent's own cookie jar: cookies "
            "persist across this agent's fetch_web calls and are not shared with "
            "other agents. cookies=session uses one jar shared by the main agent "
            "and every sub-agent in this ayder process; use it to reuse cookies "
            "another agent obtained, such as a login. cookies=none sends no stored "
            "cookies and keeps none. save_to writes the body to a file in your scratch "
            "directory (a relative path, or an absolute one inside the session scratch "
            "directory) and returns a preview; overwrite=true replaces an existing file."
        ),
        description_template="Web URL '{url}' will be fetched with method '{method}'",
        tags=("http",),
        func_ref="ayder_cli.tools.builtins.web:fetch_web",
        parameters={
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Target URL to fetch (must start with http:// or https://)",
                },
                "method": {
                    "type": "string",
                    "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                    "description": "HTTP method to use (default: GET)",
                },
                "headers": {
                    "type": "object",
                    "description": "Optional request headers as key-value pairs",
                    "additionalProperties": {"type": "string"},
                },
                "body": {
                    "type": "string",
                    "description": "Optional raw request body (commonly used with POST/PUT/PATCH)",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Request timeout in seconds (default: 60)",
                },
                "max_content_chars": {
                    "type": "integer",
                    "description": (
                        "Maximum number of response body characters to return inline; a "
                        "longer body is saved to a file in the scratch directory and the "
                        "result gives its path (default: 20000)"
                    ),
                },
                "follow_redirects": {
                    "type": "boolean",
                    "description": "Whether to follow HTTP redirects (default: true)",
                },
                "impersonate": {
                    "type": "string",
                    "enum": ["chrome", "none"],
                    "description": "Chrome profile or no profile (default: chrome).",
                },
                "parse": {
                    "type": "boolean",
                    "description": "Extract readable text from HTML (default: true).",
                },
                "links": {
                    "type": "boolean",
                    "description": "Include link URLs in extracted text (default: false).",
                },
                "cookies": {
                    "type": "string",
                    "enum": ["private", "session", "none"],
                    "description": "Cookie jar: private (default), session or none.",
                },
                "save_to": {
                    "type": "string",
                    "description": "File to write the body to, in your scratch directory.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Replace an existing save_to file (default: false).",
                },
                "preview_chars": {
                    "type": "integer",
                    "description": "Characters of a saved body to show (default: 500).",
                },
            },
            "required": ["url"],
        },
        permission="http",
        parallel_safe=parallel_safe_when("method", "GET", "HEAD", "OPTIONS", default="GET"),
        safe_mode_blocked=True,
    ),
)

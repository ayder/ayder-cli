"""
Tool definitions for search operations.

Tools: search_codebase, get_project_structure
"""

from typing import Tuple

from ..definition import ToolDefinition

TOOL_DEFINITIONS: Tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="search_codebase",
        tags=("core",),
        func_ref="ayder_cli.tools.builtins.search:search_codebase",
        description=(
            "Search file contents line by line with a Python regex (lookarounds "
            "and backreferences work). Hidden and gitignored files are skipped "
            "unless include_hidden / include_ignored. Scope with 'directory' "
            "(a directory or a single file) and/or a 'file_pattern' glob."
        ),
        description_template="Codebase will be searched for pattern '{pattern}'",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regex pattern to search for. Patterns starting with '-' (e.g. '-> str') are safe.",
                },
                "literal": {
                    "type": "boolean",
                    "description": "Take the pattern verbatim, not as a regex (e.g. 'a.b[0]('). Default: false.",
                },
                "file_pattern": {
                    "type": "string",
                    "description": (
                        "Optional glob filter. 'core.py' matches that filename in "
                        "any directory; 'src/core.py' is that path from the project "
                        "root; '*.py' filters by extension; 'src/**/*.py' scopes a "
                        "subtree; a leading '!' excludes (e.g. '!*.md'). Ignored "
                        "when 'directory' is a single file."
                    ),
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Whether the search is case-sensitive (default: true)",
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Context lines around each match, shown only with output_format 'full' (default: 0).",
                },
                "max_line_chars": {
                    "type": "integer",
                    "description": "Cut each shown line to about this many characters around its match, marking the cut with '… [+N chars]' ('full' only). 0 (default) shows lines whole.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matches shown for 'full'/'locations' output (default: 50). The output says so when results are truncated.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Skip this many matches before showing max_results, in path then line order ('full' and 'locations' only). The truncation notice gives the next offset. Default: 0.",
                },
                "directory": {
                    "type": "string",
                    "description": "Directory or single file to search (default: '.'). E.g. 'src' or 'src/core.py'.",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Also search hidden files and folders (names starting with '.'). Default: false.",
                },
                "include_ignored": {
                    "type": "boolean",
                    "description": "Also search files that .gitignore excludes. Default: false.",
                },
                "output_format": {
                    "type": "string",
                    "enum": ["full", "files_only", "count", "locations"],
                    "description": (
                        "Output format: 'full' (default, matching lines), "
                        "'files_only' (file paths only), 'count' (match counts "
                        "per file), 'locations' (file and line numbers, no content "
                        "— cheapest way to see exactly where matches are)"
                    ),
                },
            },
            "required": ["pattern"],
        },
        permission="r",
        parallel_safe=True,
        path_parameters=("directory",),
    ),
    ToolDefinition(
        name="get_project_structure",
        description=(
            "Generate a tree-style project structure summary. Hidden and "
            "gitignored entries are skipped (the same skip rules as search_codebase)."
        ),
        description_template="Project structure will be displayed",
        tags=("core",),
        func_ref="ayder_cli.tools.builtins.utils_tools:get_project_structure",
        parameters={
            "type": "object",
            "properties": {
                "max_depth": {
                    "type": "integer",
                    "description": "Maximum directory depth to display (default: 3)",
                },
            },
        },
        permission="r",
        parallel_safe=True,
    ),
)
"""file_editor names the parameters that are missing, and points away from a
parameter that belongs to another operation (spec S2, 2.5.11)."""

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.tools.builtins.filesystem import file_editor


@pytest.fixture
def project_context(tmp_path):
    return ProjectContext(str(tmp_path))


@pytest.fixture
def target(tmp_path):
    f = tmp_path / "notes.md"
    f.write_text("one\ntwo\n")
    return f


def _edit(project_context, target, operation, **kwargs):
    return file_editor(project_context, str(target), operation, **kwargs)


class TestMissingParametersNameThemselves:
    """Step 6. Baseline regression: the parent names both of a pair, in other wording."""

    @pytest.mark.parametrize("operation, kwargs, expected", [
        ("replace", {"old_string": "one"},
         "Error: 'replace' requires 'new_string' (missing)."),
        ("replace", {"new_string": "uno"},
         "Error: 'replace' requires 'old_string' (missing)."),
        ("replace", {},
         "Error: 'replace' requires 'old_string' and 'new_string' (missing)."),
        ("insert", {"line_number": 1},
         "Error: 'insert' requires 'content' (missing)."),
        ("insert", {"content": "x"},
         "Error: 'insert' requires 'line_number' (missing)."),
        ("insert", {},
         "Error: 'insert' requires 'line_number' and 'content' (missing)."),
        ("write", {}, "Error: 'write' requires 'content' (missing)."),
        ("append", {}, "Error: 'append' requires 'content' (missing)."),
        ("delete", {}, "Error: 'delete' requires 'line_number' (missing)."),
    ], ids=[
        "replace-new", "replace-old", "replace-both", "insert-content",
        "insert-line", "insert-both", "write", "append", "delete",
    ])
    def test_message_names_only_what_is_missing(
        self, project_context, target, operation, kwargs, expected
    ):
        result = _edit(project_context, target, operation, **kwargs)
        assert result == expected
        assert isinstance(result, ToolError) and result.category == "validation"
        assert target.read_text() == "one\ntwo\n"


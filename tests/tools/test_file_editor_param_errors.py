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



class TestMisplacedParameterHint:
    """Step 7. Baseline regression: the parent says nothing about the misplaced text."""

    def test_content_sent_to_replace(self, project_context, target):
        result = _edit(project_context, target, "replace", old_string="one", content="uno")
        assert result == (
            "Error: 'replace' requires 'new_string' (missing). "
            "'content' is not used by 'replace'; pass the new text as 'new_string'."
        )

    @pytest.mark.parametrize("operation, kwargs", [
        ("write", {}), ("append", {}), ("insert", {"line_number": 1}),
    ], ids=["write", "append", "insert"])
    def test_new_string_sent_instead_of_content(
        self, project_context, target, operation, kwargs
    ):
        result = _edit(project_context, target, operation, new_string="x", **kwargs)
        assert result == (
            f"Error: '{operation}' requires 'content' (missing). "
            f"'new_string' is not used by '{operation}'; use 'content'."
        )

    def test_unused_parameter_is_ignored_when_nothing_is_missing(
        self, project_context, target
    ):
        """Preservation (D2): an extra old_string on write still writes."""
        result = _edit(project_context, target, "write", content="new\n", old_string="one")
        assert result.is_success, result
        assert target.read_text() == "new\n"

    def test_empty_stand_in_still_earns_the_hint(self, project_context, target):
        """Preservation: "" is a value, so content="" still stands in for new_string."""
        result = _edit(project_context, target, "replace", old_string="one", content="")
        assert result == (
            "Error: 'replace' requires 'new_string' (missing). "
            "'content' is not used by 'replace'; pass the new text as 'new_string'."
        )

    def test_hint_only_for_the_missing_parameters_stand_in(self, project_context, target):
        """Preservation: new_string is present, so content gets no hint."""
        result = _edit(project_context, target, "replace", new_string="", content="spare")
        assert result == "Error: 'replace' requires 'old_string' (missing)."

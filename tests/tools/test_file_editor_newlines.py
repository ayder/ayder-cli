"""file_editor and line endings (spec S4, S5, 2.5.11)."""

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.builtins.filesystem import file_editor

MARKER = "\\ No newline at end of file"


@pytest.fixture
def project_context(tmp_path):
    return ProjectContext(str(tmp_path))


def _body(result):
    """The diff rows after the [DRY RUN] line and the ---/+++ headers."""
    rows = str(result).split("\n")
    return [r for r in rows[1:] if r and not r.startswith(("---", "+++", "@@"))]


class TestDryRunMarksMissingFinalNewline:
    """Step 9 (S4). Baseline regression: the parent glues '-two+two' onto one row."""

    def test_insert_past_eof(self, tmp_path, project_context):
        target = tmp_path / "n.md"
        target.write_text("one\ntwo")
        result = file_editor(project_context, str(target), "insert",
                             content="three", line_number=99, dry_run=True)
        assert _body(result) == [" one", "-two", MARKER, "+two", "+three"]

    def test_append(self, tmp_path, project_context):
        target = tmp_path / "n.md"
        target.write_text("one\ntwo")
        result = file_editor(project_context, str(target), "append",
                             content="three\n", dry_run=True)
        assert _body(result) == [" one", "-two", MARKER, "+two", "+three"]

    def test_replace_keeps_the_last_line_unterminated(self, tmp_path, project_context):
        target = tmp_path / "n.md"
        target.write_text("a\nx")
        result = file_editor(project_context, str(target), "replace",
                             old_string="x", new_string="y", dry_run=True)
        assert _body(result) == [" a", "-x", MARKER, "+y", MARKER]

    def test_terminated_file_has_no_marker(self, tmp_path, project_context):
        """Preservation."""
        target = tmp_path / "n.md"
        target.write_text("one\n")
        result = file_editor(project_context, str(target), "append",
                             content="two\n", dry_run=True)
        assert _body(result) == [" one", "+two"]

    def test_form_feed_is_not_a_line_end(self, tmp_path, project_context):
        """Preservation: only a missing '\\n' earns the marker, not a \\x0c inside a line."""
        target = tmp_path / "n.md"
        target.write_text("a\x0cb\n")
        result = file_editor(project_context, str(target), "append",
                             content="c\n", dry_run=True)
        assert MARKER not in str(result)

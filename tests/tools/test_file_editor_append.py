"""file_editor 'append': add text to the end of a file (spec S1, 2.5.11)."""

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.tools.builtins.filesystem import file_editor


@pytest.fixture
def project_context(tmp_path):
    return ProjectContext(str(tmp_path))


class TestAppendExistingFile:
    """Step 1. New interface: the parent answers "Unknown operation 'append'"."""

    def test_two_appends_land_in_order(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("head\n")
        file_editor(project_context, str(target), "append", content="first\n")
        file_editor(project_context, str(target), "append", content="second\n")
        assert target.read_text() == "head\nfirst\nsecond\n"

    def test_unterminated_last_line_gets_exactly_one_newline(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\ntwo")
        file_editor(project_context, str(target), "append", content="three\n")
        assert target.read_bytes() == b"one\ntwo\nthree\n"

    def test_content_is_written_verbatim(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\n")
        file_editor(project_context, str(target), "append", content="two")
        assert target.read_bytes() == b"one\ntwo"

    def test_reply_counts_lines(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("a\nb\n")
        result = file_editor(project_context, str(target), "append", content="c\nd\ne\n")
        assert result.is_success, result
        assert result == "Successfully appended 3 lines to notes.md (2 → 5 lines)"

    def test_total_comes_from_the_new_content(self, tmp_path, project_context):
        # splitlines() also splits on \x0c: the total is counted, not added up.
        target = tmp_path / "notes.md"
        target.write_text("a\x0c")
        result = file_editor(project_context, str(target), "append", content="b")
        assert target.read_text() == "a\x0c\nb"
        assert result == "Successfully appended 1 lines to notes.md (1 → 3 lines)"

    def test_dry_run_returns_diff_and_keeps_bytes(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\n")
        result = file_editor(
            project_context, str(target), "append", content="two\n", dry_run=True
        )
        assert result.startswith("[DRY RUN]"), result
        assert "+two\n" in result
        assert target.read_bytes() == b"one\n"

    def test_missing_content_is_a_validation_error(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\n")
        result = file_editor(project_context, str(target), "append")
        assert isinstance(result, ToolError)
        assert result.category == "validation"
        assert "'content'" in result
        assert target.read_bytes() == b"one\n"



class TestAppendCreatesMissingFile:
    """Step 2 (D1). Baseline regression: step 1 refuses a missing file."""

    def test_creates_file_and_parent_dirs(self, tmp_path, project_context):
        target = tmp_path / "sub" / "dir" / "new.md"
        result = file_editor(project_context, str(target), "append", content="a\nb\n")
        assert target.is_file(), result
        assert target.read_bytes() == b"a\nb\n"
        assert result == "Successfully appended 2 lines to sub/dir/new.md (created, 2 lines)"

    def test_dry_run_creates_nothing(self, tmp_path, project_context):
        target = tmp_path / "sub" / "dir" / "new.md"
        result = file_editor(
            project_context, str(target), "append", content="a\n", dry_run=True
        )
        assert result.startswith("[DRY RUN]"), result
        assert "+a\n" in result
        assert not (tmp_path / "sub").exists()


class TestAppendEmptyContent:
    """Step 3. Baseline regression: step 2 runs "" through _finalize and adds the separator."""

    def test_empty_content_changes_nothing(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\ntwo")
        result = file_editor(project_context, str(target), "append", content="")
        assert target.read_bytes() == b"one\ntwo"
        assert result.is_success, result
        assert result == "Nothing appended to notes.md (content is empty)"

    def test_empty_content_creates_no_file(self, tmp_path, project_context):
        target = tmp_path / "absent.md"
        result = file_editor(project_context, str(target), "append", content="")
        assert not target.exists()
        assert result == "Nothing appended to absent.md (content is empty)"

    def test_empty_content_dry_run_gives_the_same_reply(self, tmp_path, project_context):
        target = tmp_path / "notes.md"
        target.write_text("one\ntwo")
        result = file_editor(
            project_context, str(target), "append", content="", dry_run=True
        )
        assert result == "Nothing appended to notes.md (content is empty)"

    def test_empty_string_and_missing_content_differ(self, tmp_path, project_context):
        """Preservation: "" is a no-op success, None stays a validation error."""
        target = tmp_path / "notes.md"
        target.write_text("one\n")
        empty = file_editor(project_context, str(target), "append", content="")
        missing = file_editor(project_context, str(target), "append", content=None)
        assert empty.is_success, empty
        assert isinstance(missing, ToolError) and missing.category == "validation"
        assert target.read_bytes() == b"one\n"


class TestAppendSchema:
    """Step 5. Presence only: the schema offers append and the description names it."""

    def test_operation_enum_offers_append(self):
        from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

        props = TOOL_DEFINITIONS_BY_NAME["file_editor"].parameters["properties"]
        assert "append" in props["operation"]["enum"]

    def test_description_names_append(self):
        from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

        assert "'append'" in TOOL_DEFINITIONS_BY_NAME["file_editor"].description

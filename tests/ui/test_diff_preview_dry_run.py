"""The confirmation preview is the tool's own dry run (2.5.11 step 10b).

Baseline regressions unless marked: the parent re-implemented each edit in the
preview and drifted from what file_editor does."""
from types import SimpleNamespace

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.builtins.filesystem import file_editor


def _app(root):
    from ayder_cli.tui import AyderApp

    app = AyderApp.__new__(AyderApp)
    app.registry = SimpleNamespace(project_ctx=ProjectContext(str(root)))
    return app


def _rows(diff):
    """Diff body rows: everything after the ---/+++ headers."""
    rows = (diff or "").rstrip("\n").split("\n")
    return rows[2:] if len(rows) > 2 else []


def _tool_rows(root, arguments):
    """The body rows of file_editor's own dry run for the same call."""
    result = file_editor(ProjectContext(str(root)), **arguments, dry_run=True)
    assert result.startswith("[DRY RUN] No changes written"), result
    return _rows(str(result).split("\n", 1)[1])


@pytest.mark.parametrize("text, arguments", [
    ("a x\nb x\nc x\n",
     {"operation": "replace", "old_string": "x", "new_string": "y", "replace_all": True}),
    ("v1 = 1\nv2 = 2\n",
     {"operation": "replace", "old_string": r"v(\d)", "new_string": r"w\1",
      "regex": True, "replace_all": True}),
    ("one\ntwo\n", {"operation": "insert", "line_number": 2, "content": "mid\n"}),
], ids=["replace_all", "regex", "insert-with-newline"])
# insert-with-newline is a preservation case: step 4b's row join already hid that drift.
def test_preview_matches_the_dry_run(tmp_path, text, arguments):
    f = tmp_path / "f.txt"
    f.write_text(text)
    arguments = {"file_path": str(f), **arguments}
    preview = _app(tmp_path)._generate_diff("file_editor", arguments)
    assert _rows(preview) == _tool_rows(tmp_path, arguments)


def test_refused_edit_has_no_preview(tmp_path):
    """A non-unique old_string without replace_all is refused by the tool."""
    f = tmp_path / "f.txt"
    f.write_text("x\nx\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "replace", "old_string": "x", "new_string": "y",
    })
    assert preview is None


def test_unterminated_file_preview_carries_the_marker(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("one\ntwo")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "append", "content": "three\n",
    })
    assert _rows(preview) == [
        "@@ -1,2 +1,3 @@", " one", "-two", "\\ No newline at end of file", "+two", "+three",
    ]


def test_removed_line_starting_with_dashes_renders_as_a_removal(tmp_path):
    """A deleted markdown rule '--- x' shows as '---- x'; it is a body row, not a header."""
    from ayder_cli.tui import CLIConfirmScreen

    f = tmp_path / "f.md"
    f.write_text("title\n--- x\nend\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "delete", "line_number": 2,
    })
    text = CLIConfirmScreen(title="t", description="d", diff_content=preview)._render_diff()
    row = text.plain.split("\n").index("---- x")
    start = sum(len(r) + 1 for r in text.plain.split("\n")[:row])
    styles = {str(span.style) for span in text.spans if span.start <= start < span.end}
    assert styles == {"red"}

"""The confirmation preview reads the file the tool will edit (2.5.11 step 4b).

Baseline regressions unless marked: the parent read the raw file_path before the
executor's normalisation and joined diff rows with an extra blank line."""
from types import SimpleNamespace

import pytest

from ayder_cli.core.context import ProjectContext


def _app(root, scratch=None):
    from ayder_cli.tui import AyderApp

    app = AyderApp.__new__(AyderApp)
    app.registry = SimpleNamespace(project_ctx=ProjectContext(str(root), scratch_dir=scratch))
    return app


def _changed(diff):
    return [
        line for line in (diff or "").splitlines()
        if line[:1] in ("+", "-") and not line.startswith(("+++", "---"))
    ]


@pytest.mark.parametrize("alias", ["path", "absolute_path", "filepath"])
def test_alias_path_is_previewed(tmp_path, alias):
    f = tmp_path / "test.py"
    f.write_text("def foo():\n    pass\n")
    diff = _app(tmp_path)._generate_diff("file_editor", {
        alias: str(f), "operation": "replace", "old_string": "pass", "new_string": "return 42",
    })
    assert _changed(diff) == ["-    pass", "+    return 42"]


def test_relative_path_resolves_against_the_project_root(tmp_path, monkeypatch):
    root = tmp_path / "proj"; root.mkdir()
    (root / "notes.md").write_text("one\ntwo\n")
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    (elsewhere / "notes.md").write_text("decoy\n")
    monkeypatch.chdir(elsewhere)
    diff = _app(root)._generate_diff("file_editor", {
        "file_path": "notes.md", "operation": "write", "content": "new\n",
    })
    assert _changed(diff) == ["-one", "-two", "+new"]


def test_home_relative_path_previews_the_overwrite(tmp_path, monkeypatch):
    root = tmp_path / "proj"; root.mkdir()
    (root / "notes.md").write_text("one\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    diff = _app(root)._generate_diff("file_editor", {
        "file_path": "~/proj/notes.md", "operation": "write", "content": "new\n",
    })
    assert _changed(diff) == ["-one", "+new"]


def test_path_outside_the_sandbox_is_not_read(tmp_path, monkeypatch):
    from pathlib import Path

    root = tmp_path / "proj"; root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    reads = []
    for name in ("read_text", "read_bytes"):  # every way the editor may read the file
        real = getattr(Path, name)
        monkeypatch.setattr(Path, name,
                            lambda self, *a, _real=real, **k: reads.append(self) or _real(self, *a, **k))
    inside = root / "inside.txt"
    inside.write_text("x\n")
    _app(root)._generate_diff("file_editor", {
        "file_path": str(inside), "operation": "write", "content": "new\n",
    })
    assert inside.resolve() in reads  # the spy sees the preview's reads
    diff = _app(root)._generate_diff("file_editor", {
        "file_path": str(outside), "operation": "write", "content": "new\n",
    })
    assert outside not in reads and outside.resolve() not in reads
    assert diff is None


def test_refused_path_logs_nothing(tmp_path):
    """Preservation: a refused path is not routed through the broad preview guard."""
    from loguru import logger

    root = tmp_path / "proj"; root.mkdir()
    records = []
    sink = logger.add(lambda m: records.append(m.record["message"]), level="DEBUG")
    try:
        _app(root)._generate_diff("file_editor", {
            "file_path": str(tmp_path / "outside.txt"), "operation": "replace",
            "old_string": "a", "new_string": "b",
        })
    finally:
        logger.remove(sink)
    assert records == []


def test_diff_has_one_row_per_line(tmp_path):
    f = tmp_path / "test.py"
    f.write_text("def foo():\n    pass\n")
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "replace", "old_string": "pass", "new_string": "return 42",
    })
    assert (diff or "").split("\n") == [
        "--- a/test.py", "+++ b/test.py", "@@ -1,2 +1,2 @@",
        " def foo():", "-    pass", "+    return 42",
    ]


def test_dialog_renders_no_blank_rows(tmp_path):
    from ayder_cli.tui import CLIConfirmScreen

    f = tmp_path / "test.py"
    f.write_text("def foo():\n    pass\n")
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "replace", "old_string": "pass", "new_string": "return 42",
    })
    plain = CLIConfirmScreen(title="t", description="d", diff_content=diff)._render_diff().plain
    assert plain.splitlines() == [
        "--- a/test.py", "+++ b/test.py", "@@ -1,2 +1,2 @@",
        " def foo():", "-    pass", "+    return 42",
    ]


def test_write_to_missing_file_previews_exactly_its_lines(tmp_path):
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(tmp_path / "new.md"), "operation": "write", "content": "x\ny\n",
    })
    assert _changed(diff) == ["+x", "+y"]


def test_string_line_number_is_previewed(tmp_path):
    f = tmp_path / "notes.md"
    f.write_text("one\ntwo\n")
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "insert", "line_number": "2", "content": "ins",
    })
    assert _changed(diff) == ["+ins"]


def test_description_names_the_file_behind_an_alias():
    from ayder_cli import ui

    assert ui.describe_tool_action(
        "file_editor", {"path": "notes.md", "operation": "write"}
    ) == "File notes.md will be modified (write)"


def test_scratch_dir_path_is_previewed(tmp_path):
    """Preservation: the scratch dir is inside the sandbox, as for the tool."""
    root = tmp_path / "proj"; root.mkdir()
    scratch = tmp_path / "scratch"; scratch.mkdir()
    f = scratch / "draft.md"
    f.write_text("one\n")
    diff = _app(root, scratch)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "append", "content": "two\n",
    })
    assert _changed(diff) == ["+two"]
    assert " one" in (diff or "").splitlines()  # diffed against the file, not against nothing


def test_missing_file_has_no_preview_for_replace(tmp_path):
    """Preservation: the tool refuses replace on a missing file."""
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(tmp_path / "nope.md"), "operation": "replace",
        "old_string": "a", "new_string": "b",
    })
    assert diff is None


def test_write_empty_content_to_missing_file_announces_creation(tmp_path):
    """Baseline regression (Codex round 2): the tool creates an empty file; the
    preview says so, without inventing a diff row."""
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(tmp_path / "sub" / "new.md"), "operation": "write", "content": "",
    })
    assert (diff or "").splitlines() == ["--- /dev/null", "+++ b/sub/new.md", "(new empty file)"]


@pytest.mark.parametrize("arguments", [{}, {"content": None}], ids=["omitted", "null"])
def test_write_without_content_to_missing_file_has_no_preview(tmp_path, arguments):
    """Baseline regression (Codex round 3): the tool refuses these, so nothing is shown."""
    diff = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(tmp_path / "new.md"), "operation": "write", **arguments,
    })
    assert diff is None

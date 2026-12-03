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


def test_insert_with_newline_previews_one_row(tmp_path):
    """Preservation, with the expected rows spelled out (Codex nit)."""
    f = tmp_path / "f.txt"
    f.write_text("one\ntwo\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "insert", "line_number": 2, "content": "mid\n",
    })
    assert _rows(preview) == ["@@ -1,2 +1,3 @@", " one", "+mid", " two"]


@pytest.mark.parametrize("extra", [{"bogus": 1}, {"replace_all": "sometimes"}],
                         ids=["unknown-keyword", "bad-type"])
def test_call_dispatch_rejects_has_no_preview(tmp_path, extra):
    """Codex review of branch D: the preview applies dispatch's argument checks."""
    f = tmp_path / "f.txt"
    f.write_text("x\nx\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "replace", "old_string": "x", "new_string": "y",
        "replace_all": True, **extra,
    })
    assert preview is None


def test_empty_new_file_header_keeps_the_directory(tmp_path):
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(tmp_path / "sub" / "new.md"), "operation": "write", "content": "",
    })
    assert (preview or "").splitlines() == ["--- /dev/null", "+++ b/sub/new.md", "(new empty file)"]


def test_preview_does_not_block_the_event_loop(tmp_path):
    """Codex review of branch D: the dry run waits on the editor's path lock; it
    runs off the event loop, so the TUI keeps ticking while another edit holds it."""
    import asyncio
    import threading
    import time

    from ayder_cli.tools.builtins.filesystem import _path_lock

    f = tmp_path / "f.txt"
    f.write_text("x\n")
    app = _app(tmp_path)
    app._pending_confirmation = None
    app.push_screen = lambda dialog, callback: callback(None)
    lock = _path_lock(f.resolve())
    lock.acquire()
    threading.Timer(0.4, lock.release).start()

    async def scenario():
        confirm = asyncio.create_task(app._request_confirmation("file_editor", {
            "file_path": str(f), "operation": "append", "content": "y\n",
        }))
        start = time.monotonic()
        await asyncio.sleep(0.02)
        tick = time.monotonic() - start
        await confirm
        return tick

    assert asyncio.run(scenario()) < 0.2


def test_numeric_path_dispatch_refuses_has_no_preview(tmp_path):
    """Codex review of branch D, round 2: schema checks run before path resolution."""
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": 42, "operation": "write", "content": "x\n",
    })
    assert preview is None


def test_file_name_is_not_read_as_a_line_ending_note(tmp_path):
    f = tmp_path / "Notes The line endings change today.txt"
    f.write_text("a\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "append", "content": "b\n",
    })
    assert _rows(preview) == ["@@ -1 +1,2 @@", " a", "+b"]


def test_other_tools_confirm_without_waiting_for_a_worker(tmp_path):
    """Codex review of branch D, round 2: only file_editor previews leave the event
    loop, so a shell confirmation opens even while every worker thread is busy."""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    app = _app(tmp_path)
    app._pending_confirmation = None
    pushed = []
    app.push_screen = lambda dialog, callback: (pushed.append(dialog), callback(None))
    release = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        busy = loop.run_in_executor(None, release.wait)
        confirm = asyncio.create_task(
            app._request_confirmation("bash", {"command": "ls"})  # the ! shortcut's tool
        )
        await asyncio.sleep(0.05)
        opened = bool(pushed)
        release.set()
        await busy
        await confirm
        return opened

    assert asyncio.run(scenario())


def test_file_name_with_a_newline_keeps_its_preview(tmp_path):
    """Codex review of branch D, round 3."""
    f = tmp_path / "meeting\nnotes.txt"
    f.write_text("a\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "append", "content": "b\n",
    })
    assert preview is not None and "+b" in preview.split("\n")


def test_preview_ends_with_the_line_end_notes(tmp_path):
    """Codex round 3 + Fable design: the long repeated-row insert's notes reach the dialog."""
    f = tmp_path / "f.csv"
    f.write_bytes(b"a,1\r\nb,2\r\n" * 109 + b"a,1\r\nb,2\n")
    preview = _app(tmp_path)._generate_diff("file_editor", {
        "file_path": str(f), "operation": "insert", "line_number": 1, "content": "id,val\r\n",
    })
    assert preview.split("\n")[-1] == (
        "The line endings change (219 CRLF, 1 LF → 1 CRLF, 220 LF)."
        " Existing line endings are read as LF before the edit."
        " Any carriage-return byte in the output comes from the edit text."
    )

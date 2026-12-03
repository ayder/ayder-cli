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
        assert result.is_success, result
        assert _body(result) == [" a\x0cb", "+c"]


class TestCrlfFilesKeepCrlf:
    """Step 10 (S5). Baseline regression: the parent rewrites every line to LF."""

    @pytest.fixture
    def crlf(self, tmp_path):
        f = tmp_path / "w.txt"
        f.write_bytes(b"one\r\ntwo\r\n")
        return f

    def test_insert(self, project_context, crlf):
        file_editor(project_context, str(crlf), "insert", content="three", line_number=99)
        assert crlf.read_bytes() == b"one\r\ntwo\r\nthree\r\n"

    def test_append(self, project_context, crlf):
        file_editor(project_context, str(crlf), "append", content="three\n")
        assert crlf.read_bytes() == b"one\r\ntwo\r\nthree\r\n"

    def test_replace_across_a_line_boundary(self, project_context, crlf):
        result = file_editor(project_context, str(crlf), "replace",
                             old_string="one\ntwo", new_string="uno\ndos")
        assert crlf.read_bytes() == b"uno\r\ndos\r\n", result

    def test_delete(self, project_context, crlf):
        file_editor(project_context, str(crlf), "delete", line_number=1)
        assert crlf.read_bytes() == b"two\r\n"

    def test_crlf_in_the_new_text_is_not_doubled(self, project_context, crlf):
        file_editor(project_context, str(crlf), "append", content="three\r\nfour\r\n")
        assert crlf.read_bytes() == b"one\r\ntwo\r\nthree\r\nfour\r\n"

    def test_lf_file_stays_lf(self, tmp_path, project_context):
        """Preservation."""
        f = tmp_path / "l.txt"
        f.write_bytes(b"one\ntwo\n")
        file_editor(project_context, str(f), "insert", content="three", line_number=99)
        assert f.read_bytes() == b"one\ntwo\nthree\n"

    def test_mixed_endings_behave_as_today(self, tmp_path, project_context):
        """Preservation: only an all-CRLF file is kept CRLF."""
        f = tmp_path / "m.txt"
        f.write_bytes(b"one\r\ntwo\n")
        file_editor(project_context, str(f), "insert", content="three", line_number=99)
        assert f.read_bytes() == b"one\ntwo\nthree\n"

    def test_write_is_verbatim(self, project_context, crlf):
        """Preservation: write sends the complete file, so it is not converted."""
        file_editor(project_context, str(crlf), "write", content="a\nb\n")
        assert crlf.read_bytes() == b"a\nb\n"



class TestLineEndingsAfterReview:
    """Codex review of branch D. Baseline regressions unless marked."""

    def test_lone_cr_makes_a_file_mixed(self, tmp_path, project_context):
        """A lone CR next to CRLF is a mixed file, which behaves as before S5."""
        f = tmp_path / "m.txt"
        f.write_bytes(b"a\r\nb\rc")
        file_editor(project_context, str(f), "append", content="d\n")
        assert f.read_bytes() == b"a\nb\nc\nd\n"

    def test_lone_cr_in_new_text_becomes_crlf_in_a_crlf_file(self, tmp_path, project_context):
        f = tmp_path / "w.txt"
        f.write_bytes(b"a\r\n")
        file_editor(project_context, str(f), "append", content="b\rc\n")
        assert f.read_bytes() == b"a\r\nb\r\nc\r\n"

    def test_write_that_only_changes_line_endings_is_announced(self, tmp_path, project_context):
        f = tmp_path / "w.txt"
        f.write_bytes(b"a\r\nb\r\n")
        result = file_editor(project_context, str(f), "write", content="a\nb\n", dry_run=True)
        assert result == (
            "[DRY RUN] Would rewrite the line endings of w.txt; the text is unchanged. "
            "Nothing written."
        )
        assert f.read_bytes() == b"a\r\nb\r\n"

    def test_write_of_identical_bytes_is_no_change(self, tmp_path, project_context):
        f = tmp_path / "w.txt"
        f.write_bytes(b"a\r\nb\r\n")
        result = file_editor(project_context, str(f), "write", content="a\r\nb\r\n", dry_run=True)
        assert result == "[DRY RUN] No changes would be made to w.txt."

    def test_dry_run_rows_carry_no_carriage_returns(self, tmp_path, project_context):
        f = tmp_path / "l.txt"
        f.write_bytes(b"a\n")
        result = file_editor(project_context, str(f), "append", content="b\r\n", dry_run=True)
        assert _body(result) == [" a", "+b"]


class TestLineEndingsRound2:
    """Codex review of branch D, round 2. Baseline regressions unless marked."""

    def test_lone_cr_at_eof_is_a_terminated_line(self, tmp_path, project_context):
        """Preservation, pinning the convention Codex accepted: hunks are in LF space,
        where a final lone CR ends its line; the CR → LF change is named instead."""
        f = tmp_path / "x.txt"
        f.write_bytes(b"x\r")
        result = file_editor(project_context, str(f), "write", content="y\n", dry_run=True)
        assert result == (
            "[DRY RUN] No changes written to x.txt. The line endings change (CR → LF).\n"
            "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-x\n+y\n"
        )

    @pytest.mark.parametrize("regex", [False, True], ids=["literal", "regex"])
    def test_replacement_ending_in_cr_keeps_its_line_break(self, tmp_path, project_context, regex):
        f = tmp_path / "w.txt"
        f.write_bytes(b"a\r\nb\r\n")
        file_editor(project_context, str(f), "replace", old_string="a", new_string="a\r", regex=regex)
        assert f.read_bytes() == b"a\r\n\r\nb\r\n"


class TestLineEndNotes:
    """Codex round 3 + Fable design, revised by Codex: notes about line ends come from
    the file-level inventory, never from a row alignment. Baseline regressions unless
    marked; each also pins the bytes the real edit writes."""

    RULE = (" Existing line endings are read as LF before the edit."
            " Any carriage-return byte in the output comes from the edit text.")

    def _check(self, project_context, f, stored, call, header_notes, written):
        f.write_bytes(stored)
        result = file_editor(project_context, str(f), **call, dry_run=True)
        assert str(result).split("\n", 1)[0] == (
            f"[DRY RUN] No changes written to {f.name}.{header_notes}"
        ), result
        assert f.read_bytes() == stored  # the dry run wrote nothing
        file_editor(project_context, str(f), **call)
        assert f.read_bytes() == written

    def test_insert_before_a_repeated_row(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "f.txt", b"x\nx\r\n",
                    {"operation": "insert", "line_number": 1, "content": "x\r\n"},
                    " The line endings change (1 CRLF, 1 LF → 1 CRLF, 2 LF)." + self.RULE,
                    b"x\r\nx\nx\n")

    def test_insert_into_a_long_file_of_repeated_rows(self, tmp_path, project_context):
        rows = b"a,1\r\nb,2\r\n" * 109 + b"a,1\r\nb,2\n"
        self._check(project_context, tmp_path / "f.csv", rows,
                    {"operation": "insert", "line_number": 1, "content": "id,val\r\n"},
                    " The line endings change (219 CRLF, 1 LF → 1 CRLF, 220 LF)." + self.RULE,
                    b"id,val\r\n" + rows.replace(b"\r\n", b"\n"))

    def test_append_crlf_to_a_mixed_file(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"one\r\ntwo\r\nthree\n",
                    {"operation": "append", "content": "new\r\n"},
                    " The line endings change (2 CRLF, 1 LF → 1 CRLF, 3 LF)." + self.RULE,
                    b"one\ntwo\nthree\nnew\r\n")

    def test_append_lf_to_a_mixed_file(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"one\r\ntwo\r\nthree\n",
                    {"operation": "append", "content": "new\n"},
                    " The line endings change (CRLF, LF → LF).",
                    b"one\ntwo\nthree\nnew\n")

    def test_delete_the_only_crlf_row(self, tmp_path, project_context):
        """Preservation."""
        self._check(project_context, tmp_path / "m.txt", b"a\r\nb\n",
                    {"operation": "delete", "line_number": 1},
                    " The line endings change (CRLF, LF → LF).",
                    b"b\n")

    def test_regex_replacement_bringing_its_own_crlf(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"a\r\nb\n",
                    {"operation": "replace", "old_string": "a\n", "new_string": "x\r\n",
                     "regex": True},
                    self.RULE,
                    b"x\r\nb\n")

    def test_replacement_ending_in_cr_joins_the_files_lf(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"a\r\nb\nc\n",
                    {"operation": "replace", "old_string": "c", "new_string": "C\r"},
                    self.RULE,
                    b"a\nb\nC\r\n")

    def test_regex_replace_all_joins(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"a\r\nb\na\n",
                    {"operation": "replace", "old_string": "a", "new_string": "A\r",
                     "regex": True, "replace_all": True},
                    " The line endings change (1 CRLF, 2 LF → 2 CRLF, 1 LF)." + self.RULE,
                    b"A\r\nb\nA\r\n")

    def test_insert_ending_in_cr_before_an_unterminated_tail(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"a\r\nb\nlast",
                    {"operation": "insert", "line_number": 3, "content": "new\r"},
                    " The line endings change (1 CRLF, 1 LF → 1 CRLF, 2 LF)." + self.RULE,
                    b"a\nb\nnew\r\nlast")

    def test_append_cr_to_a_cr_file(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "r.txt", b"a\rb\r",
                    {"operation": "append", "content": "c\r"},
                    " The line endings change (CR → CR, LF)." + self.RULE,
                    b"a\nb\nc\r")

    def test_append_cr_and_crlf_to_a_file_with_all_three(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "m.txt", b"a\rb\r\nc\n",
                    {"operation": "append", "content": "d\re\r\n"},
                    " The line endings change (1 CR, 1 CRLF, 1 LF → 1 CR, 1 CRLF, 3 LF)."
                    + self.RULE,
                    b"a\nb\nc\nd\re\r\n")

    def test_crlf_appended_to_a_file_without_line_ends(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "x.txt", b"x",
                    {"operation": "append", "content": "y\r\n"},
                    " The line endings change (none → CRLF, LF).",
                    b"x\ny\r\n")

    def test_write_removing_the_last_line_end(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "x.txt", b"x\r\n",
                    {"operation": "write", "content": "y"},
                    " The line endings change (CRLF → none).",
                    b"y")

    def test_mixed_write_with_new_counts(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "w.txt", b"a\r\nb\r\nc\r\nd\n",
                    {"operation": "write", "content": "a\nb\nc\nD\r\n"},
                    " The line endings change (3 CRLF, 1 LF → 1 CRLF, 3 LF).",
                    b"a\nb\nc\nD\r\n")

    def test_mixed_write_moving_endings_with_equal_counts(self, tmp_path, project_context):
        self._check(project_context, tmp_path / "w.txt", b"a\r\nb\n",
                    {"operation": "write", "content": "A\nB\r\n"},
                    " This write uses the supplied mixed line endings."
                    " The diff shows all line endings as LF.",
                    b"A\nB\r\n")

    def test_mixed_write_keeping_the_order_of_line_ends(self, tmp_path, project_context):
        """Codex round 4: the ordered line ends match, yet the CRLF moves from row15
        to row14, outside every hunk; a mixed write with equal counts is always told."""
        rows = [f"row{n:02}" for n in range(1, 31)]
        stored = "".join(r + ("\r\n" if n == 15 else "\n") for n, r in enumerate(rows, 1))
        new_rows = ["header"] + rows[:-1]
        written = "".join(r + ("\r\n" if n == 15 else "\n") for n, r in enumerate(new_rows, 1))
        self._check(project_context, tmp_path / "w.txt", stored.encode(),
                    {"operation": "write", "content": written},
                    " This write uses the supplied mixed line endings."
                    " The diff shows all line endings as LF.",
                    written.encode())

    def test_same_count_redistribution_with_the_same_text(self, tmp_path, project_context):
        """Preservation: the line-ending-only branch still answers it."""
        f = tmp_path / "w.txt"
        f.write_bytes(b"a\r\nb\n")
        result = file_editor(project_context, str(f), "write", content="a\nb\r\n", dry_run=True)
        assert result == (
            "[DRY RUN] Would rewrite the line endings of w.txt; the text is unchanged. "
            "Nothing written."
        )
        assert f.read_bytes() == b"a\r\nb\n"
        file_editor(project_context, str(f), "write", content="a\nb\r\n")
        assert f.read_bytes() == b"a\nb\r\n"

    def test_pure_crlf_append_has_no_note(self, tmp_path, project_context):
        """Preservation."""
        self._check(project_context, tmp_path / "c.txt", b"a\r\n",
                    {"operation": "append", "content": "b\n"}, "", b"a\r\nb\r\n")

"""search_codebase's pure-Python engine.

Plan: .ayder/superpowers_20261203/plans/2026-12-03-search-codebase-python.md.
The tool searches in-process: no rg, no grep. Tests that must prove no
external search binary is needed run with PATH pointing at an empty folder.
"""

import os
import re
import subprocess
import time

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.tools.builtins import search
from ayder_cli.tools.builtins.search import search_codebase


@pytest.fixture
def no_search_binaries(tmp_path_factory, monkeypatch):
    """PATH with nothing on it: no rg, no grep."""
    empty = tmp_path_factory.mktemp("empty-path")
    monkeypatch.setenv("PATH", str(empty))


@pytest.fixture
def ctx(tmp_path):
    return ProjectContext(str(tmp_path))


# ---------------------------------------------------------------- step 1


def test_searches_with_no_rg_or_grep_on_path(tmp_path, ctx, no_search_binaries):
    (tmp_path / "a.py").write_text("def foo():\n    pass\n")

    result = search_codebase(ctx, "def foo")

    assert isinstance(result, ToolSuccess), result
    assert "Line 1: def foo():" in result


def test_binary_files_are_not_searched(tmp_path, ctx, no_search_binaries):
    (tmp_path / "text.py").write_text("needle\n")
    (tmp_path / "blob.bin").write_bytes(b"needle\x00\x01\x02 needle\n")

    result = search_codebase(ctx, "needle", output_format="count")

    assert isinstance(result, ToolSuccess), result
    assert "text.py: 1" in result
    assert "blob.bin" not in result


@pytest.mark.timeout(10)
def test_symlinks_and_fifos_are_not_searched(
    tmp_path_factory, no_search_binaries
):
    root = tmp_path_factory.mktemp("proj")
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.py").write_text("needle\n")
    (root / "real.py").write_text("needle\n")
    os.symlink(outside / "secret.py", root / "link.py")
    os.mkfifo(root / "pipe.py")
    ctx = ProjectContext(str(root))

    result = search_codebase(ctx, "needle", output_format="files_only")

    assert isinstance(result, ToolSuccess), result
    assert "real.py" in result
    assert "link.py" not in result
    assert "pipe.py" not in result


def test_large_file_switch_gives_the_same_result(tmp_path, ctx):
    # internal contract: the line-by-line path for big files (D7).
    body = "".join(
        f"line {i} {'needle' if i % 7 == 0 else 'hay'}\n" for i in range(60)
    )
    (tmp_path / "big.txt").write_text(body)
    common = dict(
        pattern="needle",
        file_pattern=None,
        case_sensitive=True,
        context_lines=1,
        max_results=50,
        abs_target=tmp_path,
        project_ctx=ctx,
        output_format="full",
        target_is_file=False,
        timeout_s=60,
    )

    small = search._search_python(**common, large_file_bytes=64)
    default = search._search_python(**common)

    assert str(small) == str(default)
    assert "Matches found: 9" in default


# ---------------------------------------------------------------- step 2


def test_totals_past_the_limit_are_exact(tmp_path, ctx):
    (tmp_path / "many.py").write_text("hit\n" * 120)

    full = search_codebase(ctx, "hit", max_results=50)
    locations = search_codebase(ctx, "hit", max_results=50, output_format="locations")

    assert "Matches found: 120 (showing first 50)" in full
    assert "showing first 50 of 120 matches" in full
    assert "Matches found: 120 in 1 file(s)" in locations


# ---------------------------------------------------------------- step 3


def test_invalid_regex_is_a_validation_error_naming_the_pattern(tmp_path, ctx):
    (tmp_path / "a.py").write_text("def foo(): pass\n")

    result = search_codebase(ctx, "def (")

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert "def (" in result
    assert "position" in result


@pytest.mark.timeout(10)
def test_runaway_pattern_stops_at_the_deadline(tmp_path, ctx):
    (tmp_path / "a.txt").write_text("a" * 40 + "!\n")

    started = time.monotonic()
    result = search._search_python(
        "(a|aa)+$",
        None,
        True,
        0,
        50,
        tmp_path,
        ctx,
        timeout_s=0.5,
    )

    assert isinstance(result, ToolError)
    assert result.category == "execution"
    assert "timed out" in result
    assert time.monotonic() - started < 2


# ---------------------------------------------------------------- step 4


def _git_init(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)


def test_gitignored_files_are_skipped_unless_included(tmp_path, ctx):
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text("out/\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "x.py").write_text("needle\n")
    (tmp_path / "kept.py").write_text("needle\n")

    default = search_codebase(ctx, "needle", output_format="files_only")
    included = search_codebase(
        ctx, "needle", output_format="files_only", include_ignored=True
    )

    assert "kept.py" in default
    assert "out/x.py" not in default
    assert "out/x.py" in included


def test_hidden_paths_are_skipped_unless_included(tmp_path, ctx):
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "x.py").write_text("needle\n")
    (tmp_path / "kept.py").write_text("needle\n")

    default = search_codebase(ctx, "needle", output_format="files_only")
    included = search_codebase(
        ctx, "needle", output_format="files_only", include_hidden=True
    )

    assert "kept.py" in default
    assert ".hidden/x.py" not in default
    assert ".hidden/x.py" in included


def test_ayder_notes_are_searchable_with_include_hidden(tmp_path, ctx):
    (tmp_path / ".ayder" / "notes").mkdir(parents=True)
    (tmp_path / ".ayder" / "notes" / "n.md").write_text("needle\n")

    result = search_codebase(
        ctx, "needle", output_format="files_only", include_hidden=True
    )

    assert ".ayder/notes/n.md" in result


def test_node_modules_is_never_searched(tmp_path, ctx):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("needle\n")
    (tmp_path / "kept.js").write_text("needle\n")

    result = search_codebase(
        ctx,
        "needle",
        output_format="files_only",
        include_hidden=True,
        include_ignored=True,
    )

    assert "kept.js" in result
    assert "node_modules" not in result


def test_an_ignored_target_directory_is_searched(tmp_path, ctx):
    # preservation: filters apply below the target (D4).
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text("out/\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "x.py").write_text("needle\n")

    result = search_codebase(ctx, "needle", directory="out", output_format="files_only")

    assert "out/x.py" in result


def test_a_hidden_target_directory_is_searched(tmp_path, ctx):
    # preservation: filters apply below the target (D4).
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "x.py").write_text("needle\n")

    result = search_codebase(
        ctx, "needle", directory=".hidden", output_format="files_only"
    )

    assert ".hidden/x.py" in result


def test_build_folders_stay_excluded_with_both_flags(tmp_path, ctx):
    # preservation
    for folder in (".venv", "__pycache__", "dist"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "x.py").write_text("needle\n")
    (tmp_path / "kept.py").write_text("needle\n")

    result = search_codebase(
        ctx,
        "needle",
        output_format="files_only",
        include_hidden=True,
        include_ignored=True,
    )

    assert "kept.py" in result
    for folder in (".venv", "__pycache__", "dist"):
        assert f"{folder}/" not in result


# ---------------------------------------------------------------- step 5


def test_no_match_names_the_filter_that_skipped_files(tmp_path, ctx):
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "x.py").write_text("needle\n")
    (tmp_path / "other.py").write_text("hay\n")

    result = search_codebase(ctx, "needle")

    assert "No matches found" in result
    assert "Not searched: hidden paths (include_hidden=true)" in result
    assert "include_ignored" not in result


def test_no_hint_when_nothing_was_skipped(tmp_path, ctx):
    # preservation
    (tmp_path / "other.py").write_text("hay\n")

    result = search_codebase(ctx, "needle")

    assert "No matches found" in result
    assert "Not searched" not in result


# ---------------------------------------------------------------- step 6


def test_literal_takes_the_pattern_verbatim(tmp_path, ctx):
    (tmp_path / "a.py").write_text("x = a.b[0](1)\n")

    result = search_codebase(ctx, "a.b[0](", literal=True)

    assert isinstance(result, ToolSuccess), result
    assert "Line 1: x = a.b[0](1)" in result


# ---------------------------------------------------------------- step 7


@pytest.fixture
def glob_tree(tmp_path):
    for rel in ("src/core.py", "lib/src/core.py", "lib/core.py", "src/deep/x.py", "README.md"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n")
    return ProjectContext(str(tmp_path))


def _listed(result):
    lines = str(result).splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("Files with matches"))
    return {ln for ln in lines[start + 1 :] if ln and not ln.startswith("===")}


def test_path_glob_is_anchored_at_the_project_root(glob_tree):
    result = search_codebase(
        glob_tree, "needle", file_pattern="src/core.py", output_format="files_only"
    )

    subtree = search_codebase(
        glob_tree, "needle", file_pattern="src/**/*.py", output_format="files_only"
    )

    assert _listed(result) == {"src/core.py"}
    assert _listed(subtree) == {"src/core.py", "src/deep/x.py"}


def test_name_and_negated_globs(glob_tree):
    # preservation
    def files(glob):
        return _listed(
            search_codebase(
                glob_tree, "needle", file_pattern=glob, output_format="files_only"
            )
        )

    assert files("core.py") == {"src/core.py", "lib/src/core.py", "lib/core.py"}
    assert "README.md" not in files("!*.md")
    assert "src/core.py" in files("!*.md")


# ---------------------------------------------------------------- step 8


def _shown_text(result, prefix):
    line = next(ln for ln in str(result).splitlines() if ln.startswith(prefix))
    return line[len(prefix) :]


def _without_markers(text):
    return re.sub(r"… \[\+\d+ chars\]", "", text)


def test_long_line_is_cut_to_a_window_around_the_match(tmp_path, ctx):
    line = "x" * 3000 + "NEEDLE" + "y" * 1994
    (tmp_path / "long.txt").write_text(line + "\n")

    result = search_codebase(ctx, "NEEDLE", max_line_chars=200)

    text = _shown_text(result, "Line 1: ")
    assert "NEEDLE" in text
    assert text.startswith("… [+")
    assert len(_without_markers(text).strip()) <= 200


def test_a_match_longer_than_the_cap_is_shown_whole(tmp_path, ctx):
    match = "M" * 300
    line = "x" * 2000 + match + "y" * 2700
    (tmp_path / "long.txt").write_text(line + "\n")

    result = search_codebase(ctx, "M{300}", max_line_chars=200)

    text = _shown_text(result, "Line 1: ")
    assert match in text
    assert len(_without_markers(text).strip()) <= 300
    assert text.startswith("… [+")
    assert text.endswith(" chars]")


def test_long_context_lines_are_cut_with_a_marker(tmp_path, ctx):
    (tmp_path / "a.txt").write_text("needle\n" + "c" * 5000 + "\n")

    result = search_codebase(ctx, "needle", context_lines=1, max_line_chars=200)

    assert _shown_text(result, "  2- ").endswith("… [+4800 chars]")


def test_lines_are_whole_by_default(tmp_path, ctx):
    # preservation
    line = "x" * 3000 + "NEEDLE" + "y" * 1994
    (tmp_path / "long.txt").write_text(line + "\n")

    result = search_codebase(ctx, "NEEDLE")

    assert _shown_text(result, "Line 1: ") == line


# ---------------------------------------------------------------- step 9


def test_file_header_is_one_line(tmp_path, ctx):
    (tmp_path / "a.py").write_text("needle\n")
    (tmp_path / "b.py").write_text("needle\n")

    result = search_codebase(ctx, "needle")

    assert "FILE: a.py" in result
    assert "FILE: b.py" in result
    assert not [ln for ln in str(result).splitlines() if ln and set(ln) == {"─"}]


# ---------------------------------------------------------------- step 10


def _match_numbers(result):
    return [
        int(m.group(1))
        for m in re.finditer(r"^Line (\d+): ", str(result), flags=re.MULTILINE)
    ]


def test_offset_pages_through_matches(tmp_path, ctx):
    (tmp_path / "many.py").write_text("hit\n" * 120)

    result = search_codebase(ctx, "hit", max_results=50, offset=100)

    assert _match_numbers(result) == list(range(101, 121))
    assert "showing 101–120 of 120" in result


def test_offset_past_the_end_says_so(tmp_path, ctx):
    (tmp_path / "many.py").write_text("hit\n" * 120)

    result = search_codebase(ctx, "hit", offset=500)

    assert "No matches in range (120 total)" in result
    assert "No matches found" not in result


def test_negative_offset_is_a_validation_error(tmp_path, ctx):
    (tmp_path / "many.py").write_text("hit\n" * 5)

    result = search_codebase(ctx, "hit", offset=-1)

    assert isinstance(result, ToolError)
    assert result.category == "validation"
    assert "offset" in result


# ---------------------------------------------------------------- step 11


@pytest.fixture
def three_files(tmp_path, ctx):
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text("hit\n" * 30)
    return ctx


def test_files_after_the_page_are_counted(three_files):
    full = search_codebase(three_files, "hit", max_results=50)
    locations = search_codebase(
        three_files, "hit", max_results=50, output_format="locations"
    )

    assert "1 more file with matches not shown" in full
    assert "1 more file with matches not shown" in locations


def test_no_files_after_the_last_page(three_files):
    # preservation: only files after the page count (n2).
    result = search_codebase(three_files, "hit", max_results=10, offset=60)

    assert "more file" not in result


# ---------------------------------------------------------------- step 13


def test_hint_names_both_filters_when_hidden_files_may_be_ignored(tmp_path, ctx):
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text(".hidden/\n")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "x.py").write_text("needle\n")
    (tmp_path / "other.py").write_text("hay\n")

    result = search_codebase(ctx, "needle")

    assert "No matches found" in result
    assert "hidden paths (include_hidden=true)" in result
    assert "gitignored files (include_ignored=true)" in result

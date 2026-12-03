"""get_project_structure shows search_codebase's default file set (tier 2, item 1).

The tree used to come from the `tree` binary when it was on PATH, or from a
manual walker with its own ignore list, so what the model saw depended on the
machine, and neither path honoured .gitignore. It is now built from the files
search_codebase searches by default: the same excluded directories, no hidden
names, no gitignored files (D-T1).

Kind: red tests through the tool function on real trees; the node_modules red
and the hidden-name pin are red only where `tree` is installed (the gate
machine), preservation elsewhere. One internal-contract test covers the time
budget.
"""

import shutil
import subprocess
import time

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.builtins.utils_tools import get_project_structure


def _write(root, rel, text="x\n"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def git_repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is required")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def test_gitignored_paths_are_not_shown(git_repo):
    _write(git_repo, ".gitignore", "out/\n*.log\n")
    _write(git_repo, "out/build.txt")
    _write(git_repo, "logs/run.log")  # a directory holding only ignored files
    _write(git_repo, "src/a.py")

    tree = get_project_structure(ProjectContext(str(git_repo)), max_depth=3)

    assert "a.py" in tree
    assert "build.txt" not in tree
    assert "logs" not in tree and "run.log" not in tree


def test_node_modules_is_not_shown(tmp_path):
    _write(tmp_path, "node_modules/pkg/index.js")
    _write(tmp_path, "src/a.py")

    tree = get_project_structure(ProjectContext(str(tmp_path)), max_depth=3)

    assert "node_modules" not in tree
    assert "a.py" in tree


def test_hidden_names_are_not_shown(tmp_path):
    _write(tmp_path, ".github/ci.yml")
    _write(tmp_path, ".env", "KEY=1\n")
    _write(tmp_path, "src/a.py")

    tree = get_project_structure(ProjectContext(str(tmp_path)), max_depth=3)

    assert ".github" not in tree and "ci.yml" not in tree
    assert ".env" not in tree
    assert "a.py" in tree


def test_the_format_and_depth_are_the_fallbacks(tmp_path):
    """Pin: the manual tree's ASCII format, directories first, cut at max_depth."""
    project = tmp_path / "proj"
    _write(project, "README.md")
    _write(project, "src/a.py")
    _write(project, "src/pkg/deep.py")
    ctx = ProjectContext(str(project))

    assert get_project_structure(ctx, max_depth=3) == (
        ".\n"
        "|-- src/\n"
        "|   |-- pkg/\n"
        "|   |   `-- deep.py\n"
        "|   `-- a.py\n"
        "`-- README.md"
    )
    assert get_project_structure(ctx, max_depth=1) == ".\n|-- src/\n`-- README.md"


def test_a_spent_time_budget_cuts_the_tree_short(tmp_path):
    """Internal contract: past its deadline the walk stops and says so."""
    from ayder_cli.tools.builtins.utils_tools import _project_tree

    _write(tmp_path, "src/a.py")
    lines, cut_short = _project_tree(tmp_path, 3, deadline=time.monotonic() - 1)
    assert cut_short is True
    assert lines == ["."]

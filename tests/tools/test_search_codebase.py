"""Tests for codebase search functionality."""

import pytest
from unittest.mock import MagicMock

from ayder_cli.tools.builtins import search, utils_tools
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolSuccess

# Create a namespace object that mimicks the old 'impl' module
class ImplNamespace:
    pass

impl = ImplNamespace()
impl.search_codebase = search.search_codebase
impl.get_project_structure = utils_tools.get_project_structure


@pytest.fixture
def search_context(tmp_path):
    """Create a project context with test files."""
    # Create test files in tmp_path
    (tmp_path / "test_file.py").write_text(
        "def read_file():\n    return 'content'\n\ndef write_file():\n    pass\n"
    )
    (tmp_path / "another_file.py").write_text(
        "class MyTest:\n    def test_something(self):\n        # TODO: fix this\n        pass\n"
    )
    (tmp_path / "config.txt").write_text("DEBUG = True\nDEBUG_MODE = False\n")

    # Create subdirectory
    (tmp_path / "subdir").mkdir()
    (tmp_path / "subdir" / "nested.py").write_text("def nested_function():\n    return 42\n")

    return ProjectContext(str(tmp_path))


class TestSearchCodebase:
    """search_codebase on a real tree."""

    def test_basic_search(self, search_context):
        result = impl.search_codebase(search_context, "def read_file")

        assert isinstance(result, ToolSuccess)
        assert "Matches found: 1" in result
        assert "Line 1: def read_file():" in result

    def test_search_no_matches(self, search_context):
        result = impl.search_codebase(search_context, "nonexistent_pattern")

        assert isinstance(result, ToolSuccess)
        assert "No matches found" in result

    def test_case_insensitive_search(self, search_context):
        sensitive = impl.search_codebase(search_context, "READ_FILE")
        insensitive = impl.search_codebase(
            search_context, "READ_FILE", case_sensitive=False
        )

        assert "No matches found" in sensitive
        assert "def read_file" in insensitive

    def test_file_pattern_filter(self, search_context):
        result = impl.search_codebase(
            search_context, "DEBUG|def", file_pattern="*.py", output_format="files_only"
        )

        assert "test_file.py" in result
        assert "subdir/nested.py" in result
        assert "config.txt" not in result

    def test_max_results_limit(self, search_context):
        result = impl.search_codebase(search_context, "def", max_results=2)

        assert len([ln for ln in result.splitlines() if ln.startswith("Line ")]) == 2
        assert "Results truncated" in result

    def test_search_in_subdirectories(self, search_context):
        result = impl.search_codebase(search_context, "def", directory="subdir")

        assert "subdir/nested.py" in result
        assert "test_file.py" not in result

    def test_context_lines(self, search_context):
        result = impl.search_codebase(
            search_context, "def nested", context_lines=1, directory="subdir"
        )

        assert "Line 1: def nested_function():" in result
        assert "  2-     return 42" in result


@pytest.fixture
def structure_context(tmp_path):
    """Create a project context with realistic structure for structure tests."""
    # Create a realistic project structure
    (tmp_path / "src" / "myproject").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / ".venv").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "dist").mkdir()

    (tmp_path / "README.md").write_text("# My Project\n")
    (tmp_path / "src" / "myproject" / "__init__.py").write_text("")
    (tmp_path / "src" / "myproject" / "main.py").write_text("def main():\n    pass\n")
    (tmp_path / "tests" / "test_main.py").write_text("def test_something():\n    pass\n")

    return ProjectContext(str(tmp_path))


class TestGetProjectStructure:
    """Test get_project_structure functionality."""

    def test_structure_generation(self, structure_context):
        """Test that project structure is generated."""
        structure = impl.get_project_structure(structure_context, max_depth=2)
        assert "README.md" in structure
        assert "src" in structure
        assert "tests" in structure

    def test_structure_ignores_venv(self, structure_context):
        """Test that .venv directory is ignored."""
        structure = impl.get_project_structure(structure_context, max_depth=3)
        assert ".venv" not in structure

    def test_structure_ignores_pycache(self, structure_context):
        """Test that __pycache__ is ignored."""
        structure = impl.get_project_structure(structure_context, max_depth=3)
        assert "__pycache__" not in structure

    def test_structure_ignores_dist(self, structure_context):
        """Test that dist directory is ignored."""
        structure = impl.get_project_structure(structure_context, max_depth=3)
        assert "dist" not in structure

    def test_structure_includes_src(self, structure_context):
        """Test that src files are included."""
        structure = impl.get_project_structure(structure_context, max_depth=3)
        assert "src/myproject/main.py" in structure or "main.py" in structure

    def test_structure_includes_readme(self, structure_context):
        """Test that README is included."""
        structure = impl.get_project_structure(structure_context, max_depth=1)
        assert "README.md" in structure

    def test_max_depth_respected(self, structure_context):
        """Test that max_depth parameter limits recursion."""
        # With max_depth=1, should not see nested files deeply
        structure_shallow = impl.get_project_structure(structure_context, max_depth=1)
        # Should see top level dirs but maybe not contents
        assert "src" in structure_shallow
        
        # Checking logic might depend on how manual tree is implemented
        # manual tree shows files at current level + folders, recurses if depth < max
        # If max_depth=1, only root items.
        
        # Verify deeper items are present with more depth
        structure_deep = impl.get_project_structure(structure_context, max_depth=5)
        assert len(structure_deep) > len(structure_shallow)


def test_to_rel_failure_logs_error_type_only(loguru_caplog):
    """The relativisation fallback logs the exception CLASS, not its text.

    Path-conversion errors embed the offending path (and therefore whatever
    the searched tree is named) in their message, so only the type is logged.
    """
    sentinel = "/home/dev/secret-project/REL-CANARY-hunter2"
    ctx = MagicMock()
    ctx.to_relative.side_effect = TypeError(sentinel)

    assert search._to_rel(sentinel, ctx) == sentinel

    hits = [r for r in loguru_caplog.records
            if r["message"].startswith("Failed to convert path to relative:")]
    assert hits, "relativisation-failure record never emitted"
    assert hits[0]["level"].name == "DEBUG"
    assert hits[0]["message"] == "Failed to convert path to relative: TypeError"
    assert sentinel not in loguru_caplog.text
    assert "hunter2" not in loguru_caplog.text

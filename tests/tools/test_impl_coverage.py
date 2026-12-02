"""Additional tests for tools/impl.py to improve coverage."""

import json
import sys
import pytest
from unittest.mock import patch
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolSuccess, ToolError
from ayder_cli.tools.builtins import search, filesystem, shell, utils_tools

# Create a namespace object that mimicks the old 'impl' module
class ImplNamespace:
    pass

impl = ImplNamespace()
impl.search_codebase = search.search_codebase

impl.get_project_structure = utils_tools.get_project_structure
impl._generate_manual_tree = utils_tools._generate_manual_tree
impl.manage_environment_vars = utils_tools.manage_environment_vars

impl.read_file = filesystem.read_file
impl.file_editor = filesystem.file_editor
impl.file_explorer = filesystem.file_explorer
impl.MAX_FILE_SIZE = filesystem.MAX_FILE_SIZE

impl.bash = shell.bash


class TestGetProjectStructureEdgeCases:
    """Test get_project_structure() edge cases."""

    @patch("ayder_cli.tools.builtins.utils_tools.shutil.which")
    @patch("ayder_cli.tools.builtins.utils_tools.subprocess.run")
    def test_tree_fallback_on_error(self, mock_run, mock_which, tmp_path):
        """Test fallback to manual tree when tree command fails."""
        mock_which.return_value = "/usr/bin/tree"
        mock_run.side_effect = Exception("Tree failed")
        
        ctx = ProjectContext(str(tmp_path))
        result = impl.get_project_structure(ctx, max_depth=2)

        # Should return the manual tree fallback
        assert isinstance(result, str)
        assert len(result) > 0

    @patch("ayder_cli.tools.builtins.utils_tools.shutil.which")
    def test_manual_tree_no_tree_command(self, mock_which, tmp_path):
        """Test manual tree generation when tree not available."""
        mock_which.return_value = None
        
        ctx = ProjectContext(str(tmp_path))
        result = impl.get_project_structure(ctx, max_depth=2)

        assert isinstance(result, str)

    def test_manual_tree_max_depth_variations(self, tmp_path, monkeypatch):
        """Test manual tree with different max_depth values."""
        # Create nested structure
        (tmp_path / "level1").mkdir()
        (tmp_path / "level1" / "level2").mkdir()
        (tmp_path / "level1" / "level2" / "level3").mkdir()
        (tmp_path / "file1.txt").write_text("content")

        monkeypatch.chdir(tmp_path)
        ctx = ProjectContext(str(tmp_path))

        # Test depth 1 - only root level
        result_depth1 = impl._generate_manual_tree(ctx, max_depth=1)
        lines_depth1 = result_depth1.split("\n")

        # Test depth 3 - should show more levels
        result_depth3 = impl._generate_manual_tree(ctx, max_depth=3)
        lines_depth3 = result_depth3.split("\n")

        # Depth 3 should have more lines than depth 1
        assert len(lines_depth3) >= len(lines_depth1)

    def test_manual_tree_permission_error(self, tmp_path, monkeypatch):
        """Test manual tree with permission errors."""
        # Skip on Windows
        if sys.platform == 'win32':
            pytest.skip("Permission tests not applicable on Windows")

        # Create structure with restricted directory
        (tmp_path / "restricted").mkdir()
        (tmp_path / "public").mkdir()
        (tmp_path / "public" / "file.txt").write_text("content")

        # Restrict access
        (tmp_path / "restricted").chmod(0o000)

        try:
            monkeypatch.chdir(tmp_path)
            ctx = ProjectContext(str(tmp_path))
            result = impl._generate_manual_tree(ctx, max_depth=3)
            # Should complete without error even with permission error
            assert isinstance(result, str)
        finally:
            # Restore permissions
            (tmp_path / "restricted").chmod(0o755)


class TestReadFileEdgeCases:
    """Test read_file() edge cases."""

    def test_read_file_encoding_error(self, tmp_path, monkeypatch):
        """Test read_file with encoding issues."""
        test_file = tmp_path / "binary.txt"
        # Write binary content that can't be decoded as UTF-8
        test_file.write_bytes(b"\x80\x81\x82\x83")

        # Set up project context with tmp_path as root
        ctx = ProjectContext(str(tmp_path))

        result = impl.read_file(ctx, "binary.txt")

        # Should handle encoding error gracefully - errors='replace' should be used
        assert isinstance(result, str)

    def test_read_file_start_line_beyond_file(self, tmp_path):
        """Test read_file with start_line beyond file length."""
        test_file = tmp_path / "test.txt"
        test_file.write_text("Line 1\nLine 2\n")
        
        ctx = ProjectContext(str(tmp_path))
        result = impl.read_file(ctx, str(test_file), start_line=100)

        # Should handle gracefully (empty result or adjusted)
        assert isinstance(result, str)

    def test_read_file_string_line_numbers(self, tmp_path, monkeypatch):
        """Test read_file with string line numbers (converted to int)."""
        test_file = tmp_path / "test.txt"
        test_file.write_text("Line 1\nLine 2\nLine 3\n")

        # Set up project context with tmp_path as root
        ctx = ProjectContext(str(tmp_path))

        # Pass strings instead of ints
        result = impl.read_file(ctx, "test.txt", start_line="2", end_line="3")

        assert "2: Line 2" in result
        assert "3: Line 3" in result


class TestWriteFileNestedDirectories:
    """Test write_file() with nested directory creation."""

    def test_write_file_creates_parent_directories(self, tmp_path):
        """Test write_file creates parent directories automatically."""
        # Set up project context with tmp_path as root
        ctx = ProjectContext(str(tmp_path))

        # Write to a path with nested nonexistent directories
        result = impl.file_editor(ctx, "nonexistent_dir_xyz/subdir/file.txt", "write", content="content")

        # Should succeed and create directories
        assert isinstance(result, ToolSuccess)
        assert "Successfully wrote" in result

        # Verify file was created
        created_file = tmp_path / "nonexistent_dir_xyz" / "subdir" / "file.txt"
        assert created_file.exists()
        assert created_file.read_text() == "content"


class TestReplaceStringEdgeCases:
    """Test replace_string() edge cases."""

    def test_replace_string_empty_file(self, tmp_path, monkeypatch):
        """Test replace_string with empty file."""
        test_file = tmp_path / "empty.txt"
        test_file.write_text("")

        # Set up project context with tmp_path as root
        ctx = ProjectContext(str(tmp_path))

        result = impl.file_editor(ctx, "empty.txt", "replace", old_string="old", new_string="new")

        assert "not found" in result
        assert test_file.read_text() == ""


class TestListFilesSymlinks:
    """Test list_files() with symlinks."""

    def test_list_files_with_symlink(self, tmp_path, monkeypatch):
        """Test listing files including symlinks."""
        # Skip on Windows
        if sys.platform == 'win32':
            pytest.skip("Symlink tests not applicable on Windows")

        test_file = tmp_path / "real_file.txt"
        test_file.write_text("content")
        symlink = tmp_path / "link_file.txt"
        symlink.symlink_to(test_file)

        # Set up project context with tmp_path as root
        ctx = ProjectContext(str(tmp_path))

        result = impl.file_explorer(ctx, ".")
        files = json.loads(result)

        assert "real_file.txt" in files
        assert "link_file.txt" in files


class TestRunShellCommandTimeout:
    """Test bash() timeout handling."""

    @patch("ayder_cli.tools.builtins.shell.ProcessManager._terminate_tree")
    @patch("ayder_cli.tools.builtins.shell.subprocess.Popen")
    def test_bash_timeout(self, mock_popen, mock_kill, tmp_path):
        """Test bash timeout handling."""
        import subprocess
        mock_popen.return_value.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="sleep 100", timeout=60), ("", "")]

        ctx = ProjectContext(str(tmp_path))
        result = impl.bash(ctx, "sleep 100")

        assert isinstance(result, ToolError)
        assert result.category == "execution"
        assert "timed out" in result.lower()

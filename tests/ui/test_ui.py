"""Tests for ui.py module."""

from ayder_cli import ui


class TestDescribeToolAction:
    """Tests for describe_tool_action() function."""

    def test_file_editor(self):
        """Test description for file_editor tool."""
        result = ui.describe_tool_action("file_editor", {"file_path": "/tmp/test.txt"})
        assert "/tmp/test.txt" in result
        assert "will be modified" in result

    def test_read_file(self):
        """Test description for read_file tool."""
        result = ui.describe_tool_action("read_file", {"file_path": "/tmp/read.txt"})
        assert "/tmp/read.txt" in result
        assert "will be read" in result

    def test_file_explorer(self):
        """Test description for file_explorer tool."""
        result = ui.describe_tool_action("file_explorer", {"path": "/home"})
        assert "/home" in result
        assert "Exploring path" in result

    def test_file_explorer_default_directory(self):
        """Test description for file_explorer tool with default directory."""
        result = ui.describe_tool_action("file_explorer", {"path": "."})
        assert "." in result

    def test_bash(self):
        """Test description for bash tool."""
        result = ui.describe_tool_action("bash", {"command": "ls -la"})
        assert "ls -la" in result
        assert "will be executed" in result

    def test_unknown_tool(self):
        """Test description for unknown tool."""
        result = ui.describe_tool_action("unknown_tool", {"arg": "value"})
        assert "unknown_tool" in result
        assert "will be called" in result

    def test_with_string_args(self):
        """Test with JSON string arguments."""
        args_json = '{"file_path": "/tmp/test.txt", "content": "hello"}'
        result = ui.describe_tool_action("file_editor", args_json)
        assert "/tmp/test.txt" in result

    def test_with_dict_args(self):
        """Test with dict arguments directly."""
        args_dict = {"file_path": "/path/to/file"}
        result = ui.describe_tool_action("file_editor", args_dict)
        assert "/path/to/file" in result

    def test_with_invalid_json_string(self):
        """Test with invalid JSON string."""
        result = ui.describe_tool_action("file_editor", "not valid json")
        # Should fallback to empty args and use default template
        assert "will be modified" in result

    def test_missing_required_args(self):
        """Test with missing required arguments."""
        result = ui.describe_tool_action("file_editor", {})
        assert "unknown" in result

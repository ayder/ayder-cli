"""How ui.py describes a call of search_codebase."""

from ayder_cli import ui


class TestDescribeToolActionSearchCodebase:
    """Tests for describe_tool_action() search_codebase."""

    def test_search_codebase_basic(self):
        """Test description for search_codebase with pattern only."""
        result = ui.describe_tool_action("search_codebase", {"pattern": "test_pattern"})
        assert "Codebase will be searched" in result
        assert "test_pattern" in result

    def test_search_codebase_with_file_pattern(self):
        """Test description for search_codebase with pattern and file_pattern."""
        result = ui.describe_tool_action("search_codebase", {
            "pattern": "foo",
            "file_pattern": "*.py"
        })
        assert "Codebase will be searched" in result
        assert "foo" in result
        assert "*.py" in result
        assert "in files matching" in result

    def test_search_codebase_default_pattern(self):
        """Test description for search_codebase with missing pattern."""
        result = ui.describe_tool_action("search_codebase", {})
        assert "Codebase will be searched" in result
        assert "unknown" in result

    def test_search_codebase_with_json_string(self):
        """Test search_codebase with JSON string arguments."""
        args_json = '{"pattern": "search_term", "file_pattern": "*.js"}'
        result = ui.describe_tool_action("search_codebase", args_json)
        assert "search_term" in result
        assert "*.js" in result

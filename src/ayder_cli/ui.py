"""How a tool call reads for the user who is asked to confirm it."""

import json
import re


def describe_tool_action(fname, args):
    """Generate a human-friendly description of what a tool call will do.

    Uses description_template from ToolDefinition for schema-driven descriptions.
    Falls back to generic description if tool or template not found.
    """
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}

    # Special case for search_codebase with file_pattern (needs dynamic extension)
    if fname == "search_codebase":
        pattern = args.get("pattern", "unknown")
        file_pattern = args.get("file_pattern")
        desc = f"Codebase will be searched for pattern '{pattern}'"
        if file_pattern:
            desc += f" in files matching '{file_pattern}'"
        return desc

    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME
    from ayder_cli.tools.normalization import canonicalize_arguments

    tool_def = TOOL_DEFINITIONS_BY_NAME.get(fname)
    if tool_def and tool_def.description_template:
        try:
            format_args = canonicalize_arguments(fname, args)  # aliases, as the executor reads them
            if "task_id" in format_args and isinstance(format_args["task_id"], int):
                format_args["task_id"] = f"{format_args['task_id']:03d}"
            if fname == "list_files" and "directory" not in format_args:
                format_args["directory"] = "."
            # Provide default 'unknown' for missing template parameters
            param_names = re.findall(r"\{(\w+)", tool_def.description_template)
            for param in param_names:
                if param not in format_args:
                    format_args[param] = "unknown"
            return tool_def.description_template.format(**format_args)
        except (KeyError, ValueError, TypeError):
            pass

    return f"{fname} will be called"

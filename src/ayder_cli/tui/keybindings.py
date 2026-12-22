"""Central keybinding registry for the TUI.

Single source of truth for all keybindings. The help modal
reads from this at render time — add new bindings here and
they automatically appear in Ctrl+H help.
"""

KEYBINDING_REGISTRY: list[tuple[str, str, str]] = [
    # (key_display, description, category)
    # Navigation
    ("Ctrl+PgUp/PgDn", "Scroll chat line", "Navigation"),
    ("PgUp/PgDn", "Scroll chat page", "Navigation"),
    ("Home/End", "Top/Bottom of chat", "Navigation"),
    # Chat
    ("Enter", "Send message", "Chat"),
    ("Shift+Enter / Ctrl+J", "New line", "Chat"),
    ("\u2191/\u2193", "History (at first/last char) / move line", "Chat"),
    ("Tab", "Complete /command", "Chat"),
    # Items
    ("Ctrl+O", "Expand tool and agent items", "Items"),
    ("Ctrl+T", "Expand thinking", "Items"),
    ("Ctrl+G", "Expand agent items", "Items"),
    # General
    ("Ctrl+L", "Redraw the screen", "General"),
    ("Ctrl+C", "Copy selected text, else cancel", "General"),
    ("Ctrl+X", "Cancel generation", "General"),
    ("Esc", "Clear the selection; cancel a compaction or the wait for the model's limits", "General"),
    ("Ctrl+P", "Command palette; Theme sets the colours", "General"),
    ("Ctrl+H", "Show help", "General"),
    ("Ctrl+Q", "Quit", "General"),
]

_CATEGORY_ORDER = ["Navigation", "Chat", "Items", "General"]


def get_keybindings_by_category() -> dict[str, list[tuple[str, str]]]:
    """Return keybindings grouped by category in display order.

    Returns:
        Ordered dict of {category: [(key_display, description), ...]}.
    """
    grouped: dict[str, list[tuple[str, str]]] = {c: [] for c in _CATEGORY_ORDER}
    for key, desc, cat in KEYBINDING_REGISTRY:
        grouped[cat].append((key, desc))
    return grouped

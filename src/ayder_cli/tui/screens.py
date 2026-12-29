"""Modal screens for the TUI: confirm, permission, safe mode, select, task edit, help, evren terms."""

from typing import TypeVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, Input, Label, Markdown, Static, TextArea
from textual.screen import ModalScreen
from rich.text import Text

from ayder_cli.providers.evren import EvrenTerms
from ayder_cli.tui.keybindings import get_keybindings_by_category
from ayder_cli.tui.types import ConfirmResult
from ayder_cli.tui.widgets import TextBlock
from ayder_cli.log import get_logger

logger = get_logger("ui")

_R = TypeVar("_R")


class AnswerOnceScreen(ModalScreen[_R]):
    """A modal screen that dismisses with its first answer only.

    Two answer keys queued together (a paste, a double tap while the app is busy) reach the
    handler before the screen is popped. A second dismiss of the same screen raises
    ScreenStackError, or, when the screen sits above another modal, pops that one too.
    """

    _answered = False

    def _answer(self, result: _R) -> None:
        if self._answered:
            return
        self._answered = True
        self.dismiss(result)


class CLIConfirmScreen(AnswerOnceScreen[ConfirmResult | None]):
    """
    CLI-style 3-option confirmation screen.
    Options: approve, deny, or provide custom instructions.
    """

    OPTIONS = [
        ("approve", "Yes, allow this action"),
        ("deny", "No, deny this action"),
        ("instruct", "Provide custom instructions"),
    ]

    # Ctrl+C follows the chat's rule: selected text is copied, otherwise the app's cancel action
    # runs. Both bindings are declared because a lone ctrl+c binding replaces the inherited copy
    # one; each copy action skips when nothing is selected, so the key falls through to the cancel.
    BINDINGS = [
        Binding("ctrl+c", "screen.copy_text", "Copy selected text", show=False),
        Binding("ctrl+c", "app.cancel", "Cancel turn", show=False),
    ]

    def __init__(
        self,
        title: str,
        description: str,
        diff_content: str | None = None,
        action_name: str = "Confirm",
    ):
        super().__init__()
        self.title_text = title
        self.description = description
        self.diff_content = diff_content
        self.action_name = action_name
        self.selected_index = 0
        self._retired = False

    def retire(self) -> None:
        """Close the dialog without an answer, for a waiter that ended (R14).

        When the dialog is the active screen it is dismissed now. When another screen is above
        it, that screen stays, and the dialog dismisses itself once it is active again. A waiter
        cancelled by the app's own shutdown finds no screens left; ``is_active`` is then False,
        and nothing here may raise in place of the cancellation.
        """
        if self.is_active:
            self._answer(None)
        else:
            self._retired = True

    def on_screen_resume(self) -> None:
        if self._retired:
            self._answer(None)

    def on_mount(self) -> None:
        # Hidden by the theme CSS until "Instruct" is chosen. Textual's auto-focus does not skip a
        # widget hidden that way, and a focused input takes the y/n keys as text.
        input_widget = self.query_one("#instruction-input", Input)
        input_widget.can_focus = False
        if input_widget.has_focus:
            self.set_focus(None)  # with a diff pane, auto-focus already chose the pane

    def compose(self) -> ComposeResult:
        """Compose the modal."""
        with Vertical():
            yield Label(f"? Tool: {self.title_text}", classes="prompt", markup=False)
            yield Label(self.description, classes="description", markup=False)

            if self.diff_content:
                diff_text = self._render_diff()
                with VerticalScroll(classes="diff-container", id="diff-scroll"):
                    yield TextBlock(diff_text, id="diff-content")

            list_content = self._render_list()
            yield TextBlock(list_content, id="option-list", classes="option-list")

            yield Input(placeholder="Type your instructions...", id="instruction-input")

            yield Label(
                "↑↓ navigate, PgUp/PgDn scroll diff, Enter select, Y/N shortcut, Esc cancel",
                classes="hint",
            )

    def _render_list(self) -> Text:
        """Render the 3-option list with current highlight."""
        result = Text()
        for i, (_, display) in enumerate(self.OPTIONS):
            if i == self.selected_index:
                result.append(" → ", style="bold cyan")
                result.append(display, style="bold white")
            else:
                result.append("   ", style="dim")
                result.append(display, style="white")
            result.append("\n")
        return result

    def _update_display(self) -> None:
        """Update the list display after navigation."""
        list_widget = self.query_one("#option-list", Static)
        list_widget.update(self._render_list())

    def _render_diff(self) -> Text:
        """Render diff content with syntax highlighting."""
        if self.diff_content is None:
            return Text("No diff content available")
        lines = self.diff_content.split("\n")
        result = Text()
        in_header = True  # ---/+++ are file headers only before the first hunk

        for line in lines:
            line = line.rstrip("\n")
            if line.startswith("@@"):
                in_header = False
                result.append(line + "\n", style="cyan")
            elif in_header and line.startswith(("---", "+++")):
                result.append(line + "\n", style="dim")
            elif line.startswith("-"):
                result.append(line + "\n", style="red")
            elif line.startswith("+"):
                result.append(line + "\n", style="green")
            else:
                result.append(line + "\n", style="dim")

        return result

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle instruction input submission."""
        text = event.value.strip()
        if text:
            self._answer(ConfirmResult("instruct", instructions=text))
        else:
            # Empty input, go back to list
            self._hide_instructions()
            self._update_display()

    def on_key(self, event) -> None:
        """Handle keyboard navigation and shortcuts."""
        # Don't intercept keys when instruction input is focused
        input_widget = self.query_one("#instruction-input", Input)
        if input_widget.display and input_widget.has_focus:
            if event.key.lower() == "escape":
                event.stop()
                self._hide_instructions()
                self._update_display()
            return

        key = event.key.lower()

        if key in ("pageup", "pagedown"):
            event.stop()
            try:
                diff_scroll = self.query_one("#diff-scroll", VerticalScroll)
                if key == "pageup":
                    diff_scroll.scroll_page_up(animate=False)
                else:
                    diff_scroll.scroll_page_down(animate=False)
            except NoMatches:
                pass          # no diff pane on this confirm screen — nothing to scroll
            except Exception:  # noqa: BLE001 - key-handler guard: residual after NoMatches; a raise in on_key would kill the app
                logger.opt(exception=True).debug("Diff pane scroll failed")
            return

        if key in ("up", "k"):
            event.stop()
            self.selected_index = max(0, self.selected_index - 1)
            self._update_display()
        elif key in ("down", "j"):
            event.stop()
            self.selected_index = min(len(self.OPTIONS) - 1, self.selected_index + 1)
            self._update_display()
        elif key in ("enter", "return"):
            event.stop()
            self._select_current()
        elif key == "y":
            event.stop()
            self._answer(ConfirmResult("approve"))
        elif key in ("n", "escape", "q"):
            event.stop()
            self._answer(None)

    def _select_current(self) -> None:
        """Select the currently highlighted option."""
        action = self.OPTIONS[self.selected_index][0]
        if action == "approve":
            self._answer(ConfirmResult("approve"))
        elif action == "deny":
            self._answer(ConfirmResult("deny"))
        elif action == "instruct":
            input_widget = self.query_one("#instruction-input", Input)
            input_widget.can_focus = True
            input_widget.display = True
            input_widget.focus()

    def _hide_instructions(self) -> None:
        """Hide the instruction input; while hidden it cannot take focus."""
        input_widget = self.query_one("#instruction-input", Input)
        input_widget.display = False
        input_widget.can_focus = False


class CLIPermissionScreen(AnswerOnceScreen[set | None]):
    """
    CLI-style permission toggle screen.
    Allows enabling/disabling tool permission categories.
    """

    def __init__(self, current_permissions: set):
        super().__init__()
        self._permissions = set(current_permissions)
        self.selected_index = 0
        self._items = [
            ("r", "Read", "Auto-approve read tools (always enabled)"),
            ("w", "Write", "Auto-approve write tools"),
            ("x", "Execute", "Auto-approve execute tools (bash, ...)"),
            ("http", "HTTP", "Auto-approve web tools (fetch_web)"),
        ]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("? Permissions", classes="prompt")
            yield Label(
                "Toggle which tool categories are auto-approved", classes="description"
            )
            yield TextBlock(self._render_list(), id="perm-list", classes="option-list")
            yield Label(
                "↑↓ navigate, Space/Enter toggle, Esc apply & close", classes="hint"
            )

    def _render_list(self) -> Text:
        result = Text()
        for i, (perm, label, desc) in enumerate(self._items):
            is_selected = i == self.selected_index
            is_enabled = perm in self._permissions
            is_locked = perm == "r"

            # Checkbox
            if is_enabled:
                checkbox = "[✓]" if not is_locked else "[✓]"
            else:
                checkbox = "[ ]"

            # Arrow indicator
            if is_selected:
                result.append(" → ", style="bold cyan")
                result.append(
                    f"{checkbox} ", style="bold green" if is_enabled else "bold dim"
                )
                result.append(f"{label}", style="bold white")
                result.append(f"  {desc}", style="dim")
            else:
                result.append("   ", style="dim")
                result.append(f"{checkbox} ", style="green" if is_enabled else "dim")
                result.append(f"{label}", style="white")
                result.append(f"  {desc}", style="dim")

            if is_locked:
                result.append(" (locked)", style="dim italic")

            result.append("\n")
        return result

    def _update_display(self) -> None:
        list_widget = self.query_one("#perm-list", Static)
        list_widget.update(self._render_list())

    def on_key(self, event) -> None:
        key = event.key.lower()

        if key in ("up", "k"):
            event.stop()
            self.selected_index = max(0, self.selected_index - 1)
            self._update_display()
        elif key in ("down", "j"):
            event.stop()
            self.selected_index = min(len(self._items) - 1, self.selected_index + 1)
            self._update_display()
        elif key in ("space", "enter", "return"):
            event.stop()
            perm = self._items[self.selected_index][0]
            if perm != "r":  # Read is always locked on
                if perm in self._permissions:
                    self._permissions.discard(perm)
                else:
                    self._permissions.add(perm)
                self._update_display()
        elif key in ("escape", "q"):
            event.stop()
            self._answer(self._permissions)


class CLISelectScreen(AnswerOnceScreen[str | None]):
    """
    CLI-style selection screen with up/down navigation.
    Appears as an overlay at the bottom with a selectable list.
    Returns the selected value or None if cancelled.
    """

    def __init__(
        self,
        title: str,
        items: list[tuple[str, str]],
        current: str = "",
        description: str = "",
    ):
        """
        Initialize the select screen.

        Args:
            title: The title/prompt to display
            items: List of (value, display_text) tuples
            current: Currently selected value (to highlight)
            description: Optional description text
        """
        super().__init__()
        self.title_text = title
        self.items = items
        self.current_value = current
        self.description = description
        self.selected_index = 0

        # Find current index
        for i, (value, _) in enumerate(items):
            if value == current:
                self.selected_index = i
                break

    def compose(self) -> ComposeResult:
        """Compose the selection modal."""
        with Vertical():
            yield Label(f"? {self.title_text}", classes="prompt", markup=False)

            if self.description:
                yield Label(self.description, classes="description", markup=False)

            # Build the list display
            list_content = self._render_list()
            yield TextBlock(list_content, id="select-list", classes="select-list")

            yield Label(
                "↑↓ to navigate, Enter to select, Esc to cancel", classes="hint"
            )

    MAX_VISIBLE = 15

    def _render_list(self) -> Text:
        """Render a windowed view of the list with current highlight."""
        result = Text()
        total = len(self.items)

        # Calculate viewport window centered around selected_index
        half = self.MAX_VISIBLE // 2
        start = max(0, self.selected_index - half)
        end = min(total, start + self.MAX_VISIBLE)
        # Re-anchor start if end hit the ceiling
        start = max(0, end - self.MAX_VISIBLE)

        if start > 0:
            result.append(f"  ↑ {start} more above\n", style="dim")

        for i in range(start, end):
            value, display = self.items[i]
            is_selected = i == self.selected_index
            is_current = value == self.current_value

            if is_selected:
                result.append(" → ", style="bold cyan")
                if is_current:
                    result.append(f"{display}", style="bold green")
                    result.append(" (current)", style="dim green")
                else:
                    result.append(f"{display}", style="bold white")
            else:
                result.append("   ", style="dim")
                if is_current:
                    result.append(f"{display}", style="green")
                    result.append(" (current)", style="dim")
                else:
                    result.append(f"{display}", style="white")

            result.append("\n")

        remaining = total - end
        if remaining > 0:
            result.append(f"  ↓ {remaining} more below\n", style="dim")

        return result

    def _update_display(self) -> None:
        """Update the list display after navigation."""
        list_widget = self.query_one("#select-list", Static)
        list_widget.update(self._render_list())

    def on_key(self, event) -> None:
        """Handle keyboard navigation."""
        key = event.key.lower()

        if key in ("up", "k"):
            event.stop()
            self.selected_index = max(0, self.selected_index - 1)
            self._update_display()
        elif key in ("down", "j"):
            event.stop()
            self.selected_index = min(len(self.items) - 1, self.selected_index + 1)
            self._update_display()
        elif key in ("enter", "return"):
            event.stop()
            if self.items:
                self._answer(self.items[self.selected_index][0])
            else:
                self._answer(None)
        elif key in ("escape", "q"):
            event.stop()
            self._answer(None)


class CLIMultiSelectScreen(AnswerOnceScreen[set[str] | None]):
    """
    CLI-style multi-selection screen with toggle support.
    Returns a set of selected values on confirm, or None on cancel.
    """

    def __init__(
        self,
        title: str,
        items: list[tuple[str, str]],
        selected: set[str] | None = None,
        description: str = "",
    ):
        super().__init__()
        self.title_text = title
        self.items = items
        self.selected = set(selected) if selected else set()
        self.description = description
        self.selected_index = 0

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"? {self.title_text}", classes="prompt", markup=False)
            if self.description:
                yield Label(self.description, classes="description", markup=False)
            list_content = self._render_list()
            yield TextBlock(list_content, id="select-list", classes="select-list")
            yield Label(
                "↑↓ navigate, Space to toggle, Enter to confirm, Esc to cancel",
                classes="hint",
            )

    MAX_VISIBLE = 15

    def _render_list(self) -> Text:
        result = Text()
        total = len(self.items)
        half = self.MAX_VISIBLE // 2
        start = max(0, self.selected_index - half)
        end = min(total, start + self.MAX_VISIBLE)
        start = max(0, end - self.MAX_VISIBLE)

        if start > 0:
            result.append(f"  ↑ {start} more above\n", style="dim")

        for i in range(start, end):
            value, display = self.items[i]
            is_highlighted = i == self.selected_index
            is_checked = value in self.selected
            mark = "x" if is_checked else " "

            if is_highlighted:
                result.append(" → ", style="bold cyan")
                result.append(f"[{mark}] {display}", style="bold white")
            else:
                result.append("   ", style="dim")
                result.append(f"[{mark}] {display}", style="white")
            result.append("\n")

        remaining = total - end
        if remaining > 0:
            result.append(f"  ↓ {remaining} more below\n", style="dim")

        return result

    def _update_display(self) -> None:
        list_widget = self.query_one("#select-list", Static)
        list_widget.update(self._render_list())

    def _toggle_current(self) -> None:
        if not self.items:
            return
        value = self.items[self.selected_index][0]
        if value in self.selected:
            self.selected.discard(value)
        else:
            self.selected.add(value)

    def on_key(self, event) -> None:
        key = event.key.lower()
        if key in ("up", "k"):
            event.stop()
            self.selected_index = max(0, self.selected_index - 1)
            self._update_display()
        elif key in ("down", "j"):
            event.stop()
            self.selected_index = min(
                len(self.items) - 1, self.selected_index + 1
            )
            self._update_display()
        elif key == "space":
            event.stop()
            self._toggle_current()
            self._update_display()
        elif key in ("enter", "return"):
            event.stop()
            self._answer(self.selected.copy())
        elif key in ("escape", "q"):
            event.stop()
            self._answer(None)


class TaskEditScreen(ModalScreen[str | None]):
    """
    In-app task editor screen with a TextArea.
    Returns the edited content on save, or None on cancel.
    Styled via theme CSS (same bottom-panel pattern as other modals).
    """

    BINDINGS = [
        ("ctrl+s", "save", "Save"),
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(self, title: str, content: str):
        super().__init__()
        self.title_text = title
        self.initial_content = content

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"Editing: {self.title_text}", classes="prompt", markup=False)
            yield TextArea(self.initial_content, id="task-editor", language="markdown")
            yield Label("Ctrl+S save • Esc cancel", classes="hint")

    def on_mount(self) -> None:
        editor = self.query_one("#task-editor", TextArea)
        editor.focus()

    def action_save(self) -> None:
        editor = self.query_one("#task-editor", TextArea)
        self.dismiss(editor.text)

    def action_cancel(self) -> None:
        self.dismiss(None)


def context_lines(row: dict) -> list[str]:
    """Plain context details shared by the picker and chat listing."""
    lines = []
    for entry in row.get("contexts", []):
        peers = ", ".join(entry["other_agents"])
        run = f"run #{entry['run_id']}" if entry["run_id"] is not None else "idle"
        place = (entry["branch"] or "project").replace("\n", " ").replace("\r", " ")
        lines.append(
            f"{entry['id']} · {place} · {entry['message_count']} messages · "
            f"{entry['characters']} chars · {entry['tokens']} tokens · {run}"
            + (f" · shared with {peers}" if peers else "")
            + (f" · {entry['worktree_path']}" if entry.get("worktree_path") else "")
        )
    return lines


class AgentListScreen(AnswerOnceScreen[str | None]):
    """
    Modal popup listing all configured agents with live status.

    Returns the selected agent name on Enter, or None on Esc.
    Refreshes the visible status snapshot from the registry on a timer
    while the screen is mounted.
    """

    REFRESH_INTERVAL = 1.0  # seconds; status pulled from registry

    def __init__(self, registry, initial: dict | None = None):
        super().__init__()
        self._registry = registry
        self._snapshot: list[dict] = []
        self.selected_index = 0
        from textual.timer import Timer

        self._refresh_handle: Timer | None = None
        # Both live-refresh paths below run on a 1 s timer, so each records its
        # stack once and then switches itself off; a persistent failure must not
        # write one traceback per tick.
        self._snapshot_refresh_off = False
        self._display_refresh_off = False
        self._problem: str | None = None
        if initial is None:
            self._refresh_snapshot()
        else:
            self._snapshot = initial["agents"]
            self._problem = initial.get("problem")

    def _refresh_snapshot(self) -> None:
        """Pull the latest agent rows from the registry."""
        if self._registry is None:
            self._snapshot = []
            return
        if self._snapshot_refresh_off:
            return                      # gave up refreshing; keep the last rows
        try:
            payload = self._registry.list_payload()
            self._snapshot = payload["agents"]
            self._problem = payload.get("problem")
        except Exception:  # noqa: BLE001 - registry snapshot guard: a failing refresh disables itself instead of killing the screen
            self._snapshot_refresh_off = True
            logger.opt(exception=True).warning(
                "Agent status refresh failed; live refresh stopped for this screen"
            )
            self._snapshot = []

    def _clamp_index(self) -> None:
        if not self._snapshot:
            self.selected_index = 0
            return
        if self.selected_index < 0:
            self.selected_index = 0
        elif self.selected_index >= len(self._snapshot):
            self.selected_index = len(self._snapshot) - 1

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("? Agents", classes="prompt", markup=False)
            yield Label(
                "Live agent status — Enter to select, Esc to cancel",
                classes="description",
                markup=False,
            )
            with VerticalScroll(classes="select-list"):
                yield TextBlock(self._render_list(), id="agent-list")
            yield Label(
                "↑↓ select, PgUp/PgDn scroll details, Enter to fill /agent <name>, Esc cancel",
                classes="hint",
            )

    def on_mount(self) -> None:
        self._refresh_handle = self.set_interval(
            self.REFRESH_INTERVAL, self._on_tick
        )

    def on_unmount(self) -> None:
        if self._refresh_handle is not None:
            self._refresh_handle.stop()
            self._refresh_handle = None

    def _on_tick(self) -> None:
        self._refresh_snapshot()
        self._clamp_index()
        self._update_display()

    MAX_VISIBLE = 15

    def _render_list(self) -> Text:
        """Render the agent list with live status icons."""
        result = Text()
        if not self._snapshot:
            from ayder_cli.agents.catalog import IMPORT_HINT

            result.append(f"  {self._problem or IMPORT_HINT}\n", style="dim")
            return result

        if self._problem:
            result.append(f"  {self._problem}\n", style="red")
        total = len(self._snapshot)
        half = self.MAX_VISIBLE // 2
        start = max(0, self.selected_index - half)
        end = min(total, start + self.MAX_VISIBLE)
        start = max(0, end - self.MAX_VISIBLE)

        if start > 0:
            result.append(f"  ↑ {start} more above\n", style="dim")

        name_width = max(
            (len(row.get("name", "?") or "?") for row in self._snapshot), default=0
        )
        model_width = max(
            (len(row.get("model", "") or "") for row in self._snapshot), default=0
        )

        for i in range(start, end):
            row = self._snapshot[i]
            name = row.get("name", "?")
            model = row.get("model", "") or ""
            status = row.get("status", "unknown")
            count = int(row.get("running_count", 0) or 0)
            description = row.get("description", "") or ""
            description = description.strip().partition("\n")[0]
            if len(description) > 60:
                description = description[:57] + "..."

            is_selected = i == self.selected_index

            if is_selected:
                result.append(" → ", style="bold cyan")
            else:
                result.append("   ", style="dim")

            icon, icon_style, label, label_style = self._status_decoration(status)
            result.append(icon + " ", style=icon_style)
            result.append(
                f"{name:<{name_width}}",
                style="bold white" if is_selected else "white",
            )
            result.append(
                f"  {model:<{model_width}}",
                style="cyan" if model else "dim",
            )
            result.append(f"  {label}", style=label_style)
            if count > 1:
                result.append(f" x{count}", style="bold yellow")
            if source := row.get("source"):
                result.append(f" ({source})", style="dim")
            if row.get("problem"):
                result.append(f"  — {row['problem']}", style="red")
            elif description:
                result.append(f"  — {description}", style="dim")
            result.append("\n")
            for line in context_lines(row):
                result.append(f"     {line}\n", style="dim")

        remaining = total - end
        if remaining > 0:
            result.append(f"  ↓ {remaining} more below\n", style="dim")

        return result

    @staticmethod
    def _status_decoration(status: str) -> tuple[str, str, str, str]:
        """Map status string to (icon, icon_style, label, label_style)."""
        if status == "running":
            return ("▶", "bold yellow", "working", "yellow")
        if status == "idle":
            return ("○", "green", "idle", "green")
        if status == "completed":
            return ("✓", "bold green", "completed", "green")
        if status == "timeout":
            return ("⏱", "bold yellow", "timeout", "yellow")
        if status in ("error", "refused"):
            return ("✗", "bold red", status, "red")
        return ("·", "dim", status, "dim")

    def _update_display(self) -> None:
        if self._display_refresh_off:
            return
        try:
            list_widget = self.query_one("#agent-list", Static)
        except NoMatches:
            return                      # not composed yet, or already unmounted
        except Exception:  # noqa: BLE001 - redraw guard: residual after NoMatches; a failing redraw disables itself instead of killing the screen
            self._display_refresh_off = True
            logger.opt(exception=True).warning(
                "Agent list redraw failed; live redraw stopped for this screen"
            )
            return
        list_widget.update(self._render_list())

    def on_key(self, event) -> None:
        key = event.key.lower()
        if key in ("up", "k"):
            event.stop()
            self.selected_index = max(0, self.selected_index - 1)
            self._update_display()
        elif key in ("down", "j"):
            event.stop()
            self.selected_index = min(
                max(0, len(self._snapshot) - 1), self.selected_index + 1
            )
            self._update_display()
        elif key in ("enter", "return"):
            event.stop()
            if self._snapshot:
                self._answer(self._snapshot[self.selected_index].get("name"))
            else:
                self._answer(None)
        elif key in ("escape", "q"):
            event.stop()
            self._answer(None)


# Ctrl+C copies through OSC 52, which some terminals ignore or ask about; the
# terminal's own selection still works with a modifier (mouse support is on).
SELECT_TEXT_HINT = (
    "Drag to select text; Ctrl+C copies it if the terminal allows clipboard access."
    " Hold Shift (Option in iTerm2 and Terminal.app) for the terminal's own selection."
)


class CLIHelpScreen(ModalScreen[None]):
    """Centered help modal showing all keybindings, dynamically generated."""

    BINDINGS = [
        ("escape", "dismiss_help", "Close"),
        ("ctrl+h", "dismiss_help", "Close"),
    ]

    def _build_help_text(self) -> str:
        """Build formatted help text from keybinding registry."""
        grouped = get_keybindings_by_category()
        lines: list[str] = []
        for category, entries in grouped.items():
            lines.append(f"  {category}")
            for key, desc in entries:
                lines.append(f"    {key:<16}{desc}")
            lines.append("")
        lines.append(f"  {SELECT_TEXT_HINT}")
        lines.append("")
        lines.append("          Press Esc to close")
        return "\n".join(lines)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Help", classes="prompt")
            yield Static(self._build_help_text(), id="help-content")

    def action_dismiss_help(self) -> None:
        self.dismiss(None)


class EvrenTermsScreen(ModalScreen[bool]):
    """Shows the evren terms of use; dismisses True on Approve, False on Deny.

    Deny holds focus when the modal opens so a stray Enter never accepts.
    """

    BINDINGS = [("escape", "deny", "Deny")]

    def __init__(self, terms: EvrenTerms) -> None:
        super().__init__()
        self.terms = terms

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(
                f"evren — Terms of Use v{self.terms.version}", classes="prompt", markup=False
            )
            with VerticalScroll(id="terms-scroll"):
                yield Markdown(self.terms.content, id="terms-content")
            with Horizontal(id="terms-buttons"):
                yield Button("Approve", id="terms-approve", variant="success")
                yield Button("Deny", id="terms-deny", variant="error")

    def on_mount(self) -> None:
        self.query_one("#terms-deny", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "terms-approve")

    def action_deny(self) -> None:
        self.dismiss(False)

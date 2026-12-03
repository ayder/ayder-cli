"""Task-file edits hold a cross-process lock (tier 1, plan C1).

Two ayder processes, or ayder and a dispatched agent in another process,
can edit the same task file. Thread locks serialize only one process, so a
read-modify-write in one process could discard the other's write. Edits now
hold an exclusive flock on .ayder/tasks/.lock.

Kind: red test with a real second process; skipped where fcntl is missing
(Windows, where the lock is a documented no-op).
"""

import subprocess
import sys

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError, ToolSuccess
from ayder_cli.tools.builtins.task_tool import task

pytest.importorskip("fcntl")

# The other process: take the lock, read, say ready, hold it a second, then
# write back what it read plus its own section.
_CHILD = """
import fcntl, sys, time
lock_path, task_path = sys.argv[1], sys.argv[2]
with open(lock_path, "a") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    text = open(task_path, encoding="utf-8").read()
    print("ready", flush=True)
    time.sleep(1)
    with open(task_path, "w", encoding="utf-8") as fh:
        fh.write(text.rstrip("\\n") + "\\n\\n## Child\\n\\nfrom the other process\\n")
    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
"""


@pytest.fixture
def ctx(tmp_path):
    return ProjectContext(str(tmp_path))


@pytest.mark.timeout(15)
def test_an_update_waits_for_another_process_holding_the_lock(ctx, tmp_path):
    assert isinstance(task(ctx, action="create", title="Shared", body="start"), ToolSuccess)
    tasks_dir = tmp_path / ".ayder" / "tasks"
    task_path = next(tasks_dir.glob("TASK-001-*.md"))

    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(tasks_dir / ".lock"), str(task_path)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"  # the child has read the file
        result = task(ctx, action="update", identifier="1", section="Parent",
                      content="from this process")
        assert isinstance(result, ToolSuccess)
    finally:
        assert child.wait(timeout=10) == 0

    text = task_path.read_text(encoding="utf-8")
    assert "## Child" in text
    assert "## Parent" in text


def test_create_takes_the_lock_and_listing_skips_it(ctx, tmp_path):
    """Create takes the lock too, and the lock file stays invisible to listing."""
    assert isinstance(task(ctx, action="create", title="Only", body="x"), ToolSuccess)
    assert (tmp_path / ".ayder" / "tasks" / ".lock").exists()
    listed = task(ctx, action="list", status="all")
    assert "TASK-001" in listed
    assert ".lock" not in listed


def test_a_lock_that_cannot_be_opened_is_a_self_correctable_error(ctx, tmp_path):
    """Red (C2): a symlinked .lock leaked the raw OSError, with the absolute path,
    out of the tool. It is now an execution error naming the file and the remedy."""
    from ayder_cli.tools.registry import create_default_registry

    assert isinstance(task(ctx, action="create", title="Locked", body="x"), ToolSuccess)
    lock = tmp_path / ".ayder" / "tasks" / ".lock"
    lock.unlink()
    lock.symlink_to(tmp_path / "elsewhere")

    result = create_default_registry(ctx).execute(
        "task", {"action": "update", "identifier": "1", "section": "Notes", "content": "y"}
    )

    assert isinstance(result, ToolError)
    assert result.category == "execution"
    assert result.startswith("Error: the task lock .ayder/tasks/.lock could not be opened")
    assert "remove it and retry" in result
    assert str(tmp_path) not in result

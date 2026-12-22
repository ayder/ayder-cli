---
name: agentic-usage
description: Agent discovery, dispatch, shared contexts and branch worktrees.
---

# Working with agents

`agent(action="list")` shows roles, their sources, models, tool limits and
kept conversations alongside the available provider profiles. A role added
with `create_agent` joins this catalog.

## From assignment to result

A call starts or queues one run. For example, if `reader` and `reviewer`
are available, a handoff can look like this (IDs are illustrative).

```text
agent(action="call", name="reader", task="Trace the failing import", context="preserved")
agent(action="read_result", run_id=1, wait=true)
agent(action="call", name="reviewer", context_id="a1b2-c3d4", task="Check that diagnosis")
agent(action="read_result", run_id=2, wait=true)
```

The first call returns run ID 1 and context ID `a1b2-c3d4` in this example.
Each follow-up has a new run ID. The same
agent or another agent can continue the conversation by its context ID.
Calls sharing it run in order. Separate contexts can run concurrently.
A temporary conversation expires at the end of its run.

`status` covers the current generation of runs. The result includes
`task_id` and `task_preview` when supplied. A wait can return
`queued` or `working` while execution continues. Results are collected by ID.

- `done` records completion, even if the answer misses the assignment.
- `refused` records a declined task. `permission_denied` identifies operations
  blocked by session grants.
- An error with `error_kind="provider"` blocks that name until new user input.
  A run error leaves the name available.

## Branches and release

`branch_name` selects an isolated Git worktree. For a new branch, `base_branch`
defaults to the repository's detected default branch. One context can hold
a branch at a time. A kept conversation stays in its original project or
worktree, including when another agent joins.

A branch result reports a commit count (`commits`), paths with outstanding
edits (`uncommitted`) and the checkout location (`worktree_path`).
`worktree_state` can be `pending` while tools finish, `unknown` if Git
measurement failed or `not_started` if the run never entered the checkout.
A temporary branch run without a commit can return an error with edits still
in the retained folder. A clean temporary checkout is removed.

`list` shows the size of each kept conversation in tokens: `~` marks an
estimate, and `—` stands until its server has counted one. `compact` replaces
the messages of one context, or without a context ID of every context the
agent has a share of, with a summary that the agent's own model writes. The
next run by any owner starts from that summary. The call returns when it is
done:

```text
agent(action="compact", name="reader", context_id="a1b2-c3d4")
{"contexts": {"a1b2-c3d4": "Context compacted: ~28,011 → ~5,282 tokens."}}
```

A context that a run, `destroy` or another `compact` holds is left as it is,
and so is one whose branch has no checkout since a resume: the next run on it
makes one. When a later piece of a long one fails, the earlier ones stay
compacted. The reason is in `failures`, by context ID, with how far it came, and
the other contexts are compacted all the same.

`stop` interrupts one run or all runs for a name without releasing a kept
conversation. `destroy` releases that name's share of one context or, without
a context ID, all its shares and its session definition. Other owners keep
their shared history. The last release removes the conversation, scratch
and checkout. Uncommitted edits in removed checkouts are lost, including at
session exit. Commits stay on the branch.

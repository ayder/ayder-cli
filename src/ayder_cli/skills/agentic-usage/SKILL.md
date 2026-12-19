---
name: agentic-usage
description: Agent discovery, dispatch, shared contexts and branch worktrees.
---

`agent(action="list")` shows available agents. `create_agent` defines a role for
the session or saves it to the project. `agent(action="call")` returns a run ID.
`status` lists runs. `read_result` collects a run's result by ID and `stop`
interrupts a run.

A temporary run has its own conversation. A kept context has a `context_id`
that another call can continue, including a call to a different agent.
A branch context keeps its worktree across calls. `destroy` with a name and
context ID releases that agent's share of the conversation.

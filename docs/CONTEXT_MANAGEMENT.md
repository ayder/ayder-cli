# Context Management

A conversation grows until the next request would not fit the model's context any
more. Then the model in use writes a summary, which takes the place of the older
messages in what the model is sent, and the task goes on. Nothing is trimmed or
rewritten before that, so every request repeats the previous one and adds to it,
and the provider's prompt cache stays useful. This works the same with every
provider.

**The figures.** The limit is the one the server reports, or names when it refuses
a request, and the size of the conversation is the one it counted. ayder leaves
room for the next reply: your `max_output_tokens`, or else as much as the longest
reply since the last summary. While the server has not counted a request or names
no limit, nothing is summarized automatically, and the server decides what it takes.

**Your own limits.** Two optional settings of an `[llm.<name>]` profile. An
[agent file](README_AGENTS.md#file-format) can override them.

| Setting | Meaning | Not set |
|---------|---------|---------|
| `max_context_tokens` | The longest context to use. Ollama loads the model with it (`num_ctx`). | The model's own context |
| `max_output_tokens` | The longest reply. `[app]` can hold a default for all profiles. | The provider's limit. Claude's API requires a figure and gets the model's maximum. |

A larger `max_context_tokens` than the server's own limit has no effect on the
line ayder keeps to.

**When a request is refused as too long**, ayder summarizes and sends it once more.
If there is nothing to summarize, or it is refused again, the turn ends with the
server's reason. That prompt is left out of later requests, so a shorter one can
follow. A new session on Ollama can meet this at its first prompt, see
[Ollama setup](PROVIDERS.md#ollama). oMLX also refuses or stops a prompt that its free
memory does not hold, which can happen below the model's limit. ayder treats that the
same way, and the limit it shows does not change.

**Tool results.** Once the limit and a count are known, a result that does not fit
in what is left is replaced by a notice for the model that says whether the tool
ran. Before that, results are cut at 65,535 characters, except those of tools that
page their own output. The chat shows the result either way.

**By hand.** `/compact` summarizes now, and waits its turn if something is running.
The model can hand in a summary of its own with
`context(action="clear", content="<summary>")`. Esc cancels a summary. `/context`
shows the tokens of the last reply, the limits and who named them, the room for a
reply, the number of summaries, and what the last one cost. In the status bar, `~`
marks an estimate and `—` a figure that nobody has reported yet.

The whole conversation stays in the session file, summaries included, and
`ayder --resume <id>` goes on from the same summary. Sessions saved by earlier
versions still open. The `[context_manager]` table, `num_ctx` and
`max_history_messages` of earlier versions are ignored.

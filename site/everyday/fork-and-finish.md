# Fork and finish

## Try a second approach

**Fork session** copies a conversation into a new worktree. The fork knows
everything the original did, and the two then go their own ways. Use it to try
another approach without losing the first.

```mermaid
flowchart LR
    A["Investigate<br>the bug"] --> B["First<br>approach"]
    B --> C["<b>Original session</b><br>keeps going"]
    B -->|"Fork session"| D["<b>Forked session 🍴</b><br>tries another way"]
```

Select a session and choose **Fork session**, or press `Ctrl-A` then `f` while
you're in it. You choose where the fork's code starts:

- **From the parent's branch** (the default): same conversation, same commits.
- **From the parent's base branch**: same conversation, clean code.

Forks are marked 🍴 in the list. Uncommitted changes aren't carried over, so
commit first if the fork needs them. Forking needs Claude Code 2.1.223 or
newer.

## Wrap up a worktree

When the work is done, select the session and choose **Finish**:

| Option | What happens |
|---|---|
| **Push & Create PR** | Pushes the branch and has a background Claude session create the PR |
| **Cherry-pick to base** | Applies your commits to the original branch, then cleans up |
| **Discard & Delete** | Throws the work away, asking first if commits are unpushed |

If the branch is already merged, you're offered **Delete** instead, with the
option to remove the remote branch too.

## Not finished, just finished for today

Choose **Park** if you mean to come back, or **Stop** if you may not. Both end
the Claude process and keep the conversation. **Terminate** does too, but
moves the session down to the previous sessions.

More detail: [Session actions](../reference/session-actions.md).

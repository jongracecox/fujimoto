# Choose a session type

There are three. If you're unsure, use a worktree session.

| You want to… | Choose on the home screen |
|---|---|
| Make a change that will become a PR | **+ New worktree session** |
| Work on the branch you have checked out | **+ New project-root session** |
| Ask something or think out loud | **+ New chat** |

<figure class="diagram">
--8<-- "session-types.svg"
<figcaption>The type decides where Claude runs, and so which files it shares with your other sessions.</figcaption>
</figure>

## Worktree

Each worktree session has its own directory and branch, which is what makes it
safe to run several at once. After the title, you choose where it starts: the
latest default branch, the branch you're on, or another one.

A worktree is a clean checkout, so files git doesn't track, such as `.env`,
aren't in it. [Set up each project](project-setup.md) once and fujimoto copies
them in for you.

## Project-root

Runs in your main clone, on whatever branch it has checked out. It's quick and
has no setup, but every session here shares the same files. fujimoto never
switches branches for you.

## Chat

For questions and conversation. After an optional title, you choose where it
runs:

- **project-root**, to ask about the code you have checked out
- **scratch**, a directory outside the repo, away from your code entirely
- **one of your worktrees**, to ask about the work in it


Claude is told it's a chat. If real work comes up, it asks you where that
should happen before changing anything.

## Give Claude extra options

Press `o` instead of Enter when launching to add `claude` arguments such as
`--model opus`. They're remembered for that session.

More detail: [Starting sessions](../reference/starting-sessions.md) and
[Launch options](../reference/session-actions.md#launch-options).

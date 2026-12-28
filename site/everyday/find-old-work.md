# Find old work

Every Claude Code conversation is saved on your disk, and fujimoto can search
them all. Open the home screen and pick the key that matches what you remember.

## You remember what was said: `s`

Press `s` and type a ticket number, an error or any phrase. fujimoto reads
every conversation in the project and shows results as it finds them, with the
matching passages highlighted.

Press Enter on a result to:

- **Resume** it, and carry on with its full history
- **View session log**, to read the conversation without starting Claude

`Escape` returns you to the same results, so you can check several.

!!! tip "Searching for a command or filename?"

    By default only what you and Claude *said* is searched. Press `Ctrl-T` to
    include commands, tool output and file contents too.

## You remember the name: `/`

Press `/` and type part of a session or branch name. The list narrows as you
type.

## You'd know it if you saw it: `p`

Press `p` to show the first prompt under each session. Press it again for the
full prompt.

## Search within a conversation

While reading a session log, press `/` to search it, then `n` and `N` to step
through the matches.

## You don't know which project it was in

The home screen searches one project at a time. To look across all of them, ask
an agent. In any Claude session that
[knows about fujimoto](../together/index.md#turn-it-on), or in
[Claude Desktop or ChatGPT](../outside/desktop-apps.md):

> Which session worked on ABC-123? Summarise what we decided.

This also finds conversations from worktrees you've since deleted. You can read
those, but not resume them.

More detail: [Home screen](../reference/home-screen.md#search-inside-conversations-s).

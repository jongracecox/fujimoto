# Session actions

Select a session on the home screen to see what you can do with it.

## Actions by state

Select any session to see contextual options:

| Session State | Options |
|--------------|---------|
| Active worktree | Connect, Fork session, Resume previous session, View session log, Park, Stop, Terminate, Finish |
| Stopped worktree | Resume previous session, Fork session, View session log, Launch, Terminate, Finish |
| Inactive worktree | Resume previous session, Fork session, View session log, Launch, Finish |
| Previous chat | Resume chat, New conversation, View session log, Remove from list |
| Active project-root | Connect, Fork session, Resume previous session, View session log, Park, Stop, Terminate |
| Active chat | Connect, View session log, Park, Stop, Terminate |
| Stopped chat | Resume chat, New conversation, View session log, Terminate |

**Stop** keeps the session in your list as 🟠 and **Park** keeps it as 🅿️;
**Terminate** marks it done and drops it to ⚫. All three close claude — the
difference is only whether fujimoto offers it back to you, and how eagerly.

All session types also offer **Open terminal**, **Open in VS Code** and
**Rename**, and **Launch options** — see [Launch options](#launch-options).

## Session types

**Worktree sessions** create an isolated git worktree with its own branch. Useful for standalone tasks that become PRs, or investigations where you want to fork off and explore.

**Project-root sessions** launch Claude in the project root (your main clone) on whatever branch it has checked out — the action shows that branch, e.g. `+ New project-root session (⎇ main)`. Quick and lightweight — no worktree overhead. Give it a title (optional, e.g. `fix-unit-tests`); left blank it is named `session-1`, `session-2`, …, and a title that is already in use gets `-2`. If you want a session on `main`, check out `main` in the clone first: fujimoto deliberately runs where your checkout is rather than switching branches for you. A row shows the directory it is actually running in, which is usually the project root but need not be — resuming an old conversation can leave one in a worktree. Sessions created by older versions as `direct-N` still appear and work as before.

**Chat sessions** (`+ New chat`, or `fujimoto chat`) are for questions and conversation rather than work. Give it a title (optional; `chat-1`, `chat-2`, … without one), then choose where it runs: **project-root** first, then **scratch** (the project's shared directory outside the repo, `~/.fujimoto/chats/<project>/`, where each chat gets its own sub-directory for files — the first one asks you to trust the folder), then your worktrees, most recently used first. On that list `/` filters the worktrees by name and `s` by what their sessions said, so "the worktree where we talked about the flaky test" is a few keystrokes away. A chat row shows `💬` and where it runs — `(💬 project-root)`, `(💬 scratch)` or `(💬 <worktree>)` — and belongs to the project you started it from, so it stays on the home screen and comes back after a restart like any other session. Its system prompt says it is a chat, and that if work comes up the user should decide where it happens (a new worktree, say) before anything changes. A chat in a worktree doesn't re-run the project's `.fujimoto.yaml` setup there, and keeps launch options of its own. Chats replace the old ad hoc sessions.

## Launch options

To start claude with extra CLI arguments (`--plugin-dir`, `--model`, …), press
**Shift+Enter** instead of Enter on whatever launches the session — a branch
in the create flow, *Launch* / *Resume* / *Fork session* in the session menu,
a location in the *New chat* flow. A dialog opens pre-filled with the options
the launch would otherwise use; edit them and press Enter to launch, or Escape
to cancel. Typing is shell-style, so quote arguments that contain spaces. The
dialog links to the [claude CLI flags reference](https://code.claude.com/docs/en/cli-reference#cli-flags);
click it to open it in your browser.

Whatever you launch with is **saved for that session**, so later launches —
relaunching a stopped, parked or recovered session, or launching a worktree
again after terminating it — reuse them with a plain Enter. Shift+Enter always
shows the dialog with the saved options, ready to change.

To change them without launching, use **Launch options** in the session menu.
The item shows the current options and where they come from; Enter in its
dialog saves them for the next launch. Editing a running session's options
does not touch the running claude; they apply the next time it starts. The
item is offered for worktrees and Claude conversations always, and for
project-root and chat sessions while they are running or stopped, since that is when they
have a record to save onto.

Options are looked up in this order: the session's saved options, a fork's
parent's options, then `claude_args` in `.fujimoto.yaml`. If none of them sets
`--model`, the [default model](configuration.md#global-config-and-default-model) is added at
launch. The dialog names it, but it isn't part of the saved options. Saving options that
match the project default clears the override, so the session goes back to
following `.fujimoto.yaml`. Saving an empty field is a deliberate "no options".

Where they are saved: a worktree keeps them in its `.fujimoto/meta.json`, so
they last as long as the worktree. A direct session keeps them on its session
record, and when it is terminated they move to its Claude conversation, so
resuming that transcript later brings them back.

Shift+Enter only reaches fujimoto as its own key in terminals that speak the
kitty keyboard protocol (kitty, Ghostty, WezTerm, recent iTerm2); elsewhere,
e.g. macOS Terminal.app, it arrives as a plain Enter. **`o`** does the same on
any list and works in every terminal. Options can't be changed on a running
session — stop it first.

## View session log

**View session log** reads a session's Claude transcript back without starting
Claude. It renders the conversation — your prompts, Claude's replies and its
thinking — in a scrollable read-only view. Tool calls and their results are
folded away so the conversation stays readable: a run of consecutive calls
collapses to a single `⚒ 10 tool calls  Bash, Read, Edit` row, which opens into
the individual calls, each still folded. Opening a call shows its arguments and
the output it produced — the result belongs to the call rather than being a row
of its own. Tab to a row and press Enter, or click it, to expand. Long tool inputs and results are clipped, and sub-agent
(sidechain) entries are omitted. The viewer carries no hint line of its own —
the footer already names the keys — so the transcript gets the full height.
Escape goes back — to the search results if
you got there from a transcript search,
otherwise to the home screen. When a session has more than one transcript, a
picker asks which to read.

If a transcript turns out to hold an entry shape fujimoto doesn't recognise, the
viewer says so and shows the raw log instead of refusing to open it. The raw
view searches exactly like the normal one.

### Search within the transcript

Press `/` inside the viewer to search the conversation you are reading. Every
match is highlighted in place, `n` steps to the next one and `N` to the
previous, wrapping at either end; the status line above the transcript tracks
where you are (`3 of 11 matching messages`). A match buried in a folded tool
call opens that fold, so nothing is highlighted where you can't reach it.

`Ctrl+R` and `Ctrl+I` toggle regex and case exactly as they do in the transcript
search, and the current settings are shown alongside the match count. (`Ctrl+T`
has no meaning here — the transcript has already been parsed into messages, so
there is no raw JSON left to scan.) `Enter` hands focus to the transcript, where
`n`/`N` and the arrow keys work; the first `Escape` clears the search, and the
next one leaves the viewer.

Searching runs in the background and only repaints the lines whose matches
changed, so the transcript never rebuilds under you and the query box keeps
focus while you type.

| Key | While reading a session log |
|-----|-----------------------------|
| `/` | Search this transcript |
| `n` / `N` | Next / previous match |
| `Ctrl+R` / `Ctrl+I` | Toggle regex / match-case |
| `Enter` (in the box) | Move focus to the transcript |
| `Escape` | Clear the search, then leave the viewer |

## Fork session

**Fork session** branches a conversation and the filesystem in one step: it
creates a new worktree and starts Claude there with the parent session's full
history (`claude --resume <id> --fork-session`). Use it to try a second
approach without losing the context you have built up, or without disturbing
the work already in the original worktree.

It asks for a name, then a base branch — defaulting to the **parent's branch**,
so the fork starts from the parent's commits. Choosing the parent's own base
branch instead gives you a sibling: same conversation, none of the parent's
code changes. If the directory has more than one previous Claude session, you
also pick which conversation to fork.

The fork appears in the session list as a normal worktree session marked with
🍴, and the forked Claude session is told it has moved: it knows the original
worktree's location, and that it was branched from the parent's **committed
tip** — so any uncommitted changes in the original worktree are not present.

Fork is offered for worktree and direct sessions that have at least one
previous Claude session. Requires **Claude Code 2.1.223 or newer**, which is
the first version that can resume a session id from a different directory.

## Finish flow

When you're done with a worktree, the **Finish** flow checks the branch state and offers:

- **Push & Create PR** — pushes the branch and spins up a background Claude session to create the PR
- **Cherry-pick to base** — applies your commits back to the original branch, then cleans up
- **Discard & Delete** — throws away the work (with confirmation if there are unpushed commits)

For already-merged branches: **Delete** or **Delete + remove remote branch**.

## Naming conventions

| Thing | Pattern | Example |
|-------|---------|---------|
| Worktree directory | `{YYYYMMDD}-{slug}` | `20260309-fix-unit-tests` |
| Git branch | `worktree/{dir-name}` | `worktree/20260309-fix-unit-tests` |
| tmux session (worktree) | `{project}/{dir-name}` | `my-app/20260309-fix-unit-tests` |
| tmux session (project-root) | `{project}/{slug}` (`session-{N}` untitled) | `my-app/fix-login` |
| tmux session (chat) | `{project}/{slug}` (`chat-{N}` untitled) | `my-app/auth-question` |

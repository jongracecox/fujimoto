# Home screen

The detail behind the list you see when you run `fujimoto`. New here? Start with the [home screen tour](../start/home-screen.md).

## Open another project

```sh
fujimoto --project website         # a project under $FUJIMOTO_GIT_ROOT
fujimoto --project ~/code/website  # or a path inside it
```

This works from any directory, inside a repo or not, and is the same as running
`fujimoto` there.

## Layout

```
+ New worktree session
+ New project-root session (⎇ main)
+ New chat
───── recovered ─────
🔄 20260306-flaky-test-hunt     (worktree)
───── sessions ─────
🟢 20260309-cleanup-ui          (worktree)
🟢 fix-login                    (project-root ⎇ main)
🟢 auth-question                (💬 project-root)
🅿️ 20260305-spike-caching       (worktree)
🅿️ chat-1                       (💬 scratch)
🟠 20260307-parser-rewrite      (worktree)
🟠 session-1                    (project-root ⎇ main)
───── previous sessions ─────
⚫ release-notes                (💬 project-root)
⚫ 20260308-old-experiment      (worktree)
  3f9a1c2e  ⎇ main  2d ago
⚫ 20260309-cleanup-ui-alt 🍴   (worktree)
─────
  Switch project
```

Worktrees created with **Fork session** are marked with 🍴.

## Session states

A force restart kills every tmux session, and without help every piece of work
in flight comes back looking like an abandoned worktree. Fujimoto remembers
what you had open instead:

| | Meaning |
|---|---|
| 🟢 | Running right now. |
| 🔄 | **Recovered** — it was running, and something outside fujimoto took it away. Resume it and carry on. |
| 🅿️ | **Parked** — set aside on purpose, and you mean to come back to it. |
| 🟠 | **Stopped** — you ended it deliberately; it may not be needed again. Still resumable. |
| ⚫ | A **previous session**: a worktree with no session running (terminated, or never launched from fujimoto), or a terminated chat. |

**Previous sessions** lists, most recently used first, inactive worktrees,
terminated chats, and up to five project-root conversations that no other row
claims (shown by id). Terminating a chat moves it here rather than forgetting
it — unless it never received a message, since there is nothing to resume —
and it stays until you choose **Remove from list** (its transcript is kept;
a scratch chat's sub-directory is deleted only if it is empty).

The rule is simply that fujimoto is the only thing that changes a session's
status, and it only changes it when *you* do. Terminating a session through
fujimoto marks it done; stopping or parking one records which of those you
chose. Anything else — a host restart, `tmux kill-session` from another
terminal, closing the window, `exit` in the pane — leaves the record wearing no
decision at all, which is exactly what makes it recoverable. There is no
guessing, and nothing to detect at boot.

**Recovered sessions get their own section at the top of the home screen**,
above the running ones, because they are the only rows on the screen you did
not put there. Select one to resume it. Once you do — or once you stop, park or
terminate it — it leaves the section and takes its place among the rest.

Everything else is listed running first, then parked, then stopped, so the work
still in flight stays at the top.

**Stop** ends the claude process but keeps the session history: the transcript
is untouched and the conversation resumes where it left off. Any task claude
was part-way through is interrupted, so stop at a natural break.

**Park** does exactly what Stop does. The two differ only in what you are
saying: park for work you mean to pick up again, stop for work you are done
with for now. The icon is the whole difference, and it is there so a glance at
the list tells you which is which.

Within every group — recovered, running, parked, stopped, and inactive
worktrees — the
most recently created session is listed first. Ordering uses the time a session
was first launched, so two sessions started on the same day still appear in the
order you made them. Sessions that predate this (fujimoto never recorded their
start time) fall back to when their worktree directory was created, or to when
they were last seen — and pick up a real one the next time you launch them.

## Filter by name: /

Press `/` on the home screen to open a filter box, then type. Matching is live
and case-insensitive, against session names and branch names, and covers the
**recovered**, **sessions** (running, parked and stopped) and **previous
sessions** lists at once — chats included. While a filter is
active the action rows (`+ New …`, settings, switch project) are hidden so only
matches remain.

| Key | While filtering |
|-----|-----------------|
| `Enter` | Apply the filter and move to the filtered list |
| `↑` / `↓` | Move the highlight without leaving the filter box |
| `Escape` | Clear the filter and return to the full list |

## Refresh: r

The home screen polls Claude state every few seconds, but only for sessions it
already knows about. Press `r` to re-read everything: running tmux sessions,
worktrees on disk, the open-session store and every transcript. Use it after
creating a worktree or starting a session from another window. The current
filter and the highlighted row are kept.

## Show first prompts: p

A worktree name — or an untitled `chat-N` — doesn't always say what the session
was for. Press `p` to add a line under each session row with the first prompt
of that session's Claude conversation. Each press moves to the next mode:

1. **First line** — the prompt's first line, clipped to one row with `…`.
2. **Full** — the whole prompt, wrapped.
3. **Off** — back to one row per session.

Rows with no conversation (or none with a typed prompt) get no extra line. The
mode starts at off each time the home screen reappears, e.g. after you detach.

## Search inside conversations: s

`/` matches session *names*. Press `s` to search what was actually *said and
done* — the full transcript of every Claude session for the project, including
its worktrees. Useful for "which session was I fixing the auth timeout in?"
when you no longer remember what you called it.

Because that means reading every conversation log on disk, the scan runs in the
background in batches of ten and results appear as they are found, most recently
used session first. Typing never waits for it: the query is debounced, and
changing it cancels the scan in flight rather than queueing another.

Each result shows the session's directory, branch, age, how many times the query
appears, and up to three snippets of context with **every match highlighted** —
including matches that differ in case from what you typed. Snippets are picked
from different parts of the conversation rather than three views of the same
paragraph, and on a narrow terminal the snippet scrolls to keep the match on
screen instead of truncating it away. Select a result to get the usual actions —
Resume, Open terminal, Open in VS Code — and `Escape` or Cancel comes back to
the same results rather than throwing the scan away.

Three independent modes, all toggled live (the current settings are shown above
the results, and flipping one rescans):

| Key | Toggles | Options |
|-----|---------|---------|
| `Ctrl+R` | how the query is read | **literal** (default) — punctuation and brackets are taken at face value · **regex** — a Python regular expression |
| `Ctrl+T` | what is searched | **message text** (default) — only what you and Claude typed at each other · **raw** — the whole transcript, so tool commands, tool output, file contents and paths all match |
| `Ctrl+I` | letter case | **ignore case** (default) · **match case** — applies to literal and regex queries alike |

> `Ctrl+I` needs a terminal that supports the kitty keyboard protocol (kitty,
> WezTerm, Ghostty, foot, Alacritty, recent iTerm2). Older terminals such as
> macOS Terminal.app send Ctrl+I as a plain Tab, so the toggle won't fire there.

Message text is the default because it
is the quieter of the two — a common word won't match JSON keys, session uuids
or tool noise — and in practice the faster, since the only files it parses are
the ones that survive a single whole-file scan. Reach for raw (`Ctrl+T`) when you
want a command you ran, a filename you touched, or anything a tool printed;
the mode then sticks until you change it or restart.

| Key | While searching transcripts |
|-----|-----------------------------|
| `Enter` (in the box) | Move to the results; the scan keeps running |
| `Enter` (on a result) | Open that session's actions |
| `Ctrl+R` / `Ctrl+T` / `Ctrl+I` | Toggle regex / message-text-vs-raw / match-case |
| `Escape` | Back to the home screen (the query is kept for next time) |

Backing out of a result's actions puts the highlight back on the result you
opened, so working down a list of results doesn't drop you at the top of it
every time.

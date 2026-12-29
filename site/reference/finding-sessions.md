# Finding and reading sessions

## From the home screen

| Key | Finds |
|---|---|
| `s` | [Anything said in a conversation](home-screen.md#search-inside-conversations-s), across the project's sessions |
| `/` | [A session or branch by name](home-screen.md#filter-by-name) |
| `p` | [What each session was for](home-screen.md#show-first-prompts-p), from its first prompt |

Press Enter on a session and choose
[**View session log**](session-actions.md#view-session-log) to read it without
starting Claude. Inside the log, `/` searches and `n` / `N` step through the
matches.

The commands below are how agents and scripts do the same, and they can cover
every project at once. All three are read-only, and none needs tmux.

## fujimoto list

`fujimoto list` shows sessions newest first: where each one ran, when it was
last used, its id (the first 8 characters, which `log` and `resume` accept),
whether it is running (with the peer name to message it at), and its title.
Like `search`, it needs no tmux and changes nothing on disk.

```sh
fujimoto list                       # current project + its worktrees
fujimoto list --all-projects        # every session on the machine
fujimoto list --project myproject   # a project under $FUJIMOTO_GIT_ROOT (or a path)
fujimoto list --running             # only sessions running now
fujimoto list --waiting             # running sessions waiting on you (approval, question, idle prompt)
fujimoto list --state waiting_for_user  # by the transcript's last entry
fujimoto list 8f0e2c1a my-peer      # just these sessions: id, id prefix or peer name
fujimoto list -n 0 --json           # all of them, as JSON
fujimoto list --running --json --fields active.peer_name,active.waiting
fujimoto list --running --json --fields active.listening   # which ones a signed message can reach
```

`--fields` (with `--json`) keeps only the named keys of each session, plus
`session_id`, which is always included, so an agent polling for status
doesn't pay for the whole record. `active.<key>`
selects inside the `active` object. A running session's `active.waiting`
says why it is blocked on you (`permission`, `question`, `dialog`, `other`),
taken from Claude Code's own session registry, and `active.waiting_for` gives
Claude's own wording. `active.listening` says whether a signed message
(`fujimoto send`) can reach it now, i.e. it has a live broadcast waiter; text
rows end in `listening` when it does. A stopped session's `active` is still
just `{"running": false}`.

```
● 8f0e2c1a  myproject/20261013-fix-flaky-test         2h ago  busy · peer 20261013-fix-flaky-test · listening
    Fix the flaky test in test_api.py
○ 1c9d77b0  other-project/20261001-old-work (deleted)  3w ago
    Investigate CI timeouts

2 sessions · all projects · 1 running
Next: fujimoto list <id> --json --fields … · fujimoto log <id> --summary · fujimoto resume <id> (a peer name works too)
```

Run outside any git repo, `list` and `search` cover every project, since
there is no current one. A worktree that has been deleted is still named from
its path (`$FUJIMOTO_WORKTREE_ROOT/<project>/<worktree>`, or
`<project>/.fujimoto/worktrees/<worktree>`), and marked `(deleted)`.

## fujimoto search and log

`fujimoto search` is the home screen's transcript search (`s`) without the
TUI, for scripts, agents and people at a prompt. It needs neither tmux nor a
running fujimoto, and changes nothing on disk.

```sh
fujimoto search "flaky test"                     # current project + its worktrees
fujimoto search "flaky test" --project myproject # a project under $FUJIMOTO_GIT_ROOT (or a path)
fujimoto search "flaky test" --all-projects      # every transcript on the machine (the default outside a repo)
fujimoto search 'retry(ing)? \d+' --regex        # regex; -s for case-sensitive
fujimoto search "pytest -x" --raw                # also match tool calls and output
fujimoto search "flaky test" --limit 5 --json    # JSON, at most 5 sessions
fujimoto search ABC-123 --sort relevance -n 5     # the 5 sessions that discuss it most
```

A project search includes sessions from worktrees that have since been
deleted (their transcripts outlive them); those show `(deleted)` next to the
directory, and `"cwd_exists": false` in JSON. The TUI's `s` search does not
list them, since a deleted worktree can't be resumed in place.

By default only what the user and Claude *said* is matched. Text the harness
adds to a message (system reminders, which carry `CLAUDE.md`, and task
notifications) doesn't count, since every session has it. `--raw` also
matches tool calls, tool output and file contents. Results are newest first,
and the scan stops once `--limit` sessions (default 20, `0` for no limit) have
matched, so a search over a large history stays fast:

```
● myproject/20261013-fix-flaky-test  (3 matches; 2h ago)
  session:  8f0e2c1a-…
  cwd:      /Users/me/git/worktrees/myproject/20261013-fix-flaky-test
  branch:   worktree/20261013-fix-flaky-test
  title:    Fix the flaky test in test_api.py
  active:   busy · peer 20261013-fix-flaky-test · tmux myproject/20261013-fix-flaky-test · pid 4242
    …the flaky test fails about one run in five because…

○ myproject  (1 match; 3d ago)
  session:  1c9d77b0-…
  cwd:      /Users/me/git/myproject
  branch:   main
  title:    Investigate CI timeouts
  active:   no
    …could be the same flaky test, it only fails on…

2 matching sessions · scanned 41/41 transcripts · project myproject · message text
Next: fujimoto log <session> --summary, or --grep PATTERN to find the passage
```

`●` marks a session that is running right now. That comes from Claude Code's
own registry of running processes (`~/.claude/sessions/`), which names the
exact conversation each process is writing, its peer name (the address
`SendMessage` takes) and whether it is busy. For a Claude Code too old to keep
that registry, fujimoto falls back to its own tmux sessions. `--json` carries
the same fields, plus the transcript path and match offsets inside each
snippet.

With `--raw`, each hit says where its matches were. `74 matches: 9 message,
46 tool, 19 other` means the session *talked about* the query nine times, and
the rest were in tool calls, tool output and JSON metadata. `0 message` usually
means the session only saw the query in a listing (a Jira search, a log) and
never worked on it. Snippets come from the readable text, message text first,
not from the escaped JSON the transcript stores.

**Which mode for a ticket key?** The default (message text) is usually the
right one. A key such as `ABC-123` turns up in tool output for every session
that ran a Jira search, while a session that actually *worked* on the ticket
names it again and again in what was said. The default never sees tool
output, so listing-only sessions don't match at all. Use `--raw` when you also
want those; the breakdown then shows which hits are which.

`--sort relevance` puts the sessions with the most message-text matches first
(then tool matches, then the most recent), so the top result is the likeliest
candidate. It never ranks on the raw count, which one long listing can
inflate. It has to scan every transcript before choosing the top `--limit`,
so it is slower than the default newest-first order, which stops as soon as
`--limit` sessions have matched.

When run from inside a Claude session, `search` leaves that session's own
transcript out (it reads `$CLAUDE_CODE_SESSION_ID`). Otherwise an agent
searching for what it was just asked about always finds itself first. Pass
`--include-self` to keep it.

`fujimoto log` prints one session's transcript. It accepts a session id, any
unique prefix of one, or a `.jsonl` path:

```sh
fujimoto log 8f0e2c1a --summary               # how it started, how it ended, its links
fujimoto log 8f0e2c1a --grep ABC-123 -C 1      # messages mentioning ABC-123, ±1 message
fujimoto log 8f0e2c1a --head 10               # first 10 messages (or --tail 10)
fujimoto log 8f0e2c1a --roles user,assistant  # just the conversation, no tool calls
fujimoto log 8f0e2c1a --index 148             # message #148, in full
fujimoto log 8f0e2c1a                         # whole transcript
fujimoto log 8f0e2c1a --json
fujimoto log 8f0e2c1a --summary --json --fields summary.last_assistant.text,summary.links
```

`--summary` prints a session's first prompt and its final exchange: the
reply you last answered, your answer, and Claude's last message. It also lists
the GitHub PRs, Jira issues and Slack messages the session mentioned, with the
ids another tool needs (repo and number, issue key, Slack channel and message
timestamp). Links count when they appear in a message or a tool call. Links in
tool *output* count only for PRs, where a session's own `gh pr create` reports
its PR. Any other link in tool output is usually a listing.

`--grep` takes `-e` (regex), `-s` (case-sensitive) and `-C N` (context
messages either side). `⋯` marks where messages were skipped. Every message
heading carries its index in the transcript (`### assistant · #148 · …`), so a
passage found with `--grep` can be found again in another view.

Roles are `user`, `assistant`, `thinking`, `tool_use`, `tool_result` and
`injected`. Injected messages are what the harness records as a "user"
message but nobody typed: background-task notifications, system reminders,
slash-command output. They are hidden unless asked for with `--roles`.

Long tool inputs and outputs are clipped to 20 lines or 2,000 characters, in
text and JSON. A clipped one ends with how much you are seeing, such as
`… (20 of 150 lines shown)`. To read the rest:

- `--index N` prints message `#N` alone and in full, whatever its role. It
  can't be combined with the options that select messages.
- `--full` turns clipping off for every message shown. On a whole transcript
  that can be megabytes, so combine it with `--grep`, `--tail` or `--after`.

`--grep` always searches the whole text, so a match can be in a part that
isn't shown.

If fujimoto
can't parse a transcript (Claude Code's log format changes over time), it
prints the raw JSONL lines with a warning instead of failing. Both commands
exit 0 when nothing matches and 1 on an error.

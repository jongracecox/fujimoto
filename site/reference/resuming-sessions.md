# Resuming, stopping and linking

## From the home screen

Select a session to connect to it, resume it, park it or stop it: see
[Session actions](session-actions.md). The commands below are for agents and
scripts, and for opening a session from a link.

## fujimoto resume and stop

`fujimoto resume` picks a session up by id (any unique prefix, as for `log`),
in the directory it ran in. It is how another agent can ask a finished session
about its own work, in a real back-and-forth rather than a single question:

```sh
fujimoto resume 8f0e2c1a                      # resume and attach, like the TUI, from any directory
fujimoto resume 8f0e2c1a --detach \
  --parent 20261020-my-session-b5 \
  --prompt "Was this merged? Reply with SendMessage."
fujimoto resume 8f0e2c1a --fork --detach      # ask in a copy, leave the original as it was
fujimoto stop myproject/20261013-fix-flaky-test
```

Attached `resume` needs no `cd`, and the session always resumes in the
directory it ran in. Run outside a git repo, fujimoto itself (not the session)
starts from the session's checkout, or its project's for a scratch chat, so the
home screen you land on after detaching is that project's. A session outside any
project can only be resumed with `--detach`.

`--detach` starts it in the background, waits up to `--wait` seconds (default
15) for Claude Code to register the process, and prints JSON:

```json
{
  "tmux_session": "myproject/20261013-fix-flaky-test",
  "working_dir": "/Users/me/git/worktrees/myproject/20261013-fix-flaky-test",
  "branch": "worktree/20261013-fix-flaky-test",
  "resumed_session_id": "8f0e2c1a-…",
  "claude_session_id": "8f0e2c1a-…",
  "forked": false,
  "peer_name": "20261013-fix-flaky-test-8f0e2c1a",
  "parent_session": "20261020-my-session-b5",
  "pid": 4242,
  "status": "busy",
  "registered": true,
  "session_started": true,
  "attach_command": "tmux attach-session -t myproject/20261013-fix-flaky-test",
  "stop_command": "fujimoto stop myproject/20261013-fix-flaky-test"
}
```

- **Peer name.** fujimoto names the process `<worktree>-<id prefix>` (a fork:
    `<worktree>-fork-<random>`) so the caller knows where to `SendMessage`
    before it has even registered. A `--name` in the session's launch options,
    or after `--`, wins. The automatic name is not saved as a launch option.
- **`--parent`** tells the resumed session which session to reply to, as with
    `fujimoto new`.
- **Resume or fork.** By default the questions and answers join the session's
    own history. `--fork` continues in a new conversation (`--fork-session`) in
    the same directory, so the original transcript is untouched, and
    `claude_session_id` is the fork's new id.
- **Never twice.** A session that is already running is connected to (or,
    with `--detach`, just reported with its peer name). `--prompt` is an error
    then: message it instead. `--fork` still starts a separate fork.
- **Deleted directory.** A session whose worktree is gone is refused, with
    the branch it ran on.
- **Stopped sessions come back as themselves.** If a stopped (or parked)
    session's record still names the conversation — a chat, typically — it
    resumes under its own name and type rather than as a new `session-N`.
- **`fujimoto stop`** takes a tmux session name or a Claude session id. It
    stops the process the way `Ctrl-A s` does: the session stays on the home
    screen as stopped, ready to resume. Add `--park` to mark it parked 🅿️
    instead, for work you mean to come back to
    ([what the difference means](home-screen.md#session-states)).
    `--json` reports which as `stop_kind` (`stopped` or `parked`).

A resumed session runs with its usual launch options and nobody watching. If
it stops for a permission prompt, it waits until someone attaches.

## fujimoto link

A session link opens one session on your Mac from a doc, a tracker or a chat
message. If the session is running you get a terminal window attached to it;
if it has stopped, that exact session resumes.

```sh
fujimoto link install                 # once per Mac: registers the fujimoto:// handler
fujimoto link url 8f0e2c1a            # https://jongracecox.github.io/fujimoto/open/#<full id>
fujimoto link url 8f0e2c1a --markdown # [session title](https://…)
```

Many tools, Notion among them, only keep `http`/`https` links, so a session
link is an https link to a small redirect page. The page checks the id and
hands the browser `fujimoto://session/<id>`, which the handler from `link
install` passes to `fujimoto open`. The id sits after the `#`, so it never
reaches the web server. The first click asks whether the browser may open
the app; most browsers can remember the answer. Once the browser no longer asks, the page closes
itself right away and the session opens a second later; while it still asks,
the page closes when you come back to the browser. In Chrome,
tick "Always allow" in the prompt once and later links open without asking.

Where the handler isn't installed (another computer, a phone), the page shows
a copyable `fujimoto resume <id>` instead. The handler opens and resumes
sessions only: it accepts one full session id, nothing else, and a link can't
carry a prompt, a fork or claude arguments. Failures (an unknown session, a
deleted directory) appear as a notification.

The window opens in Terminal.app unless `terminal` is set to `iterm2` (see
[Global config](configuration.md#global-config-and-default-model)). `fujimoto link uninstall`
removes the handler from `~/Applications`.

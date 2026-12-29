# Starting sessions

## From the home screen

Run `fujimoto` in a repository and choose what to start:

| Choose | You're asked for |
|---|---|
| **+ New worktree session** | A title, then the branch to start from: the default branch (fetched first), the current branch, or another |
| **+ New project-root session** | An optional title |
| **+ New chat** | An optional title, then where it runs: project-root, scratch or a worktree |

Press `o` or `Shift+Enter` instead of Enter on the last step to set
[launch options](session-actions.md#launch-options). The three types are
described in [Session types](session-actions.md#session-types).

If a worktree with the same title already exists today, you can connect to it
or create a new one with a numbered name.

The commands below do the same for agents and scripts. You can type them
yourself, but they do nothing the home screen doesn't, apart from starting
sessions in the background.

## fujimoto new

`fujimoto new` skips the home screen for the first launch: it creates the
worktree and starts Claude in it straight away. Detaching returns to the home
screen as usual.

```sh
fujimoto new fix-unit-tests                    # from origin/<default branch> (fetched first)
fujimoto new fix-unit-tests --base develop     # from another branch
fujimoto new fix-unit-tests --current          # from the current branch
fujimoto new fix-unit-tests --project website  # in another repo, from any directory
fujimoto new fix-unit-tests -- --model opus    # with claude launch options
fujimoto new fix-unit-tests --prompt "Fix the failing tests"   # first message
fujimoto new fix-unit-tests --detach --prompt "…"             # start it in the background
```

Arguments after `--` are passed to `claude` and saved as the session's
[launch options](session-actions.md#launch-options), exactly as if they had been entered in the
launch options dialog. If a worktree for the title already exists (same day,
same name), `fujimoto new` connects to it instead of creating another.

`--project NAME|PATH` creates the worktree in another repo: a path inside it,
or a name under `$FUJIMOTO_GIT_ROOT`. It works from any directory, inside a
repo or not. With `--current`, the starting branch is the one checked out at
that path. If you run it outside a repo without `--detach`, detaching lands on
that project's home screen.

`--prompt` is sent as the first message of the new Claude session. It is not
saved, so relaunching the session later doesn't send it again. A `--prompt`
for a session that is already running is an error, since it could only reach
a new Claude process.

`--detach` starts the session without attaching and prints its details as
JSON, for scripts and other agents:

```json
{
  "tmux_session": "myproject/20261013-fix-unit-tests",
  "working_dir": "/Users/me/git/worktrees/myproject/20261013-fix-unit-tests",
  "branch": "worktree/20261013-fix-unit-tests",
  "claude_session_id": "8f0e…",
  "parent_session": null,
  "worktree_created": true,
  "session_started": true,
  "attach_command": "tmux attach-session -t myproject/20261013-fix-unit-tests"
}
```

Each new Claude process started by `fujimoto new` gets its id from fujimoto
(`claude --session-id`), so `claude_session_id` is known immediately, before
any transcript exists. Output from `.fujimoto.yaml` init commands goes to
stderr in this mode, so stdout is only the JSON.

### Sessions that start sessions

A Claude session can use `fujimoto new` to hand work to another session, and
the two can then talk using Claude Code's own cross-session messaging
(`ListAgents` / `SendMessage`). Messages are addressed by a session's *peer
name*, not its Claude session id, so two options set that up:

```sh
fujimoto new fix-flaky-test --prompt "…" \
  --parent 20261013-my-session-9f \
  -- --name 20261013-fix-flaky-test
```

- `--parent NAME` is the starting session's peer name (`ListAgents` reports
    it as "This session is …"). It is saved in the worktree's metadata, and the
    new session's system prompt tells it that address and to use `SendMessage`
    to reach it. The parent is named again when the session is resumed, so the
    link survives a relaunch.
- `-- --name NAME` is Claude's own option for setting a session's peer name.
    Choosing it up front gives the parent an address for the child before the
    child is running. Since arguments after `--` are saved as launch options,
    the name stays the same across relaunches.

## fujimoto chat

```sh
fujimoto chat [TITLE] [--in WORKTREE | --in-scratch] [--project NAME|PATH] \
  [--prompt TEXT] [--parent NAME] [--detach] [-- claude args…]
```

`fujimoto chat` starts a chat session — for questions and conversation rather
than work — without creating a worktree. It runs in the project root unless
`--in` names a worktree (any unique part of its name) or `--in-scratch` asks for
a scratch directory outside the repo. Without a title it is named `chat-1`,
`chat-2`, …. `--project` picks another repo (a path, or a name under
`$FUJIMOTO_GIT_ROOT`) and works from any directory, inside a repo or not.

`--prompt`, `--parent` and `--detach` work as they do for `fujimoto new`. With
`--detach` the JSON names the session's `peer_name` — `<project>-<chat name>`
unless `-- --name` sets one — so the session that started it can
`SendMessage` it straight away. Stop it with `fujimoto stop <tmux session>`.

**Scratch chats and folder trust.** Scratch chats run in one directory per
project, `~/.fujimoto/chats/<project>/`, and each keeps any files it writes in
its own sub-directory (`…/<project>/<chat name>/`) — its system prompt says
so. Claude Code asks you to trust a folder the first time it starts outside a
trusted repository, and there is no command to pre-trust one, so the *first*
scratch chat for a project stops at that prompt. Accept it once and later
scratch chats start straight away. (`--in-scratch` was called `--in-temp`
while this was a fresh temporary directory each time; the old name still
works.) With `--detach` nobody is there to answer, so the
JSON reports `"needs_trust": true` (read from Claude Code's `~/.claude.json`;
fujimoto never writes it) and stderr says which session to attach to.

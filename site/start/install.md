# Install

You need:

- Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/)
- git
- [Claude Code](https://code.claude.com/docs)
- tmux. If it's missing, fujimoto offers to install it with Homebrew on macOS,
  or prints the command for your Linux distribution. On Windows you
  [don't need it](../reference/platforms.md#windows-without-tmux).

```sh
uv tool install fujimoto
```

Then run `fujimoto` inside any git repository. No configuration is required.

[Start your first session](first-session.md){ .md-button .md-button--primary }

## Two settings worth making early

```sh
export FUJIMOTO_WORKTREE_ROOT=~/git/worktrees/   # keep worktrees outside your repos
export FUJIMOTO_GIT_ROOT=~/git/                  # switch between projects from the home screen
```

Put them in your shell profile (`~/.zshrc`, `~/.bashrc`). Without the first,
worktrees go in `.fujimoto/worktrees/` inside each repo, which git ignores.
Everything else is in [Configuration](../reference/configuration.md).

## Upgrade

```sh
uv tool upgrade fujimoto
```

The home screen shows a banner when a new release is out (`d` dismisses it),
and each new Claude session offers you the upgrade once. You can say yes, not
now, or don't ask again for that version. `fujimoto update` shows your version,
the latest one and the upgrade command.

A running fujimoto keeps its old code until it restarts. Press `Ctrl-A` then
`r` inside a session to reload fujimoto and land back in the same session.
Claude keeps running throughout.

??? info "Restart every fujimoto at once"

    `fujimoto restart --all`, run anywhere, restarts every fujimoto that is
    attached to a session. It lists the ones it skipped: sessions started with
    `--detach` or attached with plain `tmux attach`, where detaching would
    leave you at a shell. A fujimoto sitting on its home screen loads the new
    version the next time you start it.

## Install from source

For unreleased changes, install from GitHub or a local clone:

```sh
uv tool install git+https://github.com/jongracecox/fujimoto.git
uv tool install --force --reinstall --no-cache /path/to/fujimoto
```

Keep `--no-cache` when reinstalling a clone. Without it, uv can reuse the
previous build and report success while installing nothing new.

# Configuration

Settings come from three places: environment variables, a global config file, and an optional [`.fujimoto.yaml`](project-setup.md) per project. Everything has a working default.

## Environment variables

All environment variables are optional:

```sh
export FUJIMOTO_WORKTREE_ROOT=~/git/worktrees/   # Where worktrees are created
export FUJIMOTO_GIT_ROOT=~/git/                  # Enables project switching
export FUJIMOTO_TERMINAL="alacritty --working-directory {dir}"  # Linux-only: terminal command
export FUJIMOTO_WINDOW_TITLE="{git_project} - {worktree_name}"   # Terminal window title template
export FUJIMOTO_META_KEY="C-a"                                   # In-session fujimoto chord (blank to disable)
export FUJIMOTO_TMUX_PREFIX="C-b"                                # tmux prefix key (default: C-b)
export FUJIMOTO_QUICK_TERMINAL_KEY="C-\`"                        # Global quick-terminal toggle key (blank to disable)
export FUJIMOTO_LOG_DIR=~/.fujimoto/logs                         # Where --debug logs are written
```

!!! note "Upgrading from an early version?"

    The fujimoto chord is now `Ctrl-A` (it was `Ctrl-F`) and the tmux prefix is
    `Ctrl-B` (it was `Ctrl-A`). To restore the old layout:

    ```sh
    export FUJIMOTO_META_KEY="C-f"
    export FUJIMOTO_TMUX_PREFIX="C-a"
    ```

If `FUJIMOTO_WORKTREE_ROOT` is unset, worktrees are created inside the current
project at `<repo>/.fujimoto/worktrees/` (the `.fujimoto/` directory is
auto-gitignored). If `FUJIMOTO_GIT_ROOT` is unset, the project switcher is
hidden. Add these to your shell profile (`~/.zshrc`, `~/.bashrc`, etc.) to
persist them.

## Global config and default model

Preferences that apply to every project live in
`~/.config/fujimoto/config.yaml` (`$XDG_CONFIG_HOME` moves it):

```yaml
model: opus            # default Claude model for every session
quick_terminal: true   # the global quick-terminal binding
page_step: 50%         # PageUp/PageDown step: share of the visible rows, or a row count
terminal: terminal     # macOS app for new terminal windows: terminal (default) or iterm2
ollama_enabled: false  # run sessions through `ollama launch claude`
broadcast:             # `fujimoto broadcast` (managed by its own commands)
  enabled: true
  signers:
    - name: laptop
      public_key: ssh-ed25519 AAAA…
  signing_key: null
```

**Default model.** Claude Code remembers the last model chosen with `/model`
for *all* future sessions, so switching one session to a different model
switches every new session too. Set `model` and fujimoto passes `--model` to
every claude it launches, unless the session's own launch options already set
one. `.fujimoto.yaml` can set `model` too, and the project value beats the
global one. The default is added at launch and never saved into a session's
options, so changing it reaches every session that hasn't chosen its own
model.

## The config command

```sh
fujimoto config                              # list every key (set or not), both files, env vars
fujimoto config list --json
fujimoto config get model                    # effective value; exit 1 when unset
fujimoto config get model --global
fujimoto config set model opus --global
fujimoto config set model sonnet --local
fujimoto config unset model --local
fujimoto config set claude_args --local -- --plugin-dir ./plugins
fujimoto config list --project website       # another repo, from any directory
fujimoto config set model sonnet --local --project website
```

| key | scopes | value |
|---|---|---|
| `model` | global, project | model alias or id, passed as `--model` |
| `quick_terminal` | global | `true` / `false` |
| `page_step` | global | how far PageUp/PageDown move in lists: `50%` of the visible rows (default) or a row count such as `8` |
| `ollama_enabled` | global | `true` / `false` — run sessions through `ollama launch claude` |
| `ollama_model` | global | Ollama model for ollama-backed sessions; unset takes the first model `ollama ls` lists |
| `headless_permission_mode` | global | how background sessions get permissions: `acceptEdits` (default), `auto`, `bypassPermissions`, `manual`, `dontAsk`, `plan` |
| `claude_args` | project | extra claude arguments (shell-style) |
| `on_error` | project | `abort` / `continue` |
| `copy`, `link`, `init` | project | shown, but edited in `.fujimoto.yaml` itself |

`--local` and `--global` say which file, and `--project` says which repo:

- `set` and `unset` need `--local` (the project's `.fujimoto.yaml`) or
    `--global`. `get` with neither prints the effective value.
- `--project NAME|PATH` picks another repo: a path inside it, or a name under
    `$FUJIMOTO_GIT_ROOT`. Without it, the current repo is used. It can't be
    combined with `--global`.

Project config is the main
clone's `.fujimoto.yaml`, even when you run the command from a worktree. Only
the changed key's lines are rewritten, so comments and the rest of the file
stay as they were, and a value that would make the file invalid is refused
without touching it. Put a value that starts with `-` after `--`. An invalid
global config is reported when the TUI opens, the same way an invalid
`.fujimoto.yaml` is.

## Window title template

When a Claude session is attached, fujimoto sets the terminal window title to
`🧙🏽‍♂️ fujimoto - <rendered template>`. The `🧙🏽‍♂️ fujimoto` prefix is always
present; `FUJIMOTO_WINDOW_TITLE` controls the suffix. Default:
`{git_project} - {worktree_name}`. Set it to an empty string to suppress the
suffix entirely.

Supported placeholders:

| Placeholder | Value |
|---|---|
| `{git_project}` | Project (repo) name |
| `{worktree_name}` | Worktree directory basename |
| `{worktree_path}` | Absolute path to the working directory |
| `{git_project_dir}` | Absolute path to the main project directory |
| `{branch}` | Current git branch (empty outside a repo) |
| `{session_type}` | `worktree`, `direct` (project-root), `chat`, or `adhoc` (older versions) |
| `{tmux_name}` | tmux session name |

Unknown placeholders render as empty strings.

While the session-manager screen itself is open (before you attach a session),
the title uses the same format without the worktree portion:
`🧙🏽‍♂️ fujimoto - <project>`. It follows the current project as you switch
projects. `FUJIMOTO_WINDOW_TITLE` does not affect this screen.

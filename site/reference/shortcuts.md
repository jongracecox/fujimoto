# Keyboard shortcuts

The footer always lists the keys that work in the view you are in, so you don't need to memorise these.

## On the home screen and in lists

| Key | Action |
|-----|--------|
| `Enter` | Select |
| `Shift+Enter` / `o` | Launch with options (see [Launch options](session-actions.md#launch-options)) |
| `/` | Filter sessions by name (home screen) |
| `s` | Search inside session transcripts (home screen) |
| `r` | Refresh the session list (home screen) |
| `p` | Cycle the first-prompt line: first line → full → off (home screen) |
| `b` | Broadcasts and messages of the last week (home screen) |
| `n` / `N` | Next / previous match (session log viewer) |
| `Escape` | Back (or quit from home; clears an active filter first) |
| `q` | Quit |
| Arrow keys | Navigate |
| `PgUp` / `PgDn` | Move the highlight a page at a time |
| `Home` / `End` | Jump to the first / last row |

The footer only lists the keys that do something in the view you are in — `s`,
`r`, `p` and `b` disappear once you leave the home screen, the `Ctrl+R`/`Ctrl+T`/`Ctrl+I` mode
toggles appear only while you are searching, `n`/`N` only when a log search has
matches to step through, and `/` is labelled *Filter* on the home screen but
*Search* while you are reading a session log.

## Inside a session

When attached to a fujimoto-managed tmux session, press `Ctrl-A` (configurable
via `FUJIMOTO_META_KEY`) to enter a one-shot "fujimoto mode", then:

| Key | Action |
|---|---|
| `t` | Split a terminal pane below claude (30% height). Press again to toggle focus between claude and the terminal — only one extra pane at a time. Run `exit` in the pane to close it. |
| `T` | Open a full-height side pane on the right. Same behavior as `t`: press again to toggle focus. |
| `v` | Open VS Code at the session's working directory. |
| `w` | Open a native terminal window at the session's working directory. |
| `f` | Fork this session — detaches back to the fujimoto TUI and opens the **Fork session** flow for this worktree, so you get the usual name prompt, base-branch menu and conversation picker. |
| `s` | Stop this session — closes claude but keeps the session in your list as 🟠, ready to resume. No prompt. |
| `d` | Detach the tmux session (returns you to the fujimoto TUI). |
| `r` | Restart fujimoto — reloads it (e.g. after an upgrade) and reattaches to this session in the same terminal. claude keeps running. Same as `fujimoto restart`. |
| `x` | End this session. With a split open it kills just that pane (with confirmation), as before. With claude alone in the window it detaches to the fujimoto TUI and asks whether to **terminate** (default), **park** 🅿️ or merely **stop** 🟠 it. |
| `[` | Enter copy mode (scrollback / selection). |
| `?` | Flash the binding cheatsheet in the status bar. |

Set `FUJIMOTO_META_KEY=""` to disable the chord entirely, or to an alternative
tmux key spec (e.g. `M-f`, `C-Space`) to remap. `FUJIMOTO_META_KEY` and
`FUJIMOTO_TMUX_PREFIX` must differ — fujimoto will refuse to start a session
otherwise.

## Quick terminal

Fujimoto can install a **one-press** global tmux binding that toggles a 30%
bottom terminal pane: press `` Ctrl-` `` once to open the pane in the current
working directory; press again to cycle focus between the panes. The first
time you launch fujimoto you'll be asked whether to enable it. The choice is
remembered as `quick_terminal` in `~/.config/fujimoto/config.yaml`, and a
toggle on the home screen (or `fujimoto config set quick_terminal off
--global`) flips it later. A choice made by an older version, in
`~/.cache/fujimoto/settings.json`, is copied over automatically the first time.

This is a tmux *root-table* binding (`bind-key -n`), which means it's
**server-global** — installing it affects every tmux session on the machine,
not just the ones fujimoto created. Re-applied on every fujimoto session
create so it survives a `tmux kill-server`.

Override the key with `FUJIMOTO_QUICK_TERMINAL_KEY` (defaults to `` C-` ``).
Set it to an empty string to disable the feature regardless of the saved
preference; the home-screen toggle then shows `disabled (env)`.

**Removing the binding.** Because it lives on the tmux server, removing the
`quick_terminal` setting does *not* clear an already-installed binding. To remove it:

- Toggle it off from the fujimoto home screen (preferred — runs
    `tmux unbind-key -n` for you), **or**
- Run ``tmux unbind-key -n 'C-`'`` (substitute your configured key) for a
    one-off removal that survives until the next fujimoto session create, **or**
- Run `tmux kill-server` to wipe all tmux state including this binding.

Note: when the saved preference is `on`, fujimoto re-applies the binding on
every session create (so it survives a `tmux kill-server`). Toggle it off
first if you want the removal to stick across launches.

> **Terminal caveat**: many terminals swallow or remap `` Ctrl-` `` (iTerm2,
> Ghostty, Alacritty and others use it for a "quake-mode" toggle, and most
> terminals don't send a distinguishable code for ``Ctrl`` plus a non-letter
> key by default). If the binding doesn't fire, either remap your terminal
> to forward `` Ctrl-` `` to tmux, or pick a different key via the env var.

## tmux controls

The tmux prefix defaults to `Ctrl-B` (tmux's standard default) and is
configurable via `FUJIMOTO_TMUX_PREFIX`:

| Shortcut | Action |
|----------|--------|
| `Ctrl-B D` | Detach (leave running) |
| `Ctrl-B [` | Scroll/copy mode |
| `Ctrl-B X` | Kill pane |

The same actions are also reachable from the fujimoto chord — e.g. `Ctrl-A d`,
`Ctrl-A [`, `Ctrl-A x` — so swapping the prefix off `Ctrl-A` doesn't cost you
these bindings.

These options are set per-session and don't affect your global tmux config.

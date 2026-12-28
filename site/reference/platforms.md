# Platforms and terminals

## Platform support

Fujimoto's full experience (the interactive TUI, tmux panes, in-session
shortcuts) runs on macOS and Linux. On **Windows** (Git Bash) the command
line works without tmux and sessions run **in the background** — see
[Windows without tmux](#windows-without-tmux) below.

- **macOS**: "Open terminal → New window" and [session links](resuming-sessions.md#fujimoto-link) use Terminal.app, or iTerm2 with `fujimoto config set terminal iterm2 --global`. tmux is auto-installable via brew.
- **Linux**: "Open terminal → New window" uses `FUJIMOTO_TERMINAL` if set, otherwise auto-detects a common terminal emulator (gnome-terminal, konsole, kitty, alacritty, wezterm, foot, xfce4-terminal, tilix, terminator, xterm). `FUJIMOTO_TERMINAL` accepts a `{dir}` placeholder for the working directory; if absent, the directory is appended as the final argument. tmux must be installed manually — fujimoto will print the right command for your distro (apt-get / dnf / pacman / zypper / apk).
- **Windows**: `fujimoto new`, `resume`, `list`, `search`, `log`, `stop`,
    `connect`, `config`, `send` and `broadcast` work under Git Bash without
    tmux. Sessions launch headless (in the background, supervised by fujimoto)
    and `fujimoto connect` attaches to one in your current terminal; detaching
    leaves it running. `FUJIMOTO_TERMINAL` opens Windows Terminal when set (or
    `wt`); the interactive TUI and tmux-only shortcuts (`Ctrl-A …`, quick
    terminal) are not available yet.

"Open terminal → This window" instead pauses the TUI and launches your `$SHELL` as a child process with the working directory set to the session path. Running `exit` returns you to fujimoto, on the same session's action menu.

## Running inside cmux

Fujimoto works inside the [cmux](https://cmux.com) terminal, and does two
things for it:

- **Each Claude session stays its own.** Sessions in fujimoto's tmux no longer
    inherit the cmux pane that happened to start tmux, so cmux's notifications
    and session list don't pile every session onto that one pane.
- **Panes come back after cmux restarts.** While you're attached to a session,
    fujimoto tells cmux to restore the pane by running
    `fujimoto --attach <session>`. When cmux brings the pane back, that
    reattaches to the session if it is still running in tmux. If the session
    has gone (after a reboot, or whatever took tmux down), the pane asks
    `Resume its Claude conversation (…) here? [Y/n]`. Enter resumes the session
    on its Claude conversation, as resuming it from the recovered list would;
    `n` opens the home screen. Nothing starts until you answer, so a restore of
    many panes doesn't start many Claude sessions at once. A session you
    stopped or parked yourself isn't offered; that pane opens the home screen.

cmux runs a third-party restore command automatically only after you approve
it once. You can review the pane's restore command from cmux (the pane's
resume menu, or **Settings > Terminal > Resume Commands**) and allow it to
resume automatically. Until you do, cmux keeps the command for a manual
`cmux restore --surface`.

## Windows without tmux

On Windows, fujimoto needs no tmux: sessions run **headless** — claude is
started in the background (no window) behind a fujimoto supervisor, and your
terminal stays free.

```sh
fujimoto new fix-tests                     # launches in the background, attaches here
fujimoto connect                           # attach to a running session (picks when only one)
fujimoto connect proj/fix-tests            # attach by name
fujimoto new fix-tests --detach            # start it in the background only
fujimoto list && fujimoto log proj/fix-tests
fujimoto stop proj/fix-tests
```

Inside `fujimoto connect`, what you type goes to the session; `/interrupt`
stops the current turn, `/detach` leaves the session running, `/stop` ends
it (`fujimoto resume …` brings a stopped background session back). The
transcript still lands in Claude Code's own logs, so `fujimoto log`,
`fujimoto search` and `fujimoto send` work as usual.

Two things to know:

- **Permissions cannot be asked mid-session in a background session.** The
    launch applies `headless_permission_mode` (default `acceptEdits`: file
    edits are allowed, other tools still need pre-approval). Set a different
    mode or pre-approve tools in your Claude settings for background work:
    `fujimoto config set headless_permission_mode bypassPermissions --global`.
- `FUJIMOTO_WINDOWS_LAUNCH` (default `auto`) picks the launch path: `auto`
    is headless when tmux is absent, `headless`/`tmux` force one.

```sh
fujimoto connect        # then, inside:
                        # type a message → sends it to the session
                        # /interrupt → stop the current turn
                        # /detach → detach; the session keeps running
                        # /stop → stop the session (resumable later)
```

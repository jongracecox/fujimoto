# `terminal.py`

**`terminal.py`** — Open native terminal windows in a session's directory:
- `open_terminal(directory, command=None)` — platform dispatch. macOS: the global config's `terminal` key (`_mac_terminal`): `terminal` (the default, Terminal.app) or `iterm2`; `iterm2` without `/Applications/iTerm.app` raises `OSError` rather than quietly using Terminal. An unreadable config falls back to the default (logged as `terminal.config_unreadable`). `command`, an argv, runs in the new window after `cd` (session links use it for `fujimoto resume <id>`); macOS-only, Linux and Windows raise `OSError`. Linux: `FUJIMOTO_TERMINAL` env var → auto-detected emulator. Windows (win32): `FUJIMOTO_TERMINAL` → Windows Terminal (`wt -d <dir>`) → `cmd /c start` console (launched with `cwd=directory`). Raises `OSError` on unsupported platforms or when no terminal is found.
- `_shell_line(directory, command)` — `cd <dir> && <command>`, both shell-quoted (`shlex`), then AppleScript-quoted by the callers.
- `_has_iterm()` — checks for `/Applications/iTerm.app`
- `_open_iterm(directory, command)` — AppleScript: new iTerm2 window, `write text` the shell line.
- `_open_terminal_app(directory, command)` — no command: `open -a Terminal <dir>`. With one: AppleScript `do script`; when Terminal isn't running, launching it opens a window, so the script goes `in window 1` instead of opening a second.
- `_open_linux_terminal(directory)` — uses `FUJIMOTO_TERMINAL` if set; otherwise probes `_LINUX_TERMINALS` (gnome-terminal, konsole, kitty, alacritty, wezterm, foot, xfce4-terminal, tilix, terminator, xterm) and spawns the first one found via `subprocess.Popen` with `start_new_session=True` so it survives parent exit.
- `_open_windows_terminal(directory)` — `FUJIMOTO_TERMINAL` honoured too, but parsed with POSIX token rules *off* (`shlex.split(..., posix=False)`, quote marks stripped) so Windows paths with backslashes survive whole; then `wt.exe`, then a plain console window. `start_new_session` is POSIX-only, so nothing sets it here.
- `_format_args(args, directory)` — substitutes `{dir}` placeholder; appends directory if no placeholder present.

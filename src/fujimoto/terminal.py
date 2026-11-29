"""Open a new terminal window in a given directory.

Cross-platform: macOS uses the app named by the global config's ``terminal``
key (``terminal`` for Terminal.app, the default, or ``iterm2``). Linux uses
the ``FUJIMOTO_TERMINAL`` env var if set, otherwise auto-detects a common
terminal emulator on PATH. Windows opens Windows Terminal (``wt.exe``) and
falls back to a console window via ``cmd /c start``.

The ``FUJIMOTO_TERMINAL`` env var is shell-quoted and may contain ``{dir}`` as
a placeholder for the working directory. If ``{dir}`` is absent, the directory
is appended as the final argument. Examples:

    FUJIMOTO_TERMINAL="alacritty --working-directory {dir}"
    FUJIMOTO_TERMINAL="kitty --directory {dir}"
    FUJIMOTO_TERMINAL="wezterm start --cwd {dir}"
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from fujimoto import debug

from .config import ConfigError
from .global_config import DEFAULT_TERMINAL, MacTerminal, load_global_config

# (executable, args-with-{dir}-placeholder). First match on PATH wins.
_LINUX_TERMINALS: list[tuple[str, list[str]]] = [
    ("x-terminal-emulator", ["--working-directory={dir}"]),
    ("gnome-terminal", ["--working-directory={dir}"]),
    ("konsole", ["--workdir", "{dir}"]),
    ("xfce4-terminal", ["--working-directory={dir}"]),
    ("tilix", ["--working-directory={dir}"]),
    ("terminator", ["--working-directory={dir}"]),
    ("kitty", ["--directory", "{dir}"]),
    ("alacritty", ["--working-directory", "{dir}"]),
    ("wezterm", ["start", "--cwd", "{dir}"]),
    ("foot", ["--working-directory={dir}"]),
    ("xterm", ["-e", "cd {dir} && exec ${{SHELL:-/bin/sh}}"]),
]


def _has_iterm() -> bool:
    """Check if iTerm2 is installed."""
    return Path("/Applications/iTerm.app").exists()


def _shell_line(directory: Path, command: Sequence[str] | None) -> str:
    """`cd <dir>`, then the command if there is one, shell-quoted."""
    line = f"cd {shlex.quote(str(directory))}"
    return f"{line} && {shlex.join(command)}" if command else line


def _open_iterm(directory: Path, command: Sequence[str] | None = None) -> None:
    """Open a new iTerm2 window in the given directory using AppleScript."""
    line = _applescript_quote(_shell_line(directory, command))
    script = f"""
    tell application "iTerm"
        activate
        set newWindow to (create window with default profile)
        tell current session of newWindow
            write text "{line}"
        end tell
    end tell
    """
    subprocess.run(["osascript", "-e", script], check=True)


def _open_terminal_app(directory: Path, command: Sequence[str] | None = None) -> None:
    """Open a new Terminal.app window in the given directory.

    Without a command, `open -a` is enough. With one, `do script` runs it in
    a new window; when Terminal isn't running yet, launching it opens a
    window of its own, so the command goes into that one instead.
    """
    if not command:
        subprocess.run(["open", "-a", "Terminal", str(directory)], check=True)
        return
    line = _applescript_quote(_shell_line(directory, command))
    script = f"""
    if application "Terminal" is running then
        tell application "Terminal" to do script "{line}"
    else
        tell application "Terminal"
            activate
            do script "{line}" in window 1
        end tell
    end if
    tell application "Terminal" to activate
    """
    subprocess.run(["osascript", "-e", script], check=True)


def _mac_terminal() -> MacTerminal:
    """The configured macOS terminal; the default if the config can't be read."""
    try:
        return load_global_config().terminal or DEFAULT_TERMINAL
    except ConfigError as e:
        debug.log("terminal.config_unreadable", detail=debug.rv(str(e)))
        return DEFAULT_TERMINAL


def _applescript_quote(s: str) -> str:
    """Escape a string for use inside AppleScript double quotes."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _format_args(args: list[str], directory: Path) -> list[str]:
    """Substitute ``{dir}`` in each arg; append directory if no placeholder."""
    dir_str = str(directory)
    if any("{dir}" in a for a in args):
        return [a.replace("{dir}", dir_str) for a in args]
    return [*args, dir_str]


def _open_linux_terminal(directory: Path) -> None:
    """Open a Linux terminal emulator in the given directory.

    Uses ``FUJIMOTO_TERMINAL`` if set, else probes a list of common terminals.
    """
    custom = _custom_terminal_command()
    if custom is not None:
        # POSIX token grammar: FUJIMOTO_TERMINAL is documented shell-quoted,
        # and paths here keep their POSIX spelling.
        parts = shlex.split(custom)
        if not parts:
            msg = "FUJIMOTO_TERMINAL is set but empty"
            raise OSError(msg)
        executable = parts[0]
        if not shutil.which(executable):
            msg = f"FUJIMOTO_TERMINAL refers to '{executable}' but it is not on PATH"
            raise OSError(msg)
        cmd = [executable, *_format_args(parts[1:], directory)]
        subprocess.Popen(cmd, start_new_session=True)
        return

    for executable, args in _LINUX_TERMINALS:
        if shutil.which(executable):
            cmd = [executable, *_format_args(args, directory)]
            subprocess.Popen(cmd, start_new_session=True)
            return

    msg = (
        "No supported terminal emulator found on PATH. Set FUJIMOTO_TERMINAL "
        "to your terminal command (e.g. 'alacritty --working-directory {dir}')."
    )
    raise OSError(msg)


def _custom_terminal_command() -> str | None:
    """The FUJIMOTO_TERMINAL value, or None when unset/blank."""
    custom = os.environ.get("FUJIMOTO_TERMINAL", "").strip()
    return custom or None


def _open_windows_terminal(directory: Path) -> None:
    """Open a terminal window on Windows in the given directory.

    ``FUJIMOTO_TERMINAL`` is honoured ("shell-quoted" here means the Windows
    command line: split with POSIX rules off, so backslash paths survive),
    then Windows Terminal, then a plain console window via ``start``.
    """
    custom = _custom_terminal_command()
    if custom is not None:
        parts = shlex.split(custom, posix=False)
        parts = [p.strip('"') for p in parts if p.strip('"')]
        if not parts:
            msg = "FUJIMOTO_TERMINAL is set but empty"
            raise OSError(msg)
        executable = parts[0]
        if not shutil.which(executable):
            msg = f"FUJIMOTO_TERMINAL refers to '{executable}' but it is not on PATH"
            raise OSError(msg)
        cmd = [executable, *_format_args(parts[1:], directory)]
        subprocess.Popen(cmd)
        return

    wt = shutil.which("wt.exe") or shutil.which("wt")
    if wt:
        subprocess.Popen([wt, "-d", str(directory)])
        return

    subprocess.Popen(["cmd", "/c", "start", "", "cmd"], cwd=str(directory))


def open_terminal(directory: Path, command: Sequence[str] | None = None) -> None:
    """Open a new terminal window in the given directory.

    macOS: the configured ``terminal`` (Terminal.app unless set to
    ``iterm2``), optionally running ``command`` there.
    Linux: ``FUJIMOTO_TERMINAL`` env var, or auto-detected terminal emulator.
    Windows: ``FUJIMOTO_TERMINAL``, then Windows Terminal, then a console.
    Running a command is macOS-only.
    """
    debug.log(
        "terminal.open",
        directory=debug.rp(directory),
        platform=sys.platform,
        command=bool(command),
        fujimoto_terminal=os.environ.get("FUJIMOTO_TERMINAL", "[unset]"),
    )
    if sys.platform == "darwin":
        app = _mac_terminal()
        debug.log("terminal.mac_app", app=app)
        if app == "iterm2":
            if not _has_iterm():
                msg = (
                    "terminal is set to iterm2, but iTerm2 is not installed in "
                    "/Applications (fujimoto config unset terminal --global)"
                )
                raise OSError(msg)
            _open_iterm(directory, command)
        else:
            _open_terminal_app(directory, command)
        return

    if sys.platform.startswith("linux"):
        if command:
            msg = "Running a command in a new terminal window is macOS-only"
            raise OSError(msg)
        _open_linux_terminal(directory)
        return

    if sys.platform == "win32":
        if command:
            msg = "Running a command in a new terminal window is macOS-only"
            raise OSError(msg)
        _open_windows_terminal(directory)
        return

    msg = f"Opening a terminal is not supported on platform '{sys.platform}'"
    raise OSError(msg)

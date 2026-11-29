"""Platform seams: the small OS-dependent behaviours fujimoto forks on.

One place for the checks that used to be copy-pasted per module (`os.kill`
liveness, `resolve()` path equality) so Windows branches have a single shape.
Every helper must be importable on every platform — the OS-specific imports
(`ctypes.windll`, `msvcrt`, `fcntl`) live inside function bodies or branches,
never at module level, so importing this file on macOS, Linux or Windows is
always safe.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

# True only when this is native Windows Python (Git Bash, or plain cmd). The
# TUI/tmux half of fujimoto does not run here; the CLI does once these seams
# are honoured at the call sites.
IS_WINDOWS = sys.platform == "win32"

# Windows: ask about the process without needing to open it for anything more.
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# GetExitCodeProcess returns this while the process has not exited.
_STILL_ACTIVE = 259


def pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists.

    POSIX asks with `os.kill(pid, 0)`: `PermissionError` means it exists but
    belongs to someone else, which still counts — the question is whether a
    recorded pid is stale. Windows has no signal-0 probe, so it asks
    `OpenProcess` + `GetExitCodeProcess` (`STILL_ACTIVE` means alive). Only
    pids this user can query about answer at all; a pid that fails to open is
    reported dead, which is the right bias for liveness of our own record of
    our own children.

    >>> pid_alive(os.getpid())
    True
    >>> pid_alive(0)
    False
    """
    if pid <= 0:
        return False
    if IS_WINDOWS:
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _win_pid_alive(pid: int) -> bool:
    """Windows probe behind `IS_WINDOWS`. Uses ctypes lazily so importing the
    module on POSIX never touches Windows symbols."""
    if sys.platform != "win32":  # pragma: win32 cover
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def same_path(a: Path | str, b: Path | str) -> bool:
    """Whether two paths name the same location.

    `normcase` makes Windows comparisons case- and separator-insensitive; it
    is a no-op on POSIX, so POSIX results are identical to the plain
    `resolve()` equality these callers used before. Falls back to
    non-symlink-resolving comparison when `resolve()` fails on one side
    (usually a path that no longer exists).
    """
    try:
        left: str = os.path.normcase(Path(a).resolve())
        right: str = os.path.normcase(Path(b).resolve())
    except OSError:
        try:
            left = os.path.normcase(os.path.abspath(Path(a)))  # noqa: PLW2901
            right = os.path.normcase(os.path.abspath(Path(b)))  # noqa: PLW2901
        except (OSError, ValueError):  # pragma: no cover - abspath barely raises
            return False
    return left == right


def looks_like_windows_path(path: Path | str) -> bool:
    """Whether a path string is shaped like a native Windows path.

    A drive-letter prefix or any backslash. Under Windows Python, every
    absolute path looks like this; under MSYS, `Path.home()` etc. still
    produce native drive-letter paths, so MSYS-style `/c/Users/...` strings
    are the ones that return False — they should be treated as POSIX-shaped.

    >>> looks_like_windows_path(Path(r"C:\\Users\\alice\\repo"))
    True
    >>> looks_like_windows_path(Path("/Users/alice/repo"))
    False
    >>> looks_like_windows_path("/c/Users/alice/repo")
    False
    """
    text = str(path)
    drive_prefix = (
        len(text) >= 2 and text[1] == ":" and text[0].isascii() and text[0].isalpha()
    )
    return drive_prefix or "\\" in text


if __name__ == "__main__":  # pragma: no cover
    import doctest

    doctest.testmod()

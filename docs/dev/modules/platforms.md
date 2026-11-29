# `platforms.py`

**`platforms.py`** — Platform seams: the small OS-dependent behaviours
fujimoto forks on, in one place, so Windows branches have a single shape:
- `IS_WINDOWS` — `sys.platform == "win32"` (native Windows Python; MSYS/Git
  Bash included — `Path` there produces drive-letter paths).
- `pid_alive(pid)` — liveness of a recorded pid. POSIX: `os.kill(pid, 0)`
  (`PermissionError` counts as alive). win32: ctypes `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`
  + `GetExitCodeProcess` (`STILL_ACTIVE` means alive). Windows has no
  signal-0 semantics (see the Windows gotcha). `claude/live.py` and
  `broadcast.py` both delegate here.
- `same_path(a, b)` — `normcase(resolve())` string equality, with an
  `abspath` fallback when `resolve()` raises; `normcase` is a no-op on POSIX,
  so POSIX results are exactly what the old per-module `resolve()` compares
  gave. Callers: `cli._matching_worktree`, `session_query._same_path`.
- `looks_like_windows_path(text)` — drive-letter prefix or any backslash.
  Decides *per path*, not per platform, which encoding rules apply
  (log_parser) — an MSYS `/c/Users/...` string stays POSIX-shaped.

**Rule: no OS-specific import at module level.** `ctypes.windll`, `msvcrt`,
`fcntl` live inside branches/functions, so importing this module is safe on
every platform (same rule `filelock.py` follows since Windows support).

Tests: `tests/test_platforms.py` (pid_alive dispatch via monkeypatched
`IS_WINDOWS`/`_win_pid_alive`; `same_path`; `looks_like_windows_path`).

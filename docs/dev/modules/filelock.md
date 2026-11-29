# `filelock.py`

**`filelock.py`** — Locking for the shared JSON stores (`sessions.json`,
`launch_options.json`):
- `locked(path, *, timeout=2.0)` — an exclusive non-blocking lock on a sidecar
  `<file>.lock`, yielding whether the lock was taken. POSIX uses
  `fcntl.flock`; Windows uses `msvcrt.locking` on region 0 — both
  `kernel`-released on holder exit, so a crash cannot leave a stale lock. The
  actual kernel calls live in `_try_exclusive`/`_release`, which tests inject
  (monkeypatch on POSIX CI) to drive the Windows branch. While held, the lock
  file holds `{"pid", "command", "since"}` — for diagnosis only
  (`read_holder`); it is cleared on release. **A timeout is not an error**:
  the block runs unlocked (the old behaviour) and `filelock.timeout` logs the
  holder, because bookkeeping must never freeze the TUI. `filelock.waited`
  logs any wait.
- Windows difference: `msvcrt` locks a byte *range* at the current position
  (the code seeks to 0 and claims one byte, mirroring flock's whole-file
  semantics), and Python's CRT releases the range when the process exits —
  same crash-safety guarantee, reached differently. The holder text is
  written with `lseek(0)` + `write`, not `os.pwrite` (POSIX-only; see the
  Windows gotcha).
- `atomic_write(path, text)` — temp file in the same directory, then
  `os.replace`; the temp file never survives a failure. (`os.replace`
  over an existing file is the portable atomic rename.)
- `tests/test_filelock.py::test_concurrent_writers_lose_nothing` runs real
  processes against both stores. Keep it: it is the only test that fails
  when locking is missing.

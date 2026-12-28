"""Headless background sessions: claude runs detached, `fujimoto connect` attaches.

For Windows without tmux (and any tmux-less box): an interactive claude TUI
cannot be detached and reattached without a pty multiplexer, so instead the
claude process runs *headless* — `-p --output-format stream-json
--input-format stream-json --verbose` — with fujimoto holding its
stdin/stdout in a detached supervisor. The transcript still lands in
`~/.claude/projects`, so `list`/`log`/`search` work unchanged; attaching is
`fujimoto connect NAME`, which renders the live stream and forwards typed
input. Detaching leaves the session running: `connect` is a view, not the
process's owner.

Per session, under `~/.fujimoto/headless/<dir-name>/` (the tmux-session
name with `/` folded to `_`):

- `launch.json` — argv, cwd, claude session id, first prompt; written once
  by `launch`.
- `stream.jsonl` — every claude stream event, appended verbatim.
- `status.json` — `{state, exit_code, pid, updated}`; state is
  `starting → running → idle` (a finished turn) → `exited`.
- `control.json` — `{port, token, pid}` while the supervisor lives.

Control channel: newline-delimited JSON over loopback TCP, token gated
(the file the token lives in is user-readable, so it gates accidental
traffic, not hostile code — the same trust level as everything else under
the home directory). Ops: `send_message`, `interrupt`, `stop`, `ping`.

Permissions in a headless session cannot be interactive in this phase: the
launcher adds `--permission-mode` from the global
`headless_permission_mode` (default `acceptEdits`) unless the session's own
options already name one. Unapproved tools are denied by claude itself;
raise the permission mode or pre-approve tools in settings to let them
through.

Rendering (`render_event`) is a pure event → display-lines function, so the
interesting half of `connect` is unit-testable without a terminal.

Windows job object: claude is assigned to a `KILL_ON_JOB_CLOSE` job owned by
the supervisor, so killing the supervisor can never orphan claude.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue

from fujimoto import debug, filelock
from fujimoto.session_state import StopKind, mark_stopped

POLL_SECONDS = 0.4

_HEADLESS_FLAGS = (
    "-p",
    "--output-format",
    "stream-json",
    "--input-format",
    "stream-json",
    "--verbose",
)

# claude's documented `--permission-mode` choices.
PERMISSION_MODES = (
    "acceptEdits",
    "auto",
    "bypassPermissions",
    "manual",
    "dontAsk",
    "plan",
)

DEFAULT_PERMISSION_MODE = "acceptEdits"


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def sessions_root() -> Path:
    return Path.home() / ".fujimoto" / "headless"


def dir_name(name: str) -> str:
    """Filesystem-safe directory for a tmux-style session name (`/` folded)."""
    return name.replace("/", "_")


def session_dir(name: str) -> Path:
    return sessions_root() / dir_name(name)


def read_status(name: str) -> dict | None:
    try:
        return json.loads((session_dir(name) / "status.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None


LAUNCH_MODES = ("auto", "headless", "tmux")
WINDOWS_LAUNCH_ENV = "FUJIMOTO_WINDOWS_LAUNCH"


def should_use_headless() -> bool:
    """Whether this launch runs headless instead of in a tmux pane.

    `FUJIMOTO_WINDOWS_LAUNCH` (`auto` by default) overrides: `headless`
    forces it wherever tmux is missing, `tmux` forces the tmux path, `auto`
    takes headless only on native Windows without a *runnable* tmux (a
    broken binary on PATH counts as absent — see `tmux.is_tmux_installed`).
    macOS/Linux never take the headless path on their own — that is a change
    of OS behaviour, not a mode.
    """
    setting = os.environ.get(WINDOWS_LAUNCH_ENV, "").strip().lower() or "auto"
    if setting not in LAUNCH_MODES:
        debug.log(
            "headless.launch_mode", setting=setting, error="unknown-mode", using="auto"
        )
        setting = "auto"
    debug.log("headless.launch_mode", setting=setting)
    if setting == "tmux":
        return False
    if not sys.platform == "win32":
        return False
    # "Installed" means *runnable*: a broken MSYS tmux on PATH (rc=3221225785,
    # STATUS_ENTRYPOINT_NOT_FOUND) sends launches headless, not into a tmux
    # path that cannot work.
    from fujimoto.tmux import is_tmux_installed

    return not is_tmux_installed()


# ---------------------------------------------------------------------------
# Launcher (CLI side)
# ---------------------------------------------------------------------------


def has_permission_mode_flag(args: tuple[str, ...] | list[str]) -> bool:
    """Whether `args` already choose a permission mode.

    >>> has_permission_mode_flag(("--verbose",))
    False
    >>> has_permission_mode_flag(("--permission-mode=auto",))
    True
    >>> has_permission_mode_flag(("--permission-mode", "plan"))
    True
    """
    return any(
        a == "--permission-mode" or a.startswith("--permission-mode=") for a in args
    )


def build_headless_argv(
    *,
    system_prompt: str | None,
    resume_session_id: str | None,
    fork_session: bool,
    extra_args: tuple[str, ...] | list[str],
    session_id: str | None,
    command_prefix: tuple[str, ...],
    permission_mode: str | None = None,
) -> list[str]:
    """The claude argv a headless supervisor runs.

    Mirrors `build_claude_command`'s flag order (launch options before the
    fixed flags — a variadic option like `--allowedTools a b` would
    otherwise swallow a following argument), then the headless streaming
    flags last. The initial prompt, if any, reaches claude over the stream
    (sent by the supervisor); with `--input-format stream-json` claude's
    input lives on stdin.
    """
    argv = [os.fspath(part) for part in command_prefix or ("claude",)]
    argv.extend(extra_args)
    if session_id:
        argv += ["--session-id", session_id]
    if resume_session_id:
        argv += ["--resume", resume_session_id]
        if fork_session:
            argv.append("--fork-session")
    if system_prompt:
        argv += ["--append-system-prompt", system_prompt]
    if permission_mode and not has_permission_mode_flag(extra_args):
        argv += ["--permission-mode", permission_mode]
    argv.extend(_HEADLESS_FLAGS)
    return argv


def launch(
    name: str,
    *,
    working_dir: Path,
    system_prompt: str | None,
    resume_session_id: str | None,
    fork_session: bool,
    extra_args: tuple[str, ...] | list[str],
    session_id: str | None,
    prompt: str | None,
    command_prefix: tuple[str, ...],
) -> int:
    """Start a detached supervisor running claude for `name`. Returns its pid.

    The supervisor is this module spawned detached
    (`python -m fujimoto.headless supervise <name>`): the CLI exits, the
    session keeps running, and the pid is what `SessionRecord.supervisor_pid`
    records for liveness checks.
    """
    permission_mode = _headless_permission_mode()

    directory = session_dir(name)
    directory.mkdir(parents=True, exist_ok=True)
    argv = build_headless_argv(
        system_prompt=system_prompt,
        resume_session_id=resume_session_id,
        fork_session=fork_session,
        extra_args=extra_args,
        session_id=session_id,
        command_prefix=command_prefix,
        permission_mode=permission_mode,
    )
    spec = {
        "argv": argv,
        "cwd": str(working_dir),
        "claude_session_id": session_id,
        "name": name,
        "prompt": prompt,
    }
    filelock.atomic_write(
        directory / "launch.json", json.dumps(spec, indent=2, sort_keys=True) + "\n"
    )
    debug.log(
        "headless.launch",
        session=debug.rv(name),
        cwd=debug.rp(working_dir),
        argv=argv,
        permission_mode=permission_mode,
        prompt_chars=len(prompt or ""),
    )
    pid = _spawn_supervisor(name)
    _write_status(name, state="starting")
    debug.log("headless.supervisor_started", session=debug.rv(name), pid=pid)
    return pid


def _headless_permission_mode() -> str:
    from fujimoto.global_config import load_global_config

    try:
        return load_global_config().headless_permission_mode or DEFAULT_PERMISSION_MODE
    except Exception:  # noqa: BLE001 - a config error must never block a launch
        debug.log("headless.permission_mode", error="config-unreadable")
        return DEFAULT_PERMISSION_MODE


def _spawn_supervisor(name: str) -> int:
    cmd = [sys.executable, "-m", "fujimoto.headless", "supervise", name]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)  # noqa: S603 - a fixed argv we built
    return proc.pid


# ---------------------------------------------------------------------------
# Supervisor (`python -m fujimoto.headless supervise <name>`)
# ---------------------------------------------------------------------------


def supervise(name: str) -> None:
    """Own one claude process: pipes, stream log, status file, control server.

    Runs detached, for exactly one session. Ends when claude ends, recording
    the exit in `status.json` and marking the session record stopped. A
    `stop` control op closes claude's stdin (which ends `claude -p`); a
    `kill`/`taskkill` of the supervisor takes claude with it via the Windows
    job object (POSIX: normal child reaping, then our own exit).
    """
    directory = session_dir(name)
    spec = json.loads((directory / "launch.json").read_text())
    argv = [str(a) for a in spec["argv"]]
    cwd = Path(spec["cwd"])

    incoming: Queue = Queue()
    server = _ControlServer(name, incoming)
    server.start()
    _write_control(directory, server)

    proc = subprocess.Popen(  # noqa: S603 - argv from this module's launch()
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _adopt_windows_job(proc)
    _write_status(name, state="running", pid=proc.pid)
    debug.log(
        "headless.supervise", session=debug.rv(name), pid=proc.pid, cwd=debug.rp(cwd)
    )

    # The first message is the session's `--prompt`, when it has one.
    # Streaming input queues natively, so typing mid-turn is fine.
    if spec.get("prompt"):
        incoming.put(user_message_json(spec["prompt"]))
    threading.Thread(target=_stdin_writer, args=(proc, incoming), daemon=True).start()

    assert proc.stdout is not None
    with (directory / "stream.jsonl").open("a") as stream:
        stream.write(json.dumps({"type": "fujimoto.launch", "argv": argv}) + "\n")
        stream.flush()
        for line in proc.stdout:
            stream.write(line.rstrip("\n") + "\n")
            stream.flush()
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            _track_running_state(name, event)

    exit_code = proc.wait()
    _write_status(name, state="exited", exit_code=exit_code)
    debug.log("headless.exited", session=debug.rv(name), exit_code=exit_code)
    # The stop op sets stop_requested, so an exit through `fujimoto stop` (or
    # `/stop`) records the kind it asked for; anything else reads as recovered.
    kind = server.stop_kind if server.stop_requested.is_set() else StopKind.RECOVERED
    mark_stopped(name, spec.get("claude_session_id"), kind=kind)
    server.stop_requested.set()
    server.stop()
    (directory / "control.json").unlink(missing_ok=True)


def user_message_json(text: str) -> str:
    """One stream-json user message line. Multi-line input stays one line."""
    return json.dumps(
        {"type": "user", "message": {"role": "user", "content": text}},
        separators=(",", ":"),
    )


def interrupt_json() -> str:
    """One stream-json interrupt control request line."""
    return json.dumps(
        {
            "type": "control_request",
            "request_id": "fj-interrupt",
            "request": {"subtype": "interrupt"},
        },
        separators=(",", ":"),
    )


def _stdin_writer(proc: subprocess.Popen, incoming: Queue) -> None:
    """Push queued input lines into claude's stdin until closed."""
    stdin = proc.stdin
    if stdin is None:  # pragma: no cover - we always open a pipe
        return
    while True:
        item = incoming.get()
        if item is None:
            try:
                stdin.close()
            except OSError:  # pragma: no cover - already gone
                pass
            return
        try:
            stdin.write(item if item.endswith("\n") else item + "\n")
            stdin.flush()
        except (BrokenPipeError, OSError):  # pragma: no cover - claude died
            return


def _track_running_state(name: str, event: dict) -> None:
    """running ↔ idle from the stream. Nothing else, ever."""
    event_type = event.get("type")
    if event_type == "system" and event.get("subtype") == "init":
        _write_status(name, state="running")
    elif event_type == "result":
        _write_status(name, state="idle")


class _ControlServer:
    """Loopback TCP control: one token, ops as single JSON lines.

    `stop_requested` is how a `stop` op reaches `supervise` without a
    second channel: the stdin queue gets the sentinel that closes claude,
    and the flag says why. `stop_kind` is whether that stop was a park: the
    supervisor writes the record last, so it has to know.
    """

    def __init__(self, name: str, incoming: Queue) -> None:
        self._name = name
        self._incoming = incoming
        self.token = secrets.token_hex(16)
        self.port = _free_loopback_port()
        self.stop_requested = threading.Event()
        self.stop_kind = StopKind.STOPPED
        self._socket: socket.socket | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", self.port))
        sock.listen(4)
        sock.settimeout(0.25)
        self._socket = sock
        debug.log(
            "headless.control_server", session=debug.rv(self._name), port=self.port
        )
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        sock = self._socket
        assert sock is not None
        while not self._stopping.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:  # pragma: no cover - closed under us
                return
            with conn:
                try:
                    file = conn.makefile("r")
                    # One reply per request line: the client holds the socket
                    # open until it has its reply, so handling must not wait
                    # for EOF.
                    for line in file:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            op = json.loads(line)
                        except json.JSONDecodeError:
                            _reply(conn, {"ok": False, "error": "bad json"})
                            continue
                        self._handle(op, conn)
                    file.close()
                except (OSError, ValueError):  # pragma: no cover - bad client
                    debug.log("headless.control_error", session=debug.rv(self._name))
        sock.close()

    def _handle(self, op: dict, conn: socket.socket) -> None:
        if not secrets.compare_digest(str(op.get("token", "")), self.token):
            _reply(conn, {"ok": False, "error": "unauthorized"})
            return
        kind = op.get("op")
        if kind == "send_message":
            text = op.get("text")
            if not isinstance(text, str) or not text:
                _reply(conn, {"ok": False, "error": "empty message"})
                return
            self._incoming.put(user_message_json(text))
            _reply(conn, {"ok": True})
        elif kind == "interrupt":
            self._incoming.put(interrupt_json())
            _reply(conn, {"ok": True})
        elif kind == "stop":
            # Set before the flag, which is what `supervise` checks first.
            self.stop_kind = (
                StopKind.PARKED if op.get("park") is True else StopKind.STOPPED
            )
            self.stop_requested.set()
            self._incoming.put(None)  # the stdin sentinel: claude exits
            _reply(conn, {"ok": True})
        elif kind == "ping":
            _reply(conn, {"ok": True, "pid": os.getpid()})
        else:
            _reply(conn, {"ok": False, "error": f"unknown op {kind!r}"})

    def stop(self) -> None:
        self._stopping.set()


def _free_loopback_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _reply(conn: socket.socket, doc: dict) -> None:
    try:
        conn.sendall((json.dumps(doc) + "\n").encode())
    except OSError:  # pragma: no cover - client hung up
        pass


def _write_control(directory: Path, server: _ControlServer) -> None:
    filelock.atomic_write(
        directory / "control.json",
        json.dumps({"port": server.port, "token": server.token, "pid": os.getpid()})
        + "\n",
    )


def read_control(name: str) -> dict | None:
    try:
        return json.loads((session_dir(name) / "control.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None


def control_request(name: str, op: dict, timeout: float = 3.0) -> dict:
    """One control op as a client. Raises ConnectionError when unreachable."""
    control = read_control(name)
    if control is None:
        raise ConnectionError("not running (no control file)")
    with socket.create_connection(
        ("127.0.0.1", control["port"]), timeout=timeout
    ) as conn:
        conn.sendall((json.dumps({"token": control["token"], **op}) + "\n").encode())
        file = conn.makefile("r")
        line = file.readline()
        if not line:
            raise ConnectionError("control server closed without answering")
        return json.loads(line)


# ---------------------------------------------------------------------------
# Status / rendering
# ---------------------------------------------------------------------------


def _write_status(
    name: str, *, state: str, pid: int | None = None, exit_code: int | None = None
) -> None:
    doc: dict = {"state": state, "updated": _now()}
    existing = read_status(name) or {}
    if pid is None and "pid" in existing:
        doc["pid"] = existing["pid"]
    elif pid is not None:
        doc["pid"] = pid
    if exit_code is not None:
        doc["exit_code"] = exit_code
    filelock.atomic_write(
        session_dir(name) / "status.json", json.dumps(doc, indent=2) + "\n"
    )


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def render_event(event: dict) -> list[str]:
    """Display lines for one stream event. Unknown events render as nothing.

    Pure: a parsed event in, lines out. Thinking is hidden; a tool call
    collapses to one line with a peek at its input.
    """
    if event.get("type") != "assistant":
        if event.get("type") == "result":
            return _render_result(event)
        return []
    lines: list[str] = []
    blocks = (event.get("message") or {}).get("content") or []
    if isinstance(blocks, list):
        for block in blocks:
            block_type = block.get("type")
            if block_type == "text":
                text = (block.get("text") or "").strip()
                if text:
                    lines.append(text)
            elif block_type == "tool_use":
                lines.append(f"→ {block.get('name', 'tool')} {_tool_hint(block)}")
    return lines


def _render_result(event: dict) -> list[str]:
    bits = [f"· {event.get('subtype', 'done')}"]
    cost = event.get("total_cost_usd")
    if cost is not None:
        bits.append(f"${cost:.4f}")
    duration = event.get("duration_ms")
    if duration is not None:
        bits.append(f"{duration / 1000:.1f}s")
    return ["  ".join(bits)]


def _tool_hint(block: dict) -> str:
    """A short peek at a tool's input, for the one-line call summary."""
    input_data = block.get("input")
    if not isinstance(input_data, dict):
        return ""
    for key in ("command", "file_path", "pattern", "url", "query", "description"):
        value = input_data.get(key)
        if isinstance(value, str) and value:
            value = " ".join(value.split())
            return value if len(value) <= 80 else value[:77] + "…"
    return ""


# ---------------------------------------------------------------------------
# Connect (the attach view) and stop
# ---------------------------------------------------------------------------


def stop(name: str, *, park: bool = False) -> bool:
    """End a headless session. False when nothing is running to stop.

    `park` makes the supervisor record it as parked rather than stopped.
    """
    try:
        control_request(name, {"op": "stop", "park": park})
    except (ConnectionError, OSError):
        return False
    return True


def connect(
    name: str,
    *,
    stdin=None,
    stdout=None,
) -> str:
    """Attach to a headless session in this terminal. Returns how it ended.

    Renders only new stream lines (the full transcript is `fujimoto log`);
    typed input becomes user messages; `/interrupt`, `/stop` and `/detach`
    are the built-ins. Detaching keeps the session running. `stdin`/`stdout`
    are injectable so tests can drive the loop without a tty.
    """
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    stream_path = session_dir(name) / "stream.jsonl"
    offset = stream_path.stat().st_size if stream_path.exists() else 0
    stdout.write(f"[connected to {name} — /interrupt /stop /detach]\n")
    stdout.flush()
    typed_queue: Queue[str] = Queue()
    threading.Thread(target=_read_lines, args=(stdin, typed_queue), daemon=True).start()
    while True:
        new_lines, offset = render_new_lines(stream_path, offset)
        for line in new_lines:
            stdout.write(line + "\n")
            stdout.flush()
        if _session_ended(name):
            stdout.write(f"[{name} is not running — resume with fujimoto resume]\n")
            stdout.flush()
            return "exited"
        try:
            typed = typed_queue.get(timeout=POLL_SECONDS)
        except Empty:
            continue
        typed = typed.strip()
        if typed == "/detach":
            return "detached"
        if typed == "/stop":
            if not stop(name):
                stdout.write("fujimoto: no running supervisor\n")
                stdout.flush()
                return "gone"
            stdout.write("[stopping…]\n")
            stdout.flush()
            return "stopped"
        if typed == "/interrupt":
            try:
                control_request(name, {"op": "interrupt"})
            except OSError:
                stdout.write("fujimoto: could not reach the session\n")
                stdout.flush()
            continue
        if not typed:
            continue
        try:
            control_request(name, {"op": "send_message", "text": typed})
        except OSError:
            stdout.write("fujimoto: could not reach the session\n")
            stdout.flush()
            return "gone"


def _read_lines(stdin, out: Queue) -> None:
    try:
        for line in stdin:
            out.put(line)
    except OSError:  # pragma: no cover - stdin closed under us
        pass


def render_new_lines(stream_path: Path, offset: int) -> tuple[list[str], int]:
    """(rendered lines, new offset) for stream content appended since `offset`."""
    try:
        with stream_path.open("r") as fh:
            fh.seek(offset)
            text = fh.read()
            new_offset = fh.tell()
    except OSError:
        return [], offset
    lines: list[str] = []
    for raw in text.splitlines():
        try:
            lines.extend(render_event(json.loads(raw)))
        except json.JSONDecodeError:
            continue
    return lines, new_offset


def _session_ended(name: str) -> bool:
    return (read_status(name) or {}).get("state") == "exited"


# ---------------------------------------------------------------------------
# Windows job object (win32 only; the structs are inert data on every OS)
# ---------------------------------------------------------------------------

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _adopt_windows_job(proc: subprocess.Popen) -> None:
    """Assign claude to a kill-on-close job so it cannot outlive the supervisor."""
    if sys.platform != "win32":  # pragma: win32 cover
        return
    kernel32 = ctypes.windll.kernel32
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        job, 9, ctypes.byref(info), ctypes.sizeof(info)
    ):
        return
    kernel32.AssignProcessToJobObject(job, int(proc._handle))

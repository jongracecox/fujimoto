"""Tests for headless background sessions (`fujimoto/headless.py`).

The supervisor is exercised against a *fake claude* — a stub script that
speaks stream-json — never against real sessions or real data.
"""

from __future__ import annotations

import io
import json
import queue
import socket
import sys
import textwrap
import threading
import time

import pytest

from fujimoto import headless, session_state


FAKE_CLAUDE = textwrap.dedent(
    """
    import json, sys
    log = open(sys.argv[1], "a")
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init",
                                 "model": "fake-1b"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        log.write(line + "\\n")
        log.flush()
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "user":
            text = obj["message"]["content"]
            sys.stdout.write(json.dumps({"type": "assistant", "message": {
                "content": [{"type": "text", "text": f"echo: {text}"}]}}) + "\\n")
            sys.stdout.write(json.dumps({"type": "result", "subtype": "success",
                                         "total_cost_usd": 0.01,
                                         "duration_ms": 12}) + "\\n")
            sys.stdout.flush()
        elif obj.get("type") == "control_request":
            sys.stdout.write(json.dumps({"type": "control_response"}) + "\\n")
            sys.stdout.flush()
    # stdin closed: exit 0
    sys.exit(0)
    """
)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    # session_state uses Path.home() too, but reads it at call time — the
    # patch above covers both.
    return tmp_path


def _write_launch(name: str, args, cwd, **extra) -> None:
    directory = headless.session_dir(name)
    directory.mkdir(parents=True, exist_ok=True)
    spec = {
        "argv": [str(a) for a in args],
        "cwd": str(cwd),
        "claude_session_id": "fake-claude-id",
        "name": name,
        **extra,
    }
    (directory / "launch.json").write_text(json.dumps(spec))


@pytest.fixture
def supervisor(isolated_home, tmp_path):
    """A running supervisor over the fake claude; stops it at teardown."""
    fake_log = tmp_path / "fake-claude-input.log"
    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE_CLAUDE)
    name = "proj/test-h"
    _write_launch(name, [sys.executable, str(fake), str(fake_log)], tmp_path)
    # The real flow marks the session open at launch, then the supervisor
    # marks it stopped on exit — give it that record to start from.
    session_state.mark_open(
        name,
        cwd=tmp_path,
        project="proj",
        session_type="chat",
        claude_session_id="fake-claude-id",
        mode="headless",
        supervisor_pid=0,
    )
    thread = threading.Thread(target=headless.supervise, args=(name,), daemon=True)
    thread.start()
    _wait_until(lambda: headless.read_control(name) is not None, "control.json")
    yield name, fake_log
    headless.stop(name)
    thread.join(timeout=20)
    assert not thread.is_alive(), "supervise did not end after stop"


def _wait_until(predicate, what: str, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.05)


class TestBuildHeadlessArgv:
    def test_full_composition(self) -> None:
        argv = headless.build_headless_argv(
            system_prompt="you are a fork",
            resume_session_id="abc",
            fork_session=True,
            extra_args=("--verbose",),
            session_id="s1",
            command_prefix=("ollama", "launch", "claude", "--"),
            permission_mode="acceptEdits",
        )
        assert argv[:2] == ["ollama", "launch"]
        assert argv[2] == "claude"
        assert "--verbose" in argv
        assert "--session-id" in argv
        assert "--resume" in argv and "--fork-session" in argv
        assert "--permission-mode" in argv
        assert argv[-6:] == [
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--verbose",
        ]

    def test_permission_mode_not_duplicated(self) -> None:
        argv = headless.build_headless_argv(
            system_prompt=None,
            resume_session_id=None,
            fork_session=False,
            extra_args=("--permission-mode", "plan"),
            session_id=None,
            command_prefix=(),
        )
        assert argv.count("--permission-mode") == 1
        assert argv[argv.index("--permission-mode") + 1] == "plan"

    def test_empty_prefix_is_plain_claude(self) -> None:
        argv = headless.build_headless_argv(
            system_prompt=None,
            resume_session_id=None,
            fork_session=False,
            extra_args=(),
            session_id=None,
            command_prefix=(),
        )
        assert argv == [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--verbose",
        ]


class TestPermissionModeFlag:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (("--verbose",), False),
            (("--permission-mode=auto",), True),
            (("--permission-mode", "plan"), True),
        ],
    )
    def test_detection(self, args, expected) -> None:
        assert headless.has_permission_mode_flag(args) is expected


class TestStreamJson:
    def test_user_message_is_one_line(self) -> None:
        assert headless.user_message_json("hi") == (
            '{"type":"user","message":{"role":"user","content":"hi"}}'
        )

    def test_interrupt_shape(self) -> None:
        obj = json.loads(headless.interrupt_json())
        assert obj["type"] == "control_request"
        assert obj["request"]["subtype"] == "interrupt"


class TestRenderEvent:
    def test_assistant_text(self) -> None:
        event = {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": " hello world "}]},
        }
        assert headless.render_event(event) == ["hello world"]

    def test_tool_use_collapses(self) -> None:
        event = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "git status"},
                    },
                    {"type": "text", "text": "done"},
                ]
            },
        }
        assert headless.render_event(event) == [
            "→ Bash git status",
            "done",
        ]

    def test_thinking_hidden(self) -> None:
        event = {
            "type": "assistant",
            "message": {"content": [{"type": "thinking", "thinking": "secret plan"}]},
        }
        assert headless.render_event(event) == []

    def test_result_summarises(self) -> None:
        event = {
            "type": "result",
            "subtype": "success",
            "total_cost_usd": 0.0123,
            "duration_ms": 2500,
        }
        assert headless.render_event(event) == ["· success  $0.0123  2.5s"]

    def test_unknown_is_nothing(self) -> None:
        assert headless.render_event({"type": "mystery"}) == []
        assert headless.render_event({}) == []


class TestRenderNewLines:
    def test_reads_appended_events_and_advances_offset(self, tmp_path) -> None:
        path = tmp_path / "stream.jsonl"
        path.write_text('{"type": "assistant", "message": {"content": []}}\n')
        lines, offset = headless.render_new_lines(path, 0)
        assert lines == []
        with path.open("a") as fh:
            fh.write(
                '{"type": "assistant", "message": {"content": '
                '[{"type": "text", "text": "hi"}]}}\n'
            )
        lines, offset2 = headless.render_new_lines(path, offset)
        assert lines == ["hi"]
        _again, _ = headless.render_new_lines(path, offset2)
        assert headless.render_new_lines(path, offset2) == ([], offset2)

    def test_missing_file_is_empty(self, tmp_path) -> None:
        assert headless.render_new_lines(tmp_path / "gone.jsonl", 0) == ([], 0)


class TestControlServer:
    def test_send_message_reaches_the_queue(self, tmp_path, isolated_home) -> None:
        incoming: queue.Queue = queue.Queue()
        server = headless._ControlServer("proj/test-cs", incoming)
        server.start()
        headless._write_control(headless.session_dir("proj/test-cs"), server)
        try:
            answer = headless.control_request(
                "proj/test-cs", {"op": "send_message", "text": "hi"}
            )
            assert answer == {"ok": True}
            assert incoming.get(timeout=5) == headless.user_message_json("hi")
        finally:
            server.stop()

    def test_wrong_token_refused(self, tmp_path, isolated_home) -> None:
        incoming: queue.Queue = queue.Queue()
        server = headless._ControlServer("proj/test-cs2", incoming)
        server.start()
        try:
            with socket.create_connection(
                ("127.0.0.1", server.port), timeout=3
            ) as conn:
                conn.sendall(b'{"token": "nope", "op": "ping"}\n')
                answer = json.loads(conn.makefile("r").readline())
            assert answer == {"ok": False, "error": "unauthorized"}
            assert incoming.empty()
        finally:
            server.stop()

    def test_ping_and_stop(self, tmp_path, isolated_home) -> None:
        incoming: queue.Queue = queue.Queue()
        server = headless._ControlServer("proj/test-cs3", incoming)
        server.start()
        headless._write_control(headless.session_dir("proj/test-cs3"), server)
        try:
            assert headless.control_request("proj/test-cs3", {"op": "ping"})["ok"]
            assert not server.stop_requested.is_set()
            assert headless.stop("proj/test-cs3")
            assert server.stop_requested.is_set()
            assert incoming.get(timeout=5) is None  # the stdin sentinel
        finally:
            server.stop()


class TestSupervise:
    def test_full_lifecycle(self, supervisor) -> None:
        name, fake_log = supervisor
        # The launch marker is recorded even before any stream event.
        _wait_until(
            lambda: (
                "fujimoto.launch"
                in (
                    headless.sessions_root() / headless.dir_name(name) / "stream.jsonl"
                ).read_text()
            ),
            "stream file",
        )
        status = headless.read_status(name)
        assert status is not None and status["state"] in ("running", "idle")
        assert status.get("exit_code") is None

        assert headless.control_request(name, {"op": "send_message", "text": "hi"}) == {
            "ok": True
        }

        _wait_until(
            lambda: (headless.read_status(name) or {}).get("state") == "idle",
            "idle after the turn",
        )

        headless.stop(name)
        _wait_until(
            lambda: (headless.read_status(name) or {}).get("state") == "exited",
            "exited",
        )
        # The supervisor marks the record stopped as its last act.
        _wait_until(lambda: session_state.load_state().get(name) is not None, "record")
        record = session_state.load_state().get(name)
        assert record is not None
        # A stop is the user's decision, not a disappearance.
        assert record.stop_kind == session_state.StopKind.STOPPED

    def test_cli_park_survives_the_supervisor_exit(
        self, supervisor, monkeypatch, capsys
    ) -> None:
        """The supervisor stamps the record last, so it must know it's a park."""
        from fujimoto import cli

        name, _fake_log = supervisor
        monkeypatch.setattr("sys.argv", ["fujimoto", "stop", name, "--park", "--json"])
        cli.main()
        assert json.loads(capsys.readouterr().out)["stop_kind"] == "parked"
        # control.json goes after the supervisor's own mark_stopped.
        _wait_until(lambda: headless.read_control(name) is None, "supervisor exit")
        record = session_state.load_state()[name]
        assert record.stop_kind is session_state.StopKind.PARKED

    def test_connect_detaches_and_leaves_it_running(self, supervisor) -> None:
        name, _fake_log = supervisor
        outcome = headless.connect(
            name, stdin=io.StringIO("/detach\n"), stdout=io.StringIO()
        )
        assert outcome == "detached"
        # Still alive: ping answers.
        assert headless.control_request(name, {"op": "ping"})["ok"] is True

    def test_connect_forwards_typed_input(self, supervisor) -> None:
        name, fake_log = supervisor
        headless.connect(
            name, stdin=io.StringIO("hello there\n/detach\n"), stdout=io.StringIO()
        )
        _wait_until(
            lambda: (
                fake_log.exists()
                and headless.user_message_json("hello there") in fake_log.read_text()
            ),
            "the typed message reaching claude's stdin",
        )

    def test_connect_ends_when_the_session_ends(self, supervisor) -> None:
        name, _fake_log = supervisor
        headless.stop(name)
        outcome = headless.connect(name, stdin=io.StringIO(), stdout=io.StringIO())
        assert outcome == "exited"


class TestLaunchMode:
    def test_not_on_windows_always_false(self, monkeypatch) -> None:
        monkeypatch.delenv("FUJIMOTO_WINDOWS_LAUNCH", raising=False)
        assert headless.should_use_headless() is False

    def test_forced_headless_without_tmux(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("fujimoto.tmux.is_tmux_installed", lambda: False)
        monkeypatch.setenv("FUJIMOTO_WINDOWS_LAUNCH", "headless")
        assert headless.should_use_headless() is True

    def test_forced_headless_with_tmux_uses_tmux(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("fujimoto.tmux.is_tmux_installed", lambda: True)
        monkeypatch.setenv("FUJIMOTO_WINDOWS_LAUNCH", "headless")
        assert headless.should_use_headless() is False

    def test_tmux_setting_forces_tmux(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("fujimoto.tmux.is_tmux_installed", lambda: False)
        monkeypatch.setenv("FUJIMOTO_WINDOWS_LAUNCH", "tmux")
        assert headless.should_use_headless() is False

    def test_auto_on_windows_without_tmux(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("fujimoto.tmux.is_tmux_installed", lambda: False)
        monkeypatch.delenv("FUJIMOTO_WINDOWS_LAUNCH", raising=False)
        assert headless.should_use_headless() is True

    def test_unknown_setting_falls_back_to_auto(self, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr("fujimoto.tmux.is_tmux_installed", lambda: False)
        monkeypatch.setenv("FUJIMOTO_WINDOWS_LAUNCH", "wat?")
        assert headless.should_use_headless() is True


class TestCliFindsHeadlessAfterReload:
    """`connect` (no name) and `stop` find headless sessions via sessions.json."""

    def test_headless_record_found_after_reload(self, isolated_home) -> None:
        from fujimoto import cli

        session_state.mark_open(
            "proj/bg",
            cwd=isolated_home,
            project="proj",
            session_type="worktree",
            claude_session_id="abcd1234-ffff",
        )
        session_state.mark_open(
            "proj/pane", cwd=isolated_home, project="proj", session_type="worktree"
        )
        session_state.set_supervisor("proj/bg", mode="headless", supervisor_pid=4321)

        assert [n for n, _ in cli._headless_open_sessions()] == ["proj/bg"]
        found = cli._find_headless("abcd1234")
        assert found is not None and found[0] == "proj/bg"
        assert cli._find_headless("proj/pane") is None

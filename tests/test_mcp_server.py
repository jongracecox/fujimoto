from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from fujimoto import broadcast, debug, mcp_server, session_query
from fujimoto.claude.log_parser import encode_project_path
from fujimoto.claude.search import ContentMode
from fujimoto.global_config import update_global_key
from fujimoto.mcp_server import Commands, FujimotoToolError
from fujimoto.version import get_version

pytest.importorskip("mcp")

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDqZqdeM8UD5c8bP1N3xsHbsnyHKuxZ3G8ZIhXmGhgk1"
OTHER = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    yield
    debug.disable()


@pytest.fixture(autouse=True)
def _refs_pass_through(request: pytest.FixtureRequest):
    """Session refs reach the mocked loaders as given (TestSessionIdFor aside)."""
    if request.node.cls is not None and request.node.cls.__name__ == "TestSessionIdFor":
        yield
        return
    with patch.object(mcp_server, "session_id_for", side_effect=lambda ref: ref):
        yield


def _signers(*signers: tuple[str, str, str]) -> None:
    update_global_key(
        "broadcast",
        {
            "enabled": True,
            "signers": [{"name": n, "public_key": k, "role": r} for n, k, r in signers],
        },
    )


class FakeRun:
    """Records argv/cwd and answers like the CLI would."""

    def __init__(self, stdout: object = None, rc: int = 0, stderr: str = "") -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self.stdout = json.dumps(stdout if stdout is not None else {"ok": True})
        self.rc = rc
        self.stderr = stderr

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, cwd))
        return subprocess.CompletedProcess(argv, self.rc, self.stdout, self.stderr)

    @property
    def argv(self) -> list[str]:
        return self.calls[-1][0]


# -- Read tools --


class TestReadTools:
    def test_list_maps_arguments(self) -> None:
        scope = session_query.Scope(all_projects=True)
        with (
            patch.object(session_query, "resolve_scope", return_value=scope) as rs,
            patch.object(session_query, "run_list") as run,
            patch.object(session_query, "list_json", return_value={"sessions": []}),
        ):
            assert mcp_server.list_sessions("proj", False, True, 5, format="json") == {
                "sessions": []
            }
        rs.assert_called_once_with(
            project="proj", all_projects=False, outside_repo_all=True
        )
        run.assert_called_once_with(
            scope, limit=5, running_only=True, waiting_only=False, states=(), refs=()
        )

    def test_project_and_all_projects_conflict(self) -> None:
        with pytest.raises(FujimotoToolError, match="not both"):
            mcp_server.list_sessions("proj", True)

    def test_query_error_becomes_tool_error(self) -> None:
        with (
            patch.object(
                session_query,
                "resolve_scope",
                side_effect=session_query.QueryError("no project named x"),
            ),
            pytest.raises(FujimotoToolError, match="no project named x"),
        ):
            mcp_server.search_sessions("q", project="x")

    def test_search_maps_arguments(self) -> None:
        scope = session_query.Scope(all_projects=True)
        with (
            patch.object(session_query, "resolve_scope", return_value=scope),
            patch.object(session_query, "run_search") as run,
            patch.object(session_query, "search_json", return_value={"hits": []}),
        ):
            mcp_server.search_sessions("ABC-123", raw=True, limit=3, sort="relevance")
        run.assert_called_once_with(
            "ABC-123",
            scope,
            regex=False,
            case_sensitive=False,
            mode=ContentMode.RAW,
            limit=3,
            sort=session_query.SortOrder.RELEVANCE,
        )

    def test_read_defaults_to_a_tail(self) -> None:
        with (
            patch.object(session_query, "load_log") as load,
            patch.object(session_query, "log_json", return_value={}),
        ):
            mcp_server.read_transcript("8f0e2c1a", format="json")
        assert load.call_args.kwargs["tail"] == mcp_server.DEFAULT_TAIL

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"summary": True},
            {"grep": "x"},
            {"head": 3},
            {"after": 4},
            {"reply_to": "m1"},
            {"index": 5},
        ],
    )
    def test_read_window_given_keeps_everything_else(self, kwargs: dict) -> None:
        with (
            patch.object(session_query, "load_log") as load,
            patch.object(session_query, "log_json", return_value={}),
        ):
            mcp_server.read_transcript("8f0e2c1a", format="json", **kwargs)
        assert load.call_args.kwargs["tail"] is None

    def test_read_rejects_unknown_roles(self) -> None:
        with pytest.raises(FujimotoToolError, match="unknown role"):
            mcp_server.read_transcript("8f0e2c1a", roles=["robot"])

    def test_read_rejects_summary_with_cursor(self) -> None:
        with pytest.raises(FujimotoToolError, match="summary"):
            mcp_server.read_transcript("8f0e2c1a", summary=True, after=3)

    def test_wait_is_capped(self) -> None:
        with (
            patch.object(session_query, "load_log_waiting") as waiting,
            patch.object(session_query, "log_json", return_value={}),
        ):
            mcp_server.read_transcript("8f0e2c1a", after=1, wait=9999, format="json")
        assert waiting.call_args.kwargs["wait"] == mcp_server.MAX_WAIT

    def test_reads_a_real_transcript(self, tmp_path: Path) -> None:
        cwd = tmp_path / "w"
        log = tmp_path / "claude" / "projects" / encode_project_path(cwd) / "conv.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": str(cwd),
                    "timestamp": "2026-10-20T10:00:00Z",
                    "message": {"content": "fix the bug"},
                }
            )
            + "\n"
        )
        with patch.object(
            session_query.ActivityIndex,
            "gather",
            return_value=session_query.ActivityIndex([], {}, {}),
        ):
            data = mcp_server.read_transcript("conv", format="json")
            text = mcp_server.read_transcript("conv")
            cut = mcp_server.read_transcript("conv", fields=["cursor"])
        assert isinstance(data, dict)
        assert [m["text"] for m in data["messages"]] == ["fix the bug"]
        assert isinstance(text, str) and "fix the bug" in text
        assert text.startswith("# session conv")
        assert cut == {"session_id": "conv", "cursor": 0}

    def test_full_read(self, tmp_path: Path) -> None:
        """Whole payloads come back, but not a flood of them by accident."""
        small = "\n".join([*(f"line {i}" for i in range(50)), "Next: keep me"])
        big = "y" * (mcp_server.MAX_FULL_CHARS + 1)
        log = tmp_path / "conv.jsonl"
        log.write_text(
            "\n".join(
                json.dumps(
                    {
                        "type": "user",
                        "message": {"content": [{"type": "tool_result", "content": c}]},
                    }
                )
                for c in (small, big)
            )
        )
        ref = str(log)
        with patch.object(
            session_query.ActivityIndex,
            "gather",
            return_value=session_query.ActivityIndex([], {}, {}),
        ):
            clipped = mcp_server.read_transcript(ref)
            assert isinstance(clipped, str)
            assert "… (20 of 51 lines shown)" in clipped
            whole = mcp_server.read_transcript(ref, full=True, head=1)
            assert isinstance(whole, str) and whole.endswith(small)
            for format in ("text", "json"):
                with pytest.raises(FujimotoToolError, match=r"#1 \(100,001\), #0"):
                    mcp_server.read_transcript(ref, full=True, format=format)
            # Only what is returned counts.
            assert mcp_server.read_transcript(ref, full=True, fields=["cursor"])
            one = mcp_server.read_transcript(ref, index=1)
            assert isinstance(one, str) and big in one
            with pytest.raises(FujimotoToolError, match="no message #9"):
                mcp_server.read_transcript(ref, index=9)

    def test_full_read_of_a_raw_fallback_is_limited_too(self, tmp_path: Path) -> None:
        log = tmp_path / "broken.jsonl"
        long = "z" * mcp_server.MAX_FULL_CHARS
        log.write_text(f'{{"type": "user", "message": "a"}}\n{long}\n')
        with pytest.raises(FujimotoToolError, match=r"#1 \(100,000\), #0"):
            mcp_server.read_transcript(str(log), full=True)

    def test_list_text_default_drops_cli_hints(self) -> None:
        with (
            patch.object(session_query, "run_list"),
            patch.object(
                session_query,
                "format_list",
                return_value="● 8f0e2c1a  proj  now  idle\n\n1 session\nNext: fujimoto list",
            ),
        ):
            out = mcp_server.list_sessions(all_projects=True)
        assert out == "● 8f0e2c1a  proj  now  idle\n\n1 session"

    def test_list_filters_and_refs(self) -> None:
        from fujimoto.claude.log_parser import SessionState

        with (
            patch.object(session_query, "resolve_scope") as rs,
            patch.object(session_query, "run_list") as run,
            patch.object(
                session_query, "list_json", return_value={"sessions": []}
            ) as lj,
        ):
            mcp_server.list_sessions(
                project="ignored",
                sessions=["8f0e", "peer-1"],
                waiting=True,
                states=["waiting_for_user"],
                fields=["active.waiting", "title"],
            )
        rs.assert_not_called()  # named sessions are found anywhere
        assert run.call_args.args[0].all_projects
        kw = run.call_args.kwargs
        assert kw["refs"] == ("8f0e", "peer-1") and kw["waiting_only"] is True
        assert kw["states"] == (SessionState.WAITING_FOR_USER,)
        assert lj.call_args.args[1] == ("active.waiting", "title")  # fields → json

    def test_bad_state_and_field(self) -> None:
        with pytest.raises(FujimotoToolError, match="unknown state 'busy'.*working"):
            mcp_server.list_sessions(states=["busy"])
        with pytest.raises(FujimotoToolError, match="unknown field 'nope'"):
            mcp_server.list_sessions(fields=["nope"])
        with pytest.raises(FujimotoToolError, match="unknown field"):
            mcp_server.read_transcript("s", fields=["active.nope"])

    def test_list_ref_error(self) -> None:
        with (
            patch.object(
                session_query,
                "run_list",
                side_effect=session_query.QueryError("no session matches 'zz'"),
            ),
            pytest.raises(FujimotoToolError, match="no session matches"),
        ):
            mcp_server.list_sessions(sessions=["zz"])

    def test_search_text_and_json(self) -> None:
        scope = session_query.Scope(all_projects=True)
        with (
            patch.object(session_query, "resolve_scope", return_value=scope),
            patch.object(session_query, "run_search"),
            patch.object(session_query, "format_search", return_value="hit\nNext: x"),
            patch.object(session_query, "search_json", return_value={"hits": []}),
        ):
            assert mcp_server.search_sessions("q") == "hit"
            assert mcp_server.search_sessions("q", format="json") == {"hits": []}

    def test_listening_and_status(self) -> None:
        _signers(("me", KEY, "user"))
        with patch.object(broadcast, "list_listeners", return_value=[]):
            data = mcp_server.listening_sessions()
        assert data["enabled"] is True and data["listening"] == []
        assert data["version"] == get_version()
        with patch.object(broadcast, "status", return_value=[]):
            assert mcp_server.message_status("abc") == {"messages": []}

    def test_server_health(self) -> None:
        from fujimoto import mcp_doctor
        from fujimoto.mcp_setup import Check

        seen: list[str | None] = []

        def checks(key: str | None) -> list[Check]:
            seen.append(key)
            return [
                Check("version", "ok", "same"),
                Check("SSH agent", "fail", "no key"),
            ]

        with patch.object(mcp_doctor, "self_checks", side_effect=checks):
            data = mcp_server.server_health("ssh-ed25519 AAAA")
        assert seen == ["ssh-ed25519 AAAA"]
        assert data["ok"] is False and data["messaging"] is True
        assert data["version"] == get_version()
        assert [c["name"] for c in data["checks"]] == ["version", "SSH agent"]

    def test_status_error(self) -> None:
        with (
            patch.object(broadcast, "status", side_effect=OSError("denied")),
            pytest.raises(FujimotoToolError, match="denied"),
        ):
            mcp_server.message_status()

    def test_agent_instructions_is_the_bundled_guide(self) -> None:
        assert mcp_server.agent_instructions() == session_query.agent_instructions()
        # It must keep covering project setup, the part a session tool's
        # description can't hold.
        for word in ("copy", "link", "init", ".fujimoto.yaml"):
            assert word in mcp_server.agent_instructions()


# -- Mutating tools --


class TestCommands:
    def test_start_session_runs_in_project_root(self, tmp_path: Path) -> None:
        run = FakeRun({"tmux_session": "proj/x"})
        scope = session_query.Scope(all_projects=False, project="proj", root=tmp_path)
        with patch.object(session_query, "resolve_scope", return_value=scope):
            out = Commands(run=run).start_session(
                "proj", "fix it", base="develop", prompt="-start here"
            )
        assert out == {"tmux_session": "proj/x"}
        assert run.calls == [
            (
                ["new", "fix it", "--detach", "--base=develop", "--prompt=-start here"],
                tmp_path,
            )
        ]

    def test_start_session_base_conflict(self) -> None:
        with pytest.raises(FujimotoToolError, match="not both"):
            Commands(run=FakeRun()).start_session(
                "p", "t", base="b", current_branch=True
            )

    def test_start_chat(self) -> None:
        run = FakeRun()
        Commands(run=run).start_chat("proj", title="q", scratch=True, prompt="hi")
        assert run.argv == [
            "chat",
            "q",
            "--project=proj",
            "--detach",
            "--in-scratch",
            "--prompt=hi",
        ]
        Commands(run=run).start_chat("proj", worktree="20261020-x")
        assert run.argv == ["chat", "--project=proj", "--detach", "--in=20261020-x"]
        with pytest.raises(FujimotoToolError, match="not both"):
            Commands(run=run).start_chat("proj", worktree="w", scratch=True)

    def test_resume_runs_in_the_sessions_cwd(self, tmp_path: Path) -> None:
        run = FakeRun()
        found = MagicMock(session_id="8f0e2c1a-full", cwd=tmp_path)
        with patch.object(session_query, "resolve_session", return_value=found):
            Commands(run=run).resume_session("8f0e", fork=True, wait=10, prompt="go")
        assert run.calls == [
            (
                [
                    "resume",
                    "8f0e2c1a-full",
                    "--detach",
                    "--fork",
                    "--wait=10",
                    "--prompt=go",
                ],
                tmp_path,
            )
        ]

    def test_resume_missing_cwd_falls_back_to_home(self, tmp_path: Path) -> None:
        run = FakeRun()
        found = MagicMock(session_id="s", cwd=tmp_path / "gone")
        with patch.object(session_query, "resolve_session", return_value=found):
            Commands(run=run).resume_session("s")
        assert run.calls[0][1] == Path.home()

    def test_resume_unknown(self) -> None:
        with (
            patch.object(
                session_query,
                "resolve_session",
                side_effect=session_query.QueryError("no session log"),
            ),
            pytest.raises(FujimotoToolError, match="no session log"),
        ):
            Commands(run=FakeRun()).resume_session("zz")

    def test_stop(self) -> None:
        run = FakeRun({"stopped": True})
        assert Commands(run=run).stop_session("proj/x") == {"stopped": True}
        assert run.argv == ["stop", "proj/x", "--json"]

    def test_stop_park(self) -> None:
        run = FakeRun({"stopped": True})
        Commands(run=run).stop_session("proj/x", park=True)
        assert run.argv == ["stop", "proj/x", "--json", "--park"]

    def test_send_signs_with_the_key(self) -> None:
        run = FakeRun({"id": "m1"})
        Commands(key=KEY, run=run).send_message("peer-1", "status?", ttl="10m", wait=2)
        assert run.argv == [
            "send",
            "peer-1",
            "status?",
            f"--key={KEY}",
            "--ttl=10m",
            "--wait=2",
            "--json",
        ]

    @pytest.mark.parametrize("approval", ["merge PR 42", "", "--json"])
    def test_send_passes_an_approval_to_the_cli(self, approval: str) -> None:
        """Even an empty one, so the CLI refuses it rather than it being dropped."""
        run = FakeRun({"id": "m1"})
        Commands(key=KEY, run=run).send_message("s", "go", approval=approval)
        assert run.argv[-1] == f"--approval={approval}"

    def test_broadcast_needs_one_scope(self) -> None:
        run = FakeRun()
        c = Commands(key=KEY, run=run)
        with pytest.raises(FujimotoToolError, match="exactly one"):
            c.broadcast("hi")
        with pytest.raises(FujimotoToolError, match="exactly one"):
            c.broadcast("hi", project="p", all_projects=True)
        c.broadcast("hi", project="p")
        assert run.argv[:4] == ["broadcast", "send", "hi", "--project=p"]
        c.broadcast("hi", all_projects=True)
        assert run.argv[3] == "--all-projects"

    @pytest.mark.parametrize("value", ["-rf", "--json", "  "])
    def test_flag_like_positionals_are_refused(self, value: str) -> None:
        with pytest.raises(FujimotoToolError):
            Commands(key=KEY, run=FakeRun()).send_message("s", value)

    def test_cli_error_is_its_last_stderr_line(self) -> None:
        run = FakeRun(rc=1, stderr="noise\nfujimoto: session 8f is not running\n")
        with pytest.raises(FujimotoToolError, match=r"^session 8f is not running$"):
            Commands(run=run).stop_session("8f")

    def test_cli_error_keeps_the_reason_above_the_outcome(self) -> None:
        run = FakeRun(
            rc=1,
            stderr="+ uv sync\nerror: no lockfile\n"
            "fujimoto: init: 'uv sync\n--frozen' failed (exit code 2)\n"
            "fujimoto: project config setup failed; not launched\n",
        )
        with pytest.raises(FujimotoToolError) as exc:
            Commands(run=run).stop_session("x")
        assert str(exc.value) == (
            "init: 'uv sync\n--frozen' failed (exit code 2)\n"
            "project config setup failed; not launched"
        )

    def test_cli_error_is_bounded_and_keeps_the_end(self) -> None:
        run = FakeRun(rc=1, stderr="fujimoto: " + "x" * 5000 + "\nfujimoto: the end")
        with pytest.raises(FujimotoToolError) as exc:
            Commands(run=run).stop_session("x")
        assert len(str(exc.value)) == mcp_server.MAX_ERROR_CHARS
        assert str(exc.value).endswith("the end")

    def test_cli_error_from_argparse_is_the_last_line(self) -> None:
        run = FakeRun(rc=2, stderr="usage: fujimoto stop\nfujimoto stop: error: bad")
        with pytest.raises(FujimotoToolError, match="^fujimoto stop: error: bad$"):
            Commands(run=run).stop_session("x")

    def test_cli_error_without_stderr(self) -> None:
        with pytest.raises(FujimotoToolError, match="exit 2"):
            Commands(run=FakeRun(rc=2)).stop_session("8f")

    def test_stderr_notes_are_kept(self) -> None:
        run = FakeRun({"a": 1}, stderr="trust this directory first")
        assert (
            Commands(run=run).stop_session("x")["notes"] == "trust this directory first"
        )

    def test_non_json_output(self) -> None:
        run = FakeRun()
        run.stdout = "hello"
        with pytest.raises(FujimotoToolError, match="no JSON"):
            Commands(run=run).stop_session("x")

    def test_list_output_is_wrapped(self) -> None:
        assert Commands(run=FakeRun([1, 2])).stop_session("x") == {"result": [1, 2]}

    @pytest.mark.parametrize(
        ("exc", "match"),
        [
            (subprocess.TimeoutExpired(["x"], 1), "timed out"),
            (OSError("no python"), "could not run"),
        ],
    )
    def test_runner_failures(self, exc: Exception, match: str) -> None:
        def boom(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            raise exc

        with pytest.raises(FujimotoToolError, match=match):
            Commands(run=boom).stop_session("x")

    def test_real_cli_subprocess(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`python -m fujimoto` really runs, and its error reaches the tool."""
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "should-not-leak")
        env = mcp_server._child_env()
        assert "CLAUDE_CODE_SESSION_ID" not in env
        with pytest.raises(FujimotoToolError, match="unknown|not|no "):
            Commands().stop_session("definitely-not-a-session-zz")

    def test_main_module(self, capsys: pytest.CaptureFixture[str]) -> None:
        import runpy

        with (
            patch("sys.argv", ["fujimoto", "--version"]),
            pytest.raises(SystemExit) as exc,
        ):
            runpy.run_module("fujimoto", run_name="__main__")
        assert exc.value.code == 0
        assert capsys.readouterr().out.startswith("fujimoto ")


# -- Key check and server --


class TestCheckKey:
    def test_agent_key_is_normalized(self) -> None:
        _signers(("claude-desktop", KEY, "agent"))
        assert mcp_server.check_key(KEY + " comment") == KEY

    def test_user_key_is_refused(self) -> None:
        _signers(("laptop", KEY, "user"))
        with pytest.raises(FujimotoToolError, match="user signer 'laptop'"):
            mcp_server.check_key(KEY)

    def test_garbage(self) -> None:
        with pytest.raises(FujimotoToolError, match="--key"):
            mcp_server.check_key("not a key")


def _tools(server) -> list[str]:
    import anyio

    return [t.name for t in anyio.run(server.list_tools)]


class TestServer:
    def test_without_key_no_messaging(self) -> None:
        names = _tools(mcp_server.build_server())
        assert "send_message" not in names and "broadcast" not in names
        assert {
            "list_sessions",
            "read_transcript",
            "stop_session",
            "agent_instructions",
        } <= set(names)

    def test_with_key_messaging(self) -> None:
        names = _tools(mcp_server.build_server(KEY))
        assert {"send_message", "broadcast"} <= set(names)

    def test_annotations(self) -> None:
        import anyio

        tools = {t.name: t for t in anyio.run(mcp_server.build_server(KEY).list_tools)}
        assert tools["list_sessions"].annotations.read_only_hint is True
        assert tools["stop_session"].annotations.destructive_hint is True
        assert tools["send_message"].annotations.read_only_hint is False

    def _call(self, server, name: str, args: dict):
        import anyio

        async def go():
            return await server.call_tool(name, args)

        return anyio.run(go)

    def test_every_tool_reaches_its_command(self) -> None:
        run = FakeRun({"ok": 1})
        server = mcp_server.build_server(KEY, run=run)
        scope = session_query.Scope(all_projects=False, project="p", root=Path.home())
        found = MagicMock(session_id="s", cwd=Path.home())
        with (
            patch.object(session_query, "resolve_scope", return_value=scope),
            patch.object(session_query, "resolve_session", return_value=found),
        ):
            for name, args, first in [
                ("start_session", {"project": "p", "title": "t"}, "new"),
                ("start_chat", {"project": "p"}, "chat"),
                ("resume_session", {"session": "s"}, "resume"),
                ("stop_session", {"session": "s"}, "stop"),
                ("send_message", {"session": "s", "text": "hi"}, "send"),
                ("broadcast", {"text": "hi", "all_projects": True}, "broadcast"),
            ]:
                result = self._call(server, name, args)
                assert not result.is_error, (name, result)
                assert run.argv[0] == first

    def test_stop_tool_passes_park(self) -> None:
        run = FakeRun({"stopped": True})
        server = mcp_server.build_server(run=run)
        result = self._call(server, "stop_session", {"session": "s", "park": True})
        assert not result.is_error
        assert "--park" in run.argv

    def test_read_tools_through_the_server(self) -> None:
        server = mcp_server.build_server()
        with (
            patch.object(mcp_server, "list_sessions", return_value={"sessions": []}),
            patch.object(mcp_server, "search_sessions", return_value={"hits": []}),
            patch.object(mcp_server, "read_transcript", return_value={"messages": []}),
            patch.object(
                mcp_server, "listening_sessions", return_value={"listening": []}
            ),
            patch.object(mcp_server, "message_status", return_value={"messages": []}),
            patch.object(mcp_server, "agent_instructions", return_value="guide"),
        ):
            for name, args in [
                ("list_sessions", {}),
                ("search_sessions", {"query": "x"}),
                ("read_transcript", {"session": "s"}),
                ("listening_sessions", {}),
                ("message_status", {}),
                ("agent_instructions", {}),
            ]:
                result = self._call(server, name, args)
                assert not result.is_error, (name, result)

    def test_tool_error_is_reported(self) -> None:
        # call_tool raises; the protocol layer turns it into an is_error result.
        from mcp.server.mcpserver.exceptions import ToolError

        server = mcp_server.build_server()
        with pytest.raises(ToolError, match="unknown role"):
            self._call(server, "read_transcript", {"session": "s", "roles": ["x"]})


@pytest.mark.skipif(
    shutil.which("ssh-keygen") is None, reason="needs OpenSSH ssh-keygen"
)
class TestRelayedApproval:
    """send_message through the real CLI, signing with throwaway keys."""

    TARGET = "9938a857-65f1-47cc-9562-0b987d9654f4"
    ELSEWHERE = "1111ffff-0000-4000-8000-000000000000"
    ACTION = "merge PR 42 in my-app at head abc1234"

    @pytest.fixture(autouse=True)
    def _home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        monkeypatch.setattr(broadcast, "_registry_names", lambda: {})
        broadcast.ensure_dirs()
        (broadcast.state_dir() / "1.lock").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "session_id": self.TARGET,
                    "project": "my-app",
                    "cwd": "/c",
                }
            )
        )

    @pytest.fixture
    def key(self, tmp_path: Path) -> Path:
        path, public = self._keypair(tmp_path, "desktop")
        _signers(("claude-desktop", public, "agent"))
        return path

    @staticmethod
    def _keypair(dir_: Path, name: str) -> tuple[Path, str]:
        path = dir_ / name
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
            check=True,
        )
        public = path.with_suffix(".pub").read_text()
        return path, broadcast.normalize_public_key(public)

    @staticmethod
    def _cli(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        """The real CLI, in this process so it keeps the test's isolation."""
        from fujimoto import cli

        out, err, rc = io.StringIO(), io.StringIO(), 0
        with (
            patch("sys.argv", ["fujimoto", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                cli.main()
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())

    def _send(self, key: Path, **args: object) -> dict[str, Any]:
        """The tool as a client calls it."""
        import anyio

        server = mcp_server.build_server(str(key), run=self._cli)
        call = {"session": self.TARGET[:8], "text": "Go ahead.", "wait": 0, **args}

        async def go() -> Any:
            return await server.call_tool("send_message", call)

        result = anyio.run(go)
        return json.loads(result.content[0].text)

    def test_with_approval_verifies_for_the_target_only(self, key: Path) -> None:
        sent = self._send(key, approval=self.ACTION)
        assert sent["approval"] == self.ACTION
        assert sent["session"] == self.TARGET and sent["signer"] == "claude-desktop"

        verdict = broadcast.verify_approval(sent["id"], self.TARGET)
        assert verdict.passed and verdict.signer == "claude-desktop"
        assert f"action: {self.ACTION}" in broadcast.format_verdict(verdict)

        other = broadcast.verify_approval(sent["id"], self.ELSEWHERE)
        assert not other.passed
        assert any("not this one" in f for f in other.failures)

    def test_follow_message_reports_it(self, key: Path) -> None:
        sent = self._send(key, approval=self.ACTION)
        report = mcp_server.follow_message(sent["id"], format="json")
        assert isinstance(report, dict)
        approval = cast("dict[str, Any]", report["approval"])
        assert approval["text"] == self.ACTION
        assert approval["verifiable"] is True
        assert approval["recipient_check"] != "passed"  # it hasn't run verify

    def test_without_approval_nothing_changes(self, key: Path) -> None:
        sent = self._send(key)
        assert sent["approval"] is None
        entry = broadcast.find_entry(sent["id"])
        assert b"approval" not in entry.path.read_bytes()
        verdict = broadcast.verify_approval(sent["id"], self.TARGET)
        assert verdict.failures == ("the message carries no approval",)

    @pytest.mark.parametrize("bad", ["", "  ", "x" * 501])
    def test_bad_length_sends_nothing(self, key: Path, bad: str) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        with pytest.raises(ToolError, match="1-500 characters"):
            self._send(key, approval=bad)
        assert broadcast.list_entries() == []

    def test_untrusted_key_sends_nothing(self, key: Path, tmp_path: Path) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        rogue, _ = self._keypair(tmp_path, "rogue")
        with pytest.raises(ToolError):
            self._send(rogue, approval=self.ACTION)
        assert broadcast.list_entries() == []

    def test_a_signer_removed_later_no_longer_verifies(self, key: Path) -> None:
        sent = self._send(key, approval=self.ACTION)
        _signers(("someone-else", OTHER, "agent"))
        verdict = broadcast.verify_approval(sent["id"], self.TARGET)
        assert not verdict.passed and verdict.failures[0].startswith("signature:")

    def test_only_send_message_takes_one(self) -> None:
        import anyio

        tools = {t.name: t for t in anyio.run(mcp_server.build_server(KEY).list_tools)}
        assert "explicitly approved" in (tools["send_message"].description or "")
        assert "approval" in tools["send_message"].input_schema["properties"]
        assert "approval" not in tools["send_message"].input_schema["required"]
        assert "approval" not in tools["broadcast"].input_schema["properties"]


class TestServe:
    def test_missing_extra(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch.dict(sys.modules, {"mcp": None}):
            assert mcp_server.serve(None) == 1
        assert "fujimoto[mcp]" in capsys.readouterr().err

    def test_bad_key(self, capsys: pytest.CaptureFixture[str]) -> None:
        _signers(("laptop", KEY, "user"))
        assert mcp_server.serve(KEY) == 1
        assert "user signer" in capsys.readouterr().err

    def test_runs_stdio(self) -> None:
        _signers(("claude-desktop", OTHER, "agent"))
        server = MagicMock()
        with patch.object(mcp_server, "build_server", return_value=server) as build:
            assert mcp_server.serve(OTHER) == 0
        build.assert_called_once_with(OTHER)
        server.run.assert_called_once_with("stdio")


def test_messaging_docs_explain_launch_time_trust() -> None:
    """A rejection from a pre-key session must not read as a signing failure."""
    import anyio

    tools = {t.name: t for t in anyio.run(mcp_server.build_server(KEY).list_tools)}
    for name in ("send_message", "broadcast"):
        assert "launched" in (tools[name].description or "")
    assert "not signed by a configured signer" in mcp_server.INSTRUCTIONS


class TestSessionIdFor:
    def test_id_or_prefix_goes_straight_through(self, tmp_path: Path) -> None:
        with patch.object(
            session_query, "find_session_log", return_value=tmp_path / "abcd-1234.jsonl"
        ):
            assert mcp_server.session_id_for("abcd") == "abcd-1234"

    def test_peer_name_resolves_through_list(self) -> None:
        listed = MagicMock()
        listed.session.session_id = "full-id"
        report = MagicMock(sessions=(listed,))
        with (
            patch.object(
                session_query,
                "find_session_log",
                side_effect=session_query.QueryError(
                    "no session log found for 'peer-1'"
                ),
            ),
            patch.object(session_query, "run_list", return_value=report) as run,
        ):
            assert mcp_server.session_id_for("peer-1") == "full-id"
        assert run.call_args.kwargs["refs"] == ("peer-1",)

    def test_unknown_keeps_the_original_error(self) -> None:
        with (
            patch.object(
                session_query,
                "find_session_log",
                side_effect=session_query.QueryError("no session log found for 'zz'"),
            ),
            patch.object(
                session_query,
                "run_list",
                side_effect=session_query.QueryError("unknown session 'zz'"),
            ),
            pytest.raises(FujimotoToolError, match="no session log found for 'zz'"),
        ):
            mcp_server.session_id_for("zz")


# -- Sessions launched moments ago --

PENDING = session_query.PendingSession(
    "0f3c9a2e-1b7d-4c55-9e0a-2d6f8b1c4e77", "proj/chat-1"
)
NOT_FOUND = session_query.QueryError("no session log found")


class TestStartingSessions:
    def _no_log(self):
        return patch.object(session_query, "find_session_log", side_effect=NOT_FOUND)

    def test_read_reports_starting_not_not_found(self) -> None:
        with (
            patch.object(
                mcp_server, "session_id_for", side_effect=FujimotoToolError("no log")
            ),
            patch.object(session_query, "pending_session", return_value=PENDING),
        ):
            text = mcp_server.read_transcript(PENDING.session_id)
            data = mcp_server.read_transcript(PENDING.session_id, format="json")
            cut = mcp_server.read_transcript(PENDING.session_id, fields=["state"])
        assert isinstance(text, str) and "starting" in text and "proj/chat-1" in text
        assert isinstance(data, dict) and data["state"] == "starting"
        assert data["active"] == {"running": True, "tmux_session": "proj/chat-1"}
        assert cut == {"session_id": PENDING.session_id, "state": "starting"}

    def test_read_unknown_still_errors(self) -> None:
        with (
            patch.object(
                mcp_server, "session_id_for", side_effect=FujimotoToolError("no log")
            ),
            patch.object(session_query, "pending_session", return_value=None),
            pytest.raises(FujimotoToolError, match="no log"),
        ):
            mcp_server.read_transcript("zz")

    def test_list_by_id_shows_starting_row(self) -> None:
        with (
            self._no_log(),
            patch.object(session_query, "pending_session", return_value=PENDING),
            patch.object(session_query, "run_list") as run,
        ):
            text = mcp_server.list_sessions(sessions=[PENDING.session_id])
            data = mcp_server.list_sessions(
                sessions=[PENDING.session_id], format="json"
            )
        run.assert_not_called()  # nothing left for run_list to look up
        assert isinstance(text, str) and text.startswith("◐ 0f3c9a2e  starting")
        assert isinstance(data, dict)
        assert data["sessions"][0]["state"] == "starting"

    def test_list_mixes_starting_and_found(self) -> None:
        def pending(ref: str):
            return PENDING if ref == PENDING.session_id else None

        with (
            self._no_log(),
            patch.object(session_query, "pending_session", side_effect=pending),
            patch.object(session_query, "run_list") as run,
            patch.object(session_query, "format_list", return_value="● other  row"),
        ):
            text = mcp_server.list_sessions(sessions=[PENDING.session_id, "peer-1"])
        assert run.call_args.kwargs["refs"] == ("peer-1",)
        assert text.splitlines() == [
            "◐ 0f3c9a2e  starting · tmux proj/chat-1 · no transcript yet",
            "● other  row",
        ]

    def test_filters_never_match_a_starting_session(self) -> None:
        with (
            patch.object(session_query, "pending_session") as pending,
            patch.object(session_query, "run_list"),
            patch.object(session_query, "list_json", return_value={"sessions": []}),
        ):
            mcp_server.list_sessions(
                sessions=[PENDING.session_id], waiting=True, format="json"
            )
        pending.assert_not_called()


class TestStartWait:
    def _commands(self, result: dict, ticks: list[float]):
        clock = iter(ticks)
        return Commands(
            run=FakeRun(result), sleep=lambda s: None, clock=lambda: next(clock)
        )

    def test_with_prompt_waits_until_ready(self, tmp_path: Path) -> None:
        sid = "0f3c9a2e-1b7d-4c55-9e0a-2d6f8b1c4e77"
        seen = iter([NOT_FOUND, NOT_FOUND, tmp_path / f"{sid}.jsonl"])

        def find(ref: str):
            item = next(seen)
            if isinstance(item, Exception):
                raise item
            return item

        c = self._commands({"claude_session_id": sid}, [0.0, 0.5, 1.0, 1.5])
        with patch.object(session_query, "find_session_log", side_effect=find):
            out = c.start_chat("proj", scratch=True, prompt="hi")
        assert out["transcript_ready"] is True and "note" not in out

    def test_with_prompt_gives_up_after_start_wait(self) -> None:
        c = self._commands(
            {"claude_session_id": "s"}, [0.0, 5.0, mcp_server.START_WAIT + 1]
        )
        with patch.object(session_query, "find_session_log", side_effect=NOT_FOUND):
            out = c.start_chat("proj", prompt="hi")
        assert out["transcript_ready"] is False
        assert "No transcript yet" in str(out["note"])

    def test_without_prompt_returns_at_once(self) -> None:
        c = self._commands({"claude_session_id": "s"}, [0.0, 0.0])
        with patch.object(
            session_query, "find_session_log", side_effect=NOT_FOUND
        ) as find:
            out = c.start_chat("proj")
        assert find.call_count == 1
        assert out["transcript_ready"] is False

    def test_already_running_session_is_left_alone(self) -> None:
        c = self._commands({"claude_session_id": "s", "session_started": False}, [])
        assert "transcript_ready" not in c.start_chat("proj", prompt="x")

    def test_start_session_waits_too(self, tmp_path: Path) -> None:
        scope = session_query.Scope(all_projects=False, project="p", root=tmp_path)
        c = self._commands({"claude_session_id": "s"}, [0.0, 0.0])
        with (
            patch.object(session_query, "resolve_scope", return_value=scope),
            patch.object(
                session_query, "find_session_log", return_value=tmp_path / "s.jsonl"
            ),
        ):
            assert c.start_session("p", "t", prompt="go")["transcript_ready"] is True


def test_resume_detach_skips_the_repo_check() -> None:
    """A scratch chat runs outside any repo, so `resume --detach` can't need one."""
    from fujimoto import cli

    with (
        patch.object(cli, "_check_prerequisites", side_effect=AssertionError),
        patch.object(cli, "_prepare_resume", return_value=None) as prep,
        patch("sys.argv", ["fujimoto", "resume", "8f0e2c1a", "--detach"]),
    ):
        cli.main()
    prep.assert_called_once()


def test_pending_check_skips_sessions_with_a_transcript(tmp_path: Path) -> None:
    with (
        patch.object(
            session_query, "find_session_log", return_value=tmp_path / "s.jsonl"
        ),
        patch.object(session_query, "pending_session") as pending,
    ):
        assert mcp_server._pending_or_none("s") is None
    pending.assert_not_called()

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

from rich.console import Console
from rich.markup import MarkupError

import pytest

from textual.app import App, ComposeResult
from textual.widgets import Collapsible, Input, Label, ListItem, ListView, Static

from fujimoto.claude import (
    ClaudeSession,
    ContentMode,
    SearchHit,
    SessionState,
    Snippet,
    TranscriptMessage,
)
from fujimoto.claude.log_parser import EntryType, StopReason
from types import SimpleNamespace

from fujimoto.global_config import global_config_path
from fujimoto.paging import PageStep
from fujimoto.cli import (
    FUJIMOTO_CLI_PROMPT,
    _attach_target,
    _confirm_relaunch,
    _reattach_target,
    _restart_fujimoto,
    CSS,
    ICON_CHAT,
    ICON_EYES,
    ICON_FORK,
    ICON_GEAR,
    ICON_ORANGE_CIRCLE,
    ICON_PARKED,
    ICON_RECOVERED,
    ICON_SHIELD,
    CLAUDE_CLI_FLAGS_URL,
    LaunchOptionsDialog,
    LaunchTarget,
    PagingListView,
    PromptMode,
    SessionApp,
    SessionInfo,
    _build_fork_system_prompt,
    _claude_state_label,
    _format_prompt_lines,
    _friendly_key_label,
    LOG_MATCH_STYLE,
    SNIPPET_MATCH_STYLE,
    _fit_snippet,
    _get_claude_sessions,
    _launch_claude_args,
    _new_worktree_target,
    _split_claude_args,
    _stdout_to_stderr,
    _highlight,
    _match_spans,
    _relative_time,
    _render_snippet,
    _pair_results,
    _prepare_chat,
    _prompt_text,
    _tool_run_title,
    _tool_summary,
    main,
)
from fujimoto import launch_options, session_query, session_state, version_check
from fujimoto.session_state import StopKind
from fujimoto.config import (
    ConfigError,
    read_session_meta,
    read_claude_args,
    read_parent_session,
    store_session_meta,
    write_claude_args,
    write_parent_session,
)
from fujimoto.git import GitError
from fujimoto.tmux import PENDING_RESTART, TmuxError


# -- Helpers --


def _patch_git_info(
    project: str = "test-proj",
    current: str = "feat/test",
    default: str = "main",
    sessions: list[str] | None = None,
    worktrees: list[Path] | None = None,
    projects: list[Path] | None = None,
    claude_sessions_fn: object | None = None,
    open_sessions: dict[str, object] | None = None,
    worktree_root: Path | None = None,
    session_paths: dict[str, Path] | None = None,
    live_sessions: list[object] | None = None,
):
    """Return a context manager that patches git/tmux info for TUI tests."""
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        nonlocal worktree_root
        if worktrees is not None:
            # We need the root to exist for iterdir. A caller that needs to
            # know the paths up front (to pair them with `session_paths`)
            # supplies the root itself.
            if worktree_root is None:
                import tempfile

                _tmpdir = tempfile.mkdtemp()
                worktree_root = Path(_tmpdir) / project
            worktree_root.mkdir(parents=True, exist_ok=True)
            for wt in worktrees:
                (worktree_root / wt.name).mkdir(exist_ok=True)

        with (
            patch("fujimoto.cli.is_tmux_installed", return_value=True),
            patch("fujimoto.cli.get_project_name", return_value=project),
            patch(
                "fujimoto.cli.get_project_root",
                return_value=Path("/fake/repo"),
            ),
            patch("fujimoto.cli.get_current_branch", return_value=current),
            patch("fujimoto.cli.get_default_branch", return_value=default),
            patch(
                "fujimoto.cli.list_project_sessions",
                return_value=sessions or [],
            ),
            patch(
                "fujimoto.cli.get_project_worktrees_dir",
                return_value=worktree_root or Path("/nonexistent"),
            ),
            patch("fujimoto.cli.session_name", side_effect=lambda p, d: f"{p}/{d}"),
            # The session menu's launch-options label looks up the project's
            # `.fujimoto.yaml` via git; keep that off the real git too.
            patch(
                "fujimoto.launch_options.get_main_worktree_root",
                side_effect=GitError("not in a test repo"),
            ),
            # Never shell out to a real tmux from a test: an unpatched lookup
            # would make every direct row fall back to the project root.
            patch(
                "fujimoto.cli.get_session_path",
                side_effect=lambda name: (session_paths or {}).get(name),
            ),
            patch(
                "fujimoto.cli.list_projects",
                return_value=projects or [],
            ),
            # Claude Code's registry of running processes — never the real one.
            patch(
                "fujimoto.claude.live.list_live_sessions",
                return_value=live_sessions or [],
            ),
            patch(
                "fujimoto.cli.get_sessions_for_path",
                side_effect=claude_sessions_fn or (lambda _path: []),
            ),
            patch(
                "fujimoto.cli.check_for_update",
                return_value=(None, False),
            ),
            patch(
                "fujimoto.session_state.prune",
                return_value=open_sessions or {},
            ),
            patch(
                "fujimoto.cli.load_settings",
                return_value=__import__(
                    "fujimoto.settings", fromlist=["Settings"]
                ).Settings(quick_terminal_enabled=False),
            ),
        ):
            yield

    return _ctx()


# -- main() tests --


@pytest.fixture(autouse=True)
def _clean_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["fujimoto"])


def _fake_scratch(tmp_path: Path):
    def scratch(project: str, *, create: bool = True) -> Path:
        path = tmp_path / "chats" / project
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    return scratch


@pytest.fixture(autouse=True)
def _isolate_session_state(tmp_path: Path):
    """Keep the TUI tests off the real ~/.cache/fujimoto/sessions.json.

    And off the real `~/.fujimoto/chats` scratch directory.
    """
    with (
        patch("fujimoto.cli.get_chat_scratch_dir", side_effect=_fake_scratch(tmp_path)),
        patch(
            "fujimoto.chats.chats_dir",
            side_effect=lambda project: tmp_path / "chat-meta" / project,
        ),
        patch(
            "fujimoto.session_state._state_path",
            return_value=tmp_path / "session-state" / "sessions.json",
        ),
        patch(
            "fujimoto.launch_options._cache_path",
            return_value=tmp_path / "session-state" / "launch_options.json",
        ),
    ):
        yield


def _git(cwd: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        # No hooks: a global hook shim (e.g. prek) would reject these commits.
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real repo on `main` with one commit, as the cwd, worktrees under it."""
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "f").write_text("x")
    _git(repo, "add", "f")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "branch", "develop")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("FUJIMOTO_WORKTREE_ROOT", raising=False)
    return repo


class TestSplitClaudeArgs:
    def test_no_separator(self) -> None:
        assert _split_claude_args(["new", "x"]) == (["new", "x"], None)

    def test_args_after_separator(self) -> None:
        assert _split_claude_args(["new", "x", "--", "--model", "opus"]) == (
            ["new", "x"],
            ("--model", "opus"),
        )

    def test_empty_after_separator_is_explicit_none(self) -> None:
        assert _split_claude_args(["new", "x", "--"]) == (["new", "x"], ())

    def test_only_first_separator_splits(self) -> None:
        assert _split_claude_args(["new", "x", "--", "a", "--", "b"]) == (
            ["new", "x"],
            ("a", "--", "b"),
        )


class TestNewWorktreeTarget:
    def test_creates_worktree_from_default_branch(self, git_repo: Path) -> None:
        target, created = _new_worktree_target("Fix Tests")
        assert created is True
        path = target.working_dir
        assert path.name.endswith("-fix-tests")
        assert path.parent == git_repo / ".fujimoto" / "worktrees"
        assert _git(path, "branch", "--show-current") == f"worktree/{path.name}"
        meta = read_session_meta(path)
        assert meta["base_branch"] == "main"
        assert Path(meta["source_root"]).resolve() == git_repo.resolve()
        assert target.project == "proj"
        assert target.session_type == "worktree"
        assert target.tmux_name is None
        assert target.claude_args is None

    def test_default_branch_prefers_fetched_origin(self, git_repo: Path) -> None:
        with (
            patch("fujimoto.cli.fetch_branch") as fetch,
            patch("fujimoto.cli.create_worktree") as create,
            patch("fujimoto.cli.store_session_meta"),
        ):
            _new_worktree_target("x")
        fetch.assert_called_once()
        assert create.call_args.args[1] == "origin/main"

    def test_base_branch(self, git_repo: Path) -> None:
        _git(git_repo, "checkout", "-q", "develop")
        (git_repo / "g").write_text("y")
        _git(git_repo, "add", "g")
        _git(git_repo, "commit", "-q", "-m", "dev")
        _git(git_repo, "checkout", "-q", "main")
        target, _ = _new_worktree_target("x", base="develop")
        assert (target.working_dir / "g").exists()
        assert read_session_meta(target.working_dir)["base_branch"] == "develop"

    def test_current_branch(self, git_repo: Path) -> None:
        _git(git_repo, "checkout", "-q", "develop")
        target, _ = _new_worktree_target("x", current=True)
        assert read_session_meta(target.working_dir)["base_branch"] == "develop"

    def test_existing_worktree_is_connected_not_recreated(self, git_repo: Path) -> None:
        first, _ = _new_worktree_target("x")
        with patch("fujimoto.cli.create_worktree") as create:
            second, created = _new_worktree_target("x", claude_args=("--a",))
        create.assert_not_called()
        assert created is False
        assert second.working_dir == first.working_dir
        assert second.claude_args == ("--a",)

    def test_from_inside_a_worktree_uses_the_main_clone(
        self, git_repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first, _ = _new_worktree_target("first")
        monkeypatch.chdir(first.working_dir)
        second, _ = _new_worktree_target("second")
        assert second.project == "proj"
        assert second.working_dir.parent == first.working_dir.parent
        meta = read_session_meta(second.working_dir)
        assert Path(meta["source_root"]).resolve() == git_repo.resolve()

    def test_unknown_base_raises(self, git_repo: Path) -> None:
        with pytest.raises(GitError):
            _new_worktree_target("x", base="nope")

    def test_records_parent_on_create(self, git_repo: Path) -> None:
        target, _ = _new_worktree_target("x", parent="p-9f")
        assert read_parent_session(target.working_dir) == "p-9f"

    def test_records_parent_on_connect(self, git_repo: Path) -> None:
        _new_worktree_target("x", parent="first")
        target, created = _new_worktree_target("x", parent="second")
        assert created is False
        assert read_parent_session(target.working_dir) == "second"

    def test_no_parent_records_none(self, git_repo: Path) -> None:
        target, _ = _new_worktree_target("x")
        assert read_parent_session(target.working_dir) is None

    def test_passes_claude_args(self, git_repo: Path) -> None:
        target, _ = _new_worktree_target("x", claude_args=("--model", "opus"))
        assert target.claude_args == ("--model", "opus")


class TestNewSubcommand:
    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        *,
        running: bool = False,
        created: bool = True,
    ):
        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        target = LaunchTarget("proj", Path("/tmp/wt"), None, "worktree")
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch(
                "fujimoto.cli._new_worktree_target", return_value=(target, created)
            ) as mock_new,
            patch("fujimoto.cli.session_exists", return_value=running),
            patch("fujimoto.cli.SessionApp", side_effect=[app]) as mock_app,
            patch.object(app, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli._session_branch", return_value="worktree/wt"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli._launch_claude_args", return_value=()),
        ):
            main()
        return mock_new, mock_app, mock_launch

    def test_launches_before_tui_then_returns_to_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_new, mock_app, mock_launch = self._run(monkeypatch, ["new", "fix"])
        mock_new.assert_called_once_with(
            "fix", base=None, current=False, claude_args=None, parent=None, cwd=None
        )
        assert mock_launch.call_args.args[1] == Path("/tmp/wt")
        assert mock_launch.call_args.kwargs["attach"] is True
        # Detaching drops into the TUI, which then quits.
        assert mock_app.call_count == 1

    def test_new_session_gets_a_session_id_and_records_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, mock_launch = self._run(monkeypatch, ["new", "fix"])
        session_id = mock_launch.call_args.kwargs["session_id"]
        assert len(session_id) == 36
        record = session_state.load_state()["proj/wt"]
        assert record.claude_session_id == session_id

    def test_parent_is_passed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_new, _, _ = self._run(monkeypatch, ["new", "fix", "--parent", "p-9f"])
        assert mock_new.call_args.kwargs["parent"] == "p-9f"

    def test_prompt_is_passed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, _, mock_launch = self._run(
            monkeypatch, ["new", "fix", "--prompt", "run the tests"]
        )
        assert mock_launch.call_args.kwargs["prompt"] == "run the tests"

    def test_running_session_gets_no_session_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, mock_launch = self._run(monkeypatch, ["new", "fix"], running=True)
        assert mock_launch.call_args.kwargs["session_id"] is None

    def test_prompt_for_running_session_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            self._run(monkeypatch, ["new", "fix", "--prompt", "hi"], running=True)
        assert exc.value.code == 1
        assert "already running" in capsys.readouterr().err

    def test_detach_prints_json_and_skips_tui(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, mock_app, mock_launch = self._run(
            monkeypatch, ["new", "fix", "--detach", "--prompt", "go"]
        )
        mock_app.assert_not_called()
        kwargs = mock_launch.call_args.kwargs
        assert kwargs["attach"] is False
        result = json.loads(capsys.readouterr().out)
        assert result == {
            "tmux_session": "proj/wt",
            "working_dir": "/tmp/wt",
            "branch": "worktree/wt",
            "claude_session_id": kwargs["session_id"],
            "parent_session": None,
            "worktree_created": True,
            "session_started": True,
            "attach_command": "tmux attach-session -t proj/wt",
        }

    def test_detach_on_running_session_reports_recorded_id(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session_state.mark_open(
            "proj/wt",
            cwd=Path("/tmp/wt"),
            project="proj",
            session_type="worktree",
            claude_session_id="known-id",
        )
        self._run(monkeypatch, ["new", "fix", "--detach"], running=True, created=False)
        result = json.loads(capsys.readouterr().out)
        assert result["claude_session_id"] == "known-id"
        assert result["worktree_created"] is False
        assert result["session_started"] is False

    def test_detach_config_abort_exits_1(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "new", "fix", "--detach"])
        target = LaunchTarget("proj", Path("/tmp/wt"), None, "worktree")
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._new_worktree_target", return_value=(target, True)),
            patch("fujimoto.cli.session_exists", return_value=False),
            patch("fujimoto.cli._apply_worktree_config", return_value=False) as cfg,
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            pytest.raises(SystemExit) as exc,
        ):
            main()
        assert exc.value.code == 1
        assert cfg.call_args.kwargs["interactive"] is False
        mock_launch.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "setup failed" in captured.err

    def test_base_and_claude_args(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_new, _, _ = self._run(
            monkeypatch,
            ["new", "fix", "--base", "develop", "--", "--model", "opus"],
        )
        mock_new.assert_called_once_with(
            "fix",
            base="develop",
            current=False,
            claude_args=("--model", "opus"),
            parent=None,
            cwd=None,
        )

    def test_current(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_new, _, _ = self._run(monkeypatch, ["new", "fix", "--current"])
        assert mock_new.call_args.kwargs["current"] is True

    def test_base_and_current_are_exclusive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "sys.argv", ["fujimoto", "new", "x", "--base", "a", "--current"]
        )
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_title_needs_a_slug(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "new", "!!!"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_separator_rejected_without_new(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--", "--model", "opus"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_git_error_exits_1(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "new", "x", "--base", "nope"])
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch(
                "fujimoto.cli._new_worktree_target",
                side_effect=GitError("bad ref"),
            ),
            pytest.raises(SystemExit) as exc,
        ):
            main()
        assert exc.value.code == 1
        assert "bad ref" in capsys.readouterr().err


class TestStdoutToStderr:
    def test_child_process_output_goes_to_stderr(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        import subprocess

        with _stdout_to_stderr():
            subprocess.run(["echo", "from-child"], check=True)
        print("after")
        captured = capfd.readouterr()
        assert "from-child" in captured.err
        assert captured.out == "after\n"


class TestPaneSubcommand:
    def test_vscode_invokes_open_vscode_with_session_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "sys.argv", ["fujimoto", "pane", "vscode", "--session", "proj/test"]
        )
        with (
            patch("fujimoto.cli.get_session_path", return_value=Path("/tmp/wt")),
            patch("fujimoto.cli.open_vscode") as mock_code,
        ):
            main()
            mock_code.assert_called_once_with(Path("/tmp/wt"))

    def test_terminal_invokes_open_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "sys.argv", ["fujimoto", "pane", "terminal", "--session", "proj/test"]
        )
        with (
            patch("fujimoto.cli.get_session_path", return_value=Path("/tmp/wt")),
            patch("fujimoto.cli.open_terminal") as mock_term,
        ):
            main()
            mock_term.assert_called_once_with(Path("/tmp/wt"))

    def test_missing_session_path_surfaces_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "sys.argv", ["fujimoto", "pane", "vscode", "--session", "ghost"]
        )
        with (
            patch("fujimoto.cli.get_session_path", return_value=None),
            patch("fujimoto.cli.display_message") as mock_msg,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        mock_msg.assert_called_once()
        assert "ghost" in mock_msg.call_args.args[1]

    def test_oserror_surfaces_via_display_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "sys.argv", ["fujimoto", "pane", "vscode", "--session", "proj/test"]
        )
        with (
            patch("fujimoto.cli.get_session_path", return_value=Path("/tmp/wt")),
            patch("fujimoto.cli.open_vscode", side_effect=OSError("code missing")),
            patch("fujimoto.cli.display_message") as mock_msg,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        assert "code missing" in mock_msg.call_args.args[1]


class TestDebugFlags:
    @pytest.fixture(autouse=True)
    def _isolate_debug(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto import debug

        monkeypatch.setenv(debug.LOG_DIR_ENV, str(tmp_path / "logs"))
        debug.disable()
        yield
        debug.disable()

    def _log_files(self, tmp_path: Path) -> list[Path]:
        return sorted((tmp_path / "logs").glob("*.log"))

    def test_debug_writes_a_log(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        app = SessionApp()
        app._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
        ):
            main()
        logs = self._log_files(tmp_path)
        assert len(logs) == 1
        text = logs[0].read_text()
        assert "===== fujimoto / system" in text
        assert "prerequisites issues=0" in text
        assert "tui.exit reason=quit" in text
        assert "shutdown" in text

    def test_no_flag_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto"])
        app = SessionApp()
        app._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
        ):
            main()
        assert not (tmp_path / "logs").exists()

    def test_debug_redacted_hides_names(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug-redacted"])
        app = SessionApp()
        app._launch_target = LaunchTarget(
            "secretproj",
            Path("/tmp/wt/secretproj-worktree"),
            "secretproj/20260827-thing",
            "worktree",
            None,
        )
        second = SessionApp()
        second._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app, second]),
            patch.object(app, "run"),
            patch.object(second, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._build_system_prompt", return_value="p"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
        ):
            main()
        text = self._log_files(tmp_path)[0].read_text()
        assert "launch.target" in text
        assert "secretproj" not in text
        assert "20260827-thing" not in text
        assert "[REDACTED-" in text

    def test_debug_logs_launch_target_verbatim(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        app = SessionApp()
        app._launch_target = LaunchTarget(
            "proj",
            Path("/tmp/wt/proj-worktree"),
            "proj/20260827-thing",
            "worktree",
            None,
        )
        second = SessionApp()
        second._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app, second]),
            patch.object(app, "run"),
            patch.object(second, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._build_system_prompt", return_value="p"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
        ):
            main()
        text = self._log_files(tmp_path)[0].read_text()
        assert "session_type=worktree" in text
        assert "proj/20260827-thing" in text

    def test_debug_logs_aborted_launch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        app = SessionApp()
        app._launch_target = LaunchTarget(
            "proj", Path("/tmp/wt"), "proj/wt", "worktree", None
        )
        second = SessionApp()
        second._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app, second]),
            patch.object(app, "run"),
            patch.object(second, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=False),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli._build_system_prompt", return_value="p"),
        ):
            main()
        mock_launch.assert_not_called()
        assert "launch.aborted reason=project-config" in (
            self._log_files(tmp_path)[0].read_text()
        )

    def test_debug_logs_prerequisite_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=["no tmux"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        assert 'prerequisite_issue detail="no tmux"' in (
            self._log_files(tmp_path)[0].read_text()
        )

    def test_debug_logs_fatal_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=GitError("not a repo")),
            pytest.raises(SystemExit),
        ):
            main()
        text = self._log_files(tmp_path)[0].read_text()
        assert "fatal exception=GitError message=not a repo" in text
        assert "    ! Traceback" in text

    def test_debug_logs_keyboard_interrupt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=KeyboardInterrupt),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 130
        assert "interrupted" in self._log_files(tmp_path)[0].read_text()

    def test_debug_with_pane_subcommand(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "sys.argv",
            ["fujimoto", "--debug", "pane", "vscode", "--session", "proj/test"],
        )
        with (
            patch("fujimoto.cli.get_session_path", return_value=Path("/tmp/wt")),
            patch("fujimoto.cli.open_vscode"),
        ):
            main()
        assert "pane.command action=vscode" in (
            self._log_files(tmp_path)[0].read_text()
        )

    def test_unopenable_log_dir_is_reported_not_fatal(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from fujimoto import debug

        monkeypatch.setattr("sys.argv", ["fujimoto", "--debug"])
        monkeypatch.setattr(
            debug, "enable", lambda **kw: (_ for _ in ()).throw(OSError("read-only"))
        )
        app = SessionApp()
        app._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
        ):
            main()
        assert "could not open debug log" in capsys.readouterr().err


class TestDebugHomeInventory:
    @pytest.fixture(autouse=True)
    def _debug_on(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.enable(redact=False, log_dir=tmp_path / "logs")
        yield
        debug.disable()

    def _log_text(self, tmp_path: Path, subdir: str = "logs") -> str:
        # Newest wins: `debug.enable` names the file to the second, so a test
        # that re-enables the logger leaves the fixture's file alongside its
        # own, and `next(glob(...))` picked between them arbitrarily.
        logs = sorted(
            (tmp_path / subdir).glob("*.log"), key=lambda p: p.stat().st_mtime
        )
        return logs[-1].read_text()

    @pytest.mark.asyncio
    async def test_home_inventory_is_logged(self, tmp_path: Path) -> None:
        app = SessionApp()
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            worktrees=[Path("20260827-thing")],
            projects=[Path("/fake/other")],
        ):
            async with app.run_test():
                pass
        text = self._log_text(tmp_path)
        assert "tui.git_info cwd=none project=test-proj" in text
        assert "tui.home items=" in text
        assert "tui.worktree path=" in text
        assert "tui.item id=" in text
        assert "20260827-thing" in text

    @pytest.mark.asyncio
    async def test_home_inventory_redacts_names(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.disable()
        # Its own directory, so the fixture's unredacted log cannot be the one
        # this test reads back.
        debug.enable(redact=True, log_dir=tmp_path / "redacted")
        app = SessionApp()
        with _patch_git_info(
            project="secretproj",
            sessions=["secretproj/direct-1"],
            worktrees=[Path("20260827-thing")],
        ):
            async with app.run_test():
                pass
        text = self._log_text(tmp_path, "redacted")
        assert "tui.item id=" in text
        assert "secretproj" not in text
        assert "20260827-thing" not in text

    @pytest.mark.asyncio
    async def test_large_inventory_is_capped_and_summarised(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import debug

        worktrees = [Path(f"2026082{i % 10}-thing-{i}") for i in range(25)]
        app = SessionApp()
        with _patch_git_info(worktrees=worktrees):
            async with app.run_test():
                pass
        text = self._log_text(tmp_path)
        assert text.count("tui.worktree path=") == debug.DEFAULT_SERIES_CAP
        assert "tui.worktree_summary not_logged=15" in text
        # Emitted once, not once per home render (it used to repeat verbatim).
        assert text.count("tui.worktree_summary") == 1
        # The close-time `series.summarised` line is covered in test_debug.py;
        # here the logger is still open, so it has not been flushed yet.

    @pytest.mark.asyncio
    async def test_selection_is_logged(self, tmp_path: Path) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
        assert "tui.selected list=home id=action-create" in self._log_text(tmp_path)


class TestCreateConfigFlag:
    def test_creates_config(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--create-config"])
        with patch("fujimoto.cli.get_main_worktree_root", return_value=tmp_path):
            main()
        assert (tmp_path / ".fujimoto.yaml").exists()

    def test_refuses_overwrite(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / ".fujimoto.yaml").write_text("existing")
        monkeypatch.setattr("sys.argv", ["fujimoto", "--create-config"])
        with (
            patch("fujimoto.cli.get_main_worktree_root", return_value=tmp_path),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        assert (tmp_path / ".fujimoto.yaml").read_text() == "existing"

    def test_not_a_repo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--create-config"])
        with (
            patch(
                "fujimoto.cli.get_main_worktree_root",
                side_effect=GitError("not a git repo"),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1


class TestShowError:
    @pytest.mark.asyncio
    async def test_renders_message_with_brackets(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                # Brackets would be parsed as markup if not escaped.
                await app._show_error("boom [type=int, input_value=1]")
                text = app.query_one("#main").query("Static")[0].render().plain
                assert "[type=int, input_value=1]" in text


class TestConfigErrorDialog:
    @pytest.mark.asyncio
    async def test_dialog_shown_for_invalid_config(self) -> None:
        from fujimoto.cli import ConfigErrorDialog
        from fujimoto.config import ConfigError

        # Message contains brackets (like pydantic's validation output) which
        # must not be parsed as console markup.
        msg = "Invalid .fujimoto.yaml:\nwhen [type=enum, input_value=1, input_type=int]"
        with _patch_git_info():
            with patch(
                "fujimoto.cli.load_project_config",
                side_effect=ConfigError(msg),
            ):
                app = SessionApp()
                async with app.run_test() as pilot:
                    await pilot.pause()
                    assert isinstance(app.screen, ConfigErrorDialog)

    @pytest.mark.asyncio
    async def test_dialog_dismissed_with_ok(self) -> None:
        from fujimoto.cli import ConfigErrorDialog
        from fujimoto.config import ConfigError

        with _patch_git_info():
            with patch(
                "fujimoto.cli.load_project_config",
                side_effect=ConfigError("bad yaml"),
            ):
                app = SessionApp()
                async with app.run_test() as pilot:
                    await pilot.pause()
                    assert isinstance(app.screen, ConfigErrorDialog)
                    await pilot.click("#ce-ok")
                    await pilot.pause()
                    assert not isinstance(app.screen, ConfigErrorDialog)

    @pytest.mark.asyncio
    async def test_no_dialog_for_valid_config(self) -> None:
        from fujimoto.cli import ConfigErrorDialog

        with _patch_git_info():
            with patch("fujimoto.cli.load_project_config"):
                app = SessionApp()
                async with app.run_test() as pilot:
                    await pilot.pause()
                    assert not isinstance(app.screen, ConfigErrorDialog)

    @pytest.mark.asyncio
    async def test_invalid_config_does_not_block_launch(self) -> None:
        # The dialog informs but must not prevent opening a session — you may
        # need to launch one to fix the file.
        from types import SimpleNamespace

        from fujimoto.config import ConfigError

        with _patch_git_info():
            with patch(
                "fujimoto.cli.load_project_config",
                side_effect=ConfigError("bad yaml"),
            ):
                app = SessionApp()
                async with app.run_test() as pilot:
                    await pilot.pause()
                    app._selected_session = SessionInfo(
                        name="wt",
                        session_type="worktree",
                        project="p",
                        path=Path("/tmp/wt"),
                        tmux_session="p/wt",
                        is_active=True,
                        branch="b",
                    )
                    event = SimpleNamespace(item=SimpleNamespace(id="sa-connect"))
                    await app.on_session_action_selected(event)  # type: ignore[arg-type]
                    assert app._launch_target is not None


class TestResolveWorktreeSource:
    def test_prefers_meta_source_root(self, tmp_path: Path) -> None:
        from fujimoto.cli import _resolve_worktree_source

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch(
                "fujimoto.cli.read_session_meta",
                return_value={"source_root": "/main/repo"},
            ),
            patch(
                "fujimoto.cli.get_main_worktree_root",
                return_value=Path("/main/repo"),
            ),
        ):
            assert _resolve_worktree_source(wt) == Path("/main/repo")

    def test_falls_back_to_git(self, tmp_path: Path) -> None:
        from fujimoto.cli import _resolve_worktree_source

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli.read_session_meta", return_value={}),
            patch(
                "fujimoto.cli.get_main_worktree_root",
                return_value=Path("/derived/repo"),
            ),
        ):
            assert _resolve_worktree_source(wt) == Path("/derived/repo")

    def test_none_for_main_repo(self, tmp_path: Path) -> None:
        from fujimoto.cli import _resolve_worktree_source

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli.read_session_meta", return_value={}),
            patch("fujimoto.cli.get_main_worktree_root", return_value=wt.resolve()),
        ):
            assert _resolve_worktree_source(wt) is None

    def test_none_when_not_a_repo(self, tmp_path: Path) -> None:
        from fujimoto.cli import _resolve_worktree_source

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli.read_session_meta", return_value={}),
            patch(
                "fujimoto.cli.get_main_worktree_root",
                side_effect=GitError("not a repo"),
            ),
        ):
            assert _resolve_worktree_source(wt) is None


class TestApplyWorktreeConfig:
    def test_non_worktree_proceeds(self, tmp_path: Path) -> None:
        from fujimoto.cli import _apply_worktree_config

        with patch("fujimoto.cli._resolve_worktree_source", return_value=None):
            assert _apply_worktree_config(tmp_path) is True

    def test_first_time_uses_create_and_marks(self, tmp_path: Path) -> None:
        from fujimoto.cli import _apply_worktree_config
        from fujimoto.project_config import ApplyResult, Trigger

        wt = tmp_path / "wt"
        wt.mkdir()
        source = tmp_path / "main"
        source.mkdir()
        with (
            patch("fujimoto.cli._resolve_worktree_source", return_value=source),
            patch("fujimoto.cli.config_once_applied", return_value=False),
            patch("fujimoto.cli.load_project_config") as mock_load,
            patch(
                "fujimoto.cli.apply_project_config", return_value=ApplyResult()
            ) as mock_apply,
            patch("fujimoto.cli.mark_config_once_applied") as mock_mark,
        ):
            assert _apply_worktree_config(wt) is True
            # Config is read from the source (main clone), not the worktree.
            mock_load.assert_called_once_with(source)
            assert mock_apply.call_args.kwargs["trigger"] is Trigger.CREATE
            assert mock_apply.call_args.kwargs["source_root"] == source
            assert mock_apply.call_args.kwargs["worktree_root"] == wt
            mock_mark.assert_called_once_with(wt)

    def test_subsequent_uses_launch_no_mark(self, tmp_path: Path) -> None:
        from fujimoto.cli import _apply_worktree_config
        from fujimoto.project_config import ApplyResult, Trigger

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli._resolve_worktree_source", return_value=tmp_path),
            patch("fujimoto.cli.config_once_applied", return_value=True),
            patch("fujimoto.cli.load_project_config"),
            patch(
                "fujimoto.cli.apply_project_config", return_value=ApplyResult()
            ) as mock_apply,
            patch("fujimoto.cli.mark_config_once_applied") as mock_mark,
        ):
            assert _apply_worktree_config(wt) is True
            assert mock_apply.call_args.kwargs["trigger"] is Trigger.LAUNCH
            mock_mark.assert_not_called()

    def test_init_error_abort_returns_false(self, tmp_path: Path) -> None:
        from fujimoto.cli import _apply_worktree_config
        from fujimoto.project_config import ApplyResult, OnError, ProjectConfig

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli._resolve_worktree_source", return_value=tmp_path),
            patch("fujimoto.cli.config_once_applied", return_value=False),
            patch(
                "fujimoto.cli.load_project_config",
                return_value=ProjectConfig(on_error=OnError.ABORT),
            ),
            patch(
                "fujimoto.cli.apply_project_config",
                return_value=ApplyResult(init_error="boom"),
            ),
            patch("fujimoto.cli._pause_for_key") as mock_pause,
            patch("fujimoto.cli.mark_config_once_applied") as mock_mark,
        ):
            assert _apply_worktree_config(wt) is False
            mock_pause.assert_called_once()
            mock_mark.assert_not_called()

    def test_init_error_continue_returns_true_and_marks(self, tmp_path: Path) -> None:
        from fujimoto.cli import _apply_worktree_config
        from fujimoto.project_config import ApplyResult, OnError, ProjectConfig

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli._resolve_worktree_source", return_value=tmp_path),
            patch("fujimoto.cli.config_once_applied", return_value=False),
            patch(
                "fujimoto.cli.load_project_config",
                return_value=ProjectConfig(on_error=OnError.CONTINUE),
            ),
            patch(
                "fujimoto.cli.apply_project_config",
                return_value=ApplyResult(init_error="boom"),
            ),
            patch("fujimoto.cli._pause_for_key"),
            patch("fujimoto.cli.mark_config_once_applied") as mock_mark,
        ):
            assert _apply_worktree_config(wt) is True
            mock_mark.assert_called_once_with(wt)

    def test_config_error_skips_and_proceeds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # At launch a malformed config is skipped (no pause, no apply) and the
        # session still opens, but it says so: `new` has no home screen.
        from fujimoto.cli import _apply_worktree_config
        from fujimoto.config import ConfigError

        wt = tmp_path / "wt"
        wt.mkdir()
        with (
            patch("fujimoto.cli._resolve_worktree_source", return_value=tmp_path),
            patch("fujimoto.cli.config_once_applied", return_value=False),
            patch(
                "fujimoto.cli.load_project_config",
                side_effect=ConfigError("bad yaml"),
            ),
            patch("fujimoto.cli.apply_project_config") as mock_apply,
            patch("fujimoto.cli._pause_for_key") as mock_pause,
        ):
            assert _apply_worktree_config(wt) is True
            mock_apply.assert_not_called()
            mock_pause.assert_not_called()
        out = capsys.readouterr()
        assert out.err == "fujimoto: worktree setup skipped: bad yaml\n"
        assert out.out == ""


class TestPauseForKey:
    def test_reads_single_key_on_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import termios
        import tty

        from fujimoto import cli

        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(cli.sys.stdin, "fileno", lambda: 0)
        monkeypatch.setattr(termios, "tcgetattr", lambda fd: [])
        monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: None)
        monkeypatch.setattr(tty, "setraw", lambda fd: None)
        reads: list[int] = []
        monkeypatch.setattr(cli.sys.stdin, "read", lambda n: (reads.append(n), "x")[1])
        cli._pause_for_key("prompt")
        assert reads == [1]

    def test_noop_when_not_a_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto import cli

        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
        # Should return without touching stdin.read
        cli._pause_for_key("prompt")


class TestMain:
    def test_aborts_launch_when_config_returns_false(self) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj", Path("/tmp/test"), None, "worktree", None
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=False),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._build_system_prompt", return_value="test"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
        ):
            main()
            mock_launch.assert_not_called()

    def test_exits_on_config_error(self) -> None:
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp") as mock_app_cls,
            pytest.raises(SystemExit) as exc_info,
        ):
            mock_app_cls.side_effect = ConfigError("test error")
            main()
        assert exc_info.value.code == 1

    def test_exits_on_git_error(self) -> None:
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp") as mock_app_cls,
            pytest.raises(SystemExit) as exc_info,
        ):
            mock_app_cls.side_effect = GitError("not a git repo")
            main()
        assert exc_info.value.code == 1

    def test_exits_on_tmux_error(self) -> None:
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp") as mock_app_cls,
            pytest.raises(SystemExit) as exc_info,
        ):
            mock_app_cls.side_effect = TmuxError("tmux missing")
            main()
        assert exc_info.value.code == 1

    def test_exits_early_on_prerequisite_failure(self) -> None:
        with (
            patch(
                "fujimoto.cli._check_prerequisites",
                return_value=["FUJIMOTO_WORKTREE_ROOT is not set."],
            ),
            patch("fujimoto.cli.SessionApp") as mock_app_cls,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        mock_app_cls.assert_not_called()

    def test_exits_on_keyboard_interrupt(self) -> None:
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp") as mock_app_cls,
            pytest.raises(SystemExit) as exc_info,
        ):
            mock_app_cls.side_effect = KeyboardInterrupt
            main()
        assert exc_info.value.code == 130

    def test_launches_tmux_then_loops_back(self) -> None:
        # First iteration: launch target set -> attach tmux
        # Second iteration: no target -> exit loop
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj", Path("/tmp/test"), None, "worktree", None
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch(
                "fujimoto.cli._apply_worktree_config", return_value=True
            ) as mock_apply,
            patch("fujimoto.cli._build_system_prompt", return_value="test") as mock_sp,
            patch("fujimoto.cli._session_terminal_title", return_value="test-title"),
        ):
            main()
            mock_sp.assert_called_once_with(
                "worktree", "proj", Path("/tmp/test"), None, files_dir=None
            )
            mock_apply.assert_called_once_with(Path("/tmp/test"), interactive=True)
            mock_launch.assert_called_once_with(
                "proj",
                Path("/tmp/test"),
                None,
                system_prompt=f"test {FUJIMOTO_CLI_PROMPT}",
                resume_session_id=None,
                fork_session=False,
                extra_args=(),
                session_id=None,
                prompt=None,
                attach=True,
                command_prefix=(),
            )

    def test_no_launch_when_target_not_set(self) -> None:
        mock_app = SessionApp.__new__(SessionApp)
        mock_app._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", return_value=mock_app),
            patch.object(mock_app, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
        ):
            main()
            mock_launch.assert_not_called()

    def test_launches_with_tmux_name(self) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj",
            Path("/tmp/repo"),
            "proj/direct-1",
            "direct",
            None,
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._build_system_prompt", return_value="test"),
            patch("fujimoto.cli._session_terminal_title", return_value="test-title"),
        ):
            main()
            mock_launch.assert_called_once_with(
                "proj",
                Path("/tmp/repo"),
                "proj/direct-1",
                system_prompt=f"test {FUJIMOTO_CLI_PROMPT}",
                resume_session_id=None,
                fork_session=False,
                extra_args=(),
                session_id=None,
                prompt=None,
                attach=True,
                command_prefix=(),
            )


class TestSessionTerminalTitle:
    def test_default_template_worktree(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.delenv("FUJIMOTO_WINDOW_TITLE", raising=False)
        with patch("fujimoto.cli.get_current_branch", return_value="main"):
            title = _session_terminal_title(
                "myproj", None, Path("/tmp/myproj/20260101-foo"), "worktree"
            )
        assert title == f"{ICON_WIZARD} fujimoto - myproj - 20260101-foo"

    def test_custom_template(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "{session_type}:{branch}")
        with patch("fujimoto.cli.get_current_branch", return_value="feature-x"):
            title = _session_terminal_title("proj", None, Path("/tmp/wt"), "worktree")
        assert title == f"{ICON_WIZARD} fujimoto - worktree:feature-x"

    def test_empty_template_returns_prefix_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "")
        with patch("fujimoto.cli.get_current_branch", return_value=""):
            title = _session_terminal_title("proj", None, Path("/tmp/wt"), "worktree")
        assert title == f"{ICON_WIZARD} fujimoto"

    def test_unknown_placeholder_renders_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "{nonexistent}{git_project}")
        with patch("fujimoto.cli.get_current_branch", return_value=""):
            title = _session_terminal_title("proj", None, Path("/tmp/wt"), "worktree")
        assert title == f"{ICON_WIZARD} fujimoto - proj"

    def test_branch_empty_on_git_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "branch={branch}")
        with patch("fujimoto.cli.get_current_branch", side_effect=GitError("no repo")):
            title = _session_terminal_title("proj", None, Path("/tmp/wt"), "adhoc")
        assert title == f"{ICON_WIZARD} fujimoto - branch="

    def test_adhoc_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv(
            "FUJIMOTO_WINDOW_TITLE",
            "{session_type} {worktree_name} {git_project_dir}",
        )
        with patch("fujimoto.cli.get_current_branch", side_effect=GitError("no")):
            title = _session_terminal_title(
                "", "adhoc-1", Path("/tmp/fujimoto-adhoc-xyz"), "adhoc"
            )
        assert title == f"{ICON_WIZARD} fujimoto - adhoc fujimoto-adhoc-xyz"

    def test_direct_session_git_project_dir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "{git_project_dir}")
        with patch("fujimoto.cli.get_current_branch", return_value="main"):
            title = _session_terminal_title("proj", None, Path("/repos/proj"), "direct")
        assert title == f"{ICON_WIZARD} fujimoto - /repos/proj"

    def test_tmux_name_falls_back_to_derived(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_terminal_title

        monkeypatch.setenv("FUJIMOTO_WINDOW_TITLE", "{tmux_name}")
        with patch("fujimoto.cli.get_current_branch", return_value=""):
            title = _session_terminal_title("proj", None, Path("/tmp/wt"), "worktree")
        assert title == f"{ICON_WIZARD} fujimoto - proj/wt"


class TestSessionManagerTitle:
    def test_includes_project(self) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_manager_title

        assert _session_manager_title("myproj") == f"{ICON_WIZARD} fujimoto - myproj"

    def test_empty_project_returns_prefix_only(self) -> None:
        from fujimoto.cli import ICON_WIZARD, _session_manager_title

        assert _session_manager_title("") == f"{ICON_WIZARD} fujimoto"


class TestBuildSystemPrompt:
    def test_worktree_prompt_includes_base_branch(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt
        from fujimoto.config import store_session_meta

        store_session_meta(tmp_path, "main")
        prompt = _build_system_prompt("worktree", "myproj", tmp_path)
        assert "worktree" in prompt
        assert "myproj" in prompt
        assert "main" in prompt
        assert "Focus your work on this worktree's branch" in prompt

    def test_worktree_prompt_names_parent(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt
        from fujimoto.config import store_session_meta, write_parent_session

        store_session_meta(tmp_path, "main")
        write_parent_session(tmp_path, "20261013-parent-9f")
        prompt = _build_system_prompt("worktree", "myproj", tmp_path)
        assert "Focus your work on this worktree's branch" in prompt
        assert "peer address is '20261013-parent-9f'" in prompt
        assert "SendMessage" in prompt

    def test_worktree_prompt_without_parent(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt
        from fujimoto.config import store_session_meta

        store_session_meta(tmp_path, "main")
        assert "SendMessage" not in _build_system_prompt("worktree", "p", tmp_path)

    def test_worktree_prompt_without_meta(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        prompt = _build_system_prompt("worktree", "myproj", tmp_path)
        assert "unknown" in prompt

    def test_direct_prompt(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        prompt = _build_system_prompt("direct", "myproj", tmp_path)
        assert "project-root session" in prompt
        assert "myproj" in prompt
        assert "not an isolated worktree" in prompt

    def test_chat_prompt_in_temp_dir(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        with patch("fujimoto.cli.get_main_worktree_root", side_effect=GitError("no")):
            prompt = _build_system_prompt("chat", "myproj", tmp_path)
        assert "chat session for project 'myproj'" in prompt
        assert "temporary scratch directory" in prompt
        assert "deliberately" in prompt
        assert "SendMessage" not in prompt

    def test_chat_prompt_in_project_root(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        with patch("fujimoto.cli.get_main_worktree_root", return_value=tmp_path):
            prompt = _build_system_prompt("chat", "myproj", tmp_path)
        assert "the project root" in prompt

    def test_chat_prompt_in_worktree_names_parent(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        wt = tmp_path / "20261120-x"
        with patch("fujimoto.cli.get_main_worktree_root", return_value=tmp_path):
            prompt = _build_system_prompt("chat", "myproj", wt, "boss")
        assert "the worktree '20261120-x'" in prompt
        assert "peer address is 'boss'" in prompt

    def test_adhoc_prompt(self, tmp_path: Path) -> None:
        from fujimoto.cli import _build_system_prompt

        prompt = _build_system_prompt("adhoc", "adhoc", tmp_path)
        assert "ad hoc" in prompt
        assert "not in a git project" in prompt
        assert "temporary directory" in prompt


# -- TUI tests --


class TestHomeSearch:
    @pytest.mark.asyncio
    async def test_slash_reveals_and_focuses_search(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test() as pilot:
                search = app.query_one("#home-search", Input)
                assert not search.display
                await pilot.press("slash")
                assert search.display
                assert app._searching
                assert app.focused is not None
                assert app.focused.id == "home-search"

    @pytest.mark.asyncio
    async def test_slash_is_typed_not_rebound_while_searching(self) -> None:
        """Once the box has focus, `/` is literal text rather than the binding."""
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press("slash")
                assert app.query_one("#home-search", Input).value == "/"

    @pytest.mark.asyncio
    async def test_live_filter_is_case_insensitive(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "LOGGING":
                    await pilot.press(key)
                await pilot.pause()
                assert set(app._session_map) == {"wt-20260308-add-logging"}
                assert not app.query("#wt-20260309-fix-tests")

    @pytest.mark.asyncio
    async def test_filter_matches_branch_name(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "worktree":
                    await pilot.press(key)
                await pilot.pause()
                assert set(app._session_map) == {"wt-20260309-fix-tests"}

    @pytest.mark.asyncio
    async def test_filter_covers_active_and_inactive(self, tmp_path: Path) -> None:
        """A query spanning both sections keeps a match in each."""
        active = tmp_path / "20260309-alpha"
        inactive = tmp_path / "20260308-alpha"
        other = tmp_path / "20260307-beta"
        with _patch_git_info(
            sessions=["test-proj/20260309-alpha"],
            worktrees=[active, inactive, other],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "alpha":
                    await pilot.press(key)
                await pilot.pause()
                assert set(app._session_map) == {
                    "wt-20260309-alpha",
                    "wt-20260308-alpha",
                }
                assert app._session_map["wt-20260309-alpha"].is_active
                assert not app._session_map["wt-20260308-alpha"].is_active

    @pytest.mark.asyncio
    async def test_filter_hides_actions_and_settings(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1], projects=[Path("/git/other")]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press("f")
                await pilot.pause()
                assert not app.query("#action-create")
                assert not app.query("#action-switch-project")
                assert not app.query("#action-toggle-quick-terminal")

    @pytest.mark.asyncio
    async def test_no_matches_shows_placeholder(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "zzz":
                    await pilot.press(key)
                await pilot.pause()
                assert app._session_map == {}
                home_list = app.query_one("#home-list", ListView)
                assert len(home_list) == 1
                assert home_list.children[0].disabled

    @pytest.mark.asyncio
    async def test_enter_applies_filter_and_focuses_list(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "logging":
                    await pilot.press(key)
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is not None
                assert app.focused.id == "home-list"
                assert app._search_query == "logging"
                assert set(app._session_map) == {"wt-20260308-add-logging"}

    @pytest.mark.asyncio
    async def test_highlight_skips_separator_rows(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press("f")
                await pilot.pause()
                home_list = app.query_one("#home-list", ListView)
                assert home_list.index is not None
                assert not home_list.children[home_list.index].disabled

    @pytest.mark.asyncio
    async def test_arrows_in_search_box_move_list(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-alpha"
        wt2 = tmp_path / "20260308-alpha"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "alpha":
                    await pilot.press(key)
                await pilot.pause()
                home_list = app.query_one("#home-list", ListView)
                start = home_list.index
                await pilot.press("down")
                assert home_list.index != start
                assert not home_list.children[home_list.index or 0].disabled
                await pilot.press("up")
                assert home_list.index == start

    @pytest.mark.asyncio
    async def test_escape_in_search_box_clears_filter(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "logging":
                    await pilot.press(key)
                await pilot.press("escape")
                await pilot.pause()
                assert not app._searching
                assert app._search_query == ""
                assert not app.query_one("#home-search", Input).display
                assert len(app._session_map) == 2
                assert app.focused is not None
                assert app.focused.id == "home-list"
                assert app._launch_target is None
                assert app.is_running

    @pytest.mark.asyncio
    async def test_escape_on_filtered_list_clears_before_quitting(
        self, tmp_path: Path
    ) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press("f")
                await pilot.press("enter")
                await pilot.press("escape")
                await pilot.pause()
                assert app._search_query == ""
                assert app.is_running
                await pilot.press("escape")
                await pilot.pause()
                assert not app.is_running

    @pytest.mark.asyncio
    async def test_filter_excludes_direct_and_previous_sessions(self) -> None:
        """Direct sessions and previous Claude sessions are filtered too."""
        cs = _make_claude_session(session_id="session-1111-aaaa", git_branch="main")
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _path: [cs],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                assert "ds-test-proj--direct-1" in app._session_map
                await pilot.press("slash")
                for key in "nomatch":
                    await pilot.press(key)
                await pilot.pause()
                assert app._session_map == {}

    @pytest.mark.asyncio
    async def test_filter_excludes_non_matching_active_worktree(
        self, tmp_path: Path
    ) -> None:
        active = tmp_path / "20260309-alpha"
        inactive = tmp_path / "20260308-beta"
        with _patch_git_info(
            sessions=["test-proj/20260309-alpha"],
            worktrees=[active, inactive],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "beta":
                    await pilot.press(key)
                await pilot.pause()
                assert set(app._session_map) == {"wt-20260308-beta"}

    @pytest.mark.asyncio
    async def test_search_survives_a_trip_through_session_actions(
        self, tmp_path: Path
    ) -> None:
        """Coming back to a re-rendered home keeps the filter and the focus."""
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "logging":
                    await pilot.press(key)
                await pilot.press("enter")
                await pilot.press("enter")
                await pilot.pause()
                await app._show_home()
                await pilot.pause()
                assert app._search_query == "logging"
                assert app.query_one("#home-search", Input).display
                assert app.focused is not None
                assert app.focused.id == "home-search"
                assert set(app._session_map) == {"wt-20260308-add-logging"}

    @pytest.mark.asyncio
    async def test_search_helpers_are_noops_off_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # into the create form
                await pilot.pause()
                assert not app.query("#home-list")
                await app.action_search()
                assert not app._searching
                await app._refresh_home_list()  # no list to refresh

    @pytest.mark.asyncio
    async def test_selecting_filtered_session_opens_actions(
        self, tmp_path: Path
    ) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                for key in "logging":
                    await pilot.press(key)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                assert app._selected_session is not None
                assert app._selected_session.name == "20260308-add-logging"


class _PagingApp(App):
    """Minimal host for a `PagingListView` with a fixed row layout."""

    def __init__(self, rows: int, disabled: set[int] | None = None) -> None:
        super().__init__()
        self._rows = rows
        self._disabled = disabled or set()

    def compose(self) -> ComposeResult:
        yield PagingListView(
            *(
                ListItem(Label(f"row {i}"), disabled=i in self._disabled)
                for i in range(self._rows)
            ),
            id="list",
        )


@pytest.fixture(autouse=True)
def _default_page_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the app-wide page step, which `SessionApp` sets from the config."""
    monkeypatch.setattr(PagingListView, "page_step", PageStep("percent", 50))


class TestPagingListView:
    @pytest.mark.asyncio
    async def test_default_pagedown_moves_half_a_page(self) -> None:
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            half = lv.scrollable_content_region.height // 2
            assert half >= 2
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == half
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 2 * half
            await pilot.press("pageup")
            await pilot.pause()
            assert lv.index == half

    @pytest.mark.asyncio
    async def test_quarter_page_step(self) -> None:
        PagingListView.page_step = PageStep("percent", 25)
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 20)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 50
            await pilot.pause()
            quarter = lv.scrollable_content_region.height // 4
            assert quarter >= 2
            await pilot.press("pageup")
            await pilot.pause()
            assert lv.index == 50 - quarter

    @pytest.mark.asyncio
    async def test_tiny_percentage_still_moves_one_row(self) -> None:
        PagingListView.page_step = PageStep("percent", 1)
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 1

    @pytest.mark.asyncio
    async def test_row_count_step(self) -> None:
        PagingListView.page_step = PageStep("rows", 3)
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 10
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 13
            await pilot.press("pageup", "pageup")
            await pilot.pause()
            assert lv.index == 7

    @pytest.mark.asyncio
    async def test_row_count_larger_than_viewport(self) -> None:
        # A row count is taken literally, even past the visible rows.
        PagingListView.page_step = PageStep("rows", 30)
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 30

    @pytest.mark.asyncio
    async def test_row_count_clamps_and_skips_disabled(self) -> None:
        PagingListView.page_step = PageStep("rows", 4)
        app = _PagingApp(rows=12, disabled={4, 5})
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            # Row 4 is a separator: the next enabled row in the direction.
            assert lv.index == 6
            await pilot.press("pagedown", "pagedown")
            await pilot.pause()
            assert lv.index == 11

    @pytest.mark.asyncio
    async def test_full_page_step_moves_highlight_by_a_page(self) -> None:
        PagingListView.page_step = PageStep("percent", 100)
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            page = lv.scrollable_content_region.height
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == page
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 2 * page
            await pilot.press("pageup")
            await pilot.pause()
            assert lv.index == page

    @pytest.mark.asyncio
    async def test_arrow_after_pagedown_stays_on_screen(self) -> None:
        # The reported bug: an arrow key after paging scrolled back to the
        # row that was highlighted before the page.
        app = _PagingApp(rows=100)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown", "pagedown")
            await pilot.pause()
            paged = lv.index
            assert paged is not None
            await pilot.press("down")
            await pilot.pause()
            assert lv.index == paged + 1
            assert lv.scroll_y > 0

    @pytest.mark.asyncio
    async def test_paging_clamps_at_the_ends(self) -> None:
        app = _PagingApp(rows=12)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            for _ in range(3):
                await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 11
            for _ in range(3):
                await pilot.press("pageup")
            await pilot.pause()
            assert lv.index == 0

    @pytest.mark.asyncio
    async def test_paging_skips_disabled_rows(self) -> None:
        PagingListView.page_step = PageStep("percent", 100)
        app = _PagingApp(rows=100, disabled=set(range(5, 30)))
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            # Lands on the first enabled row past the separator block.
            assert lv.index == 30
            await pilot.press("pageup")
            await pilot.pause()
            assert lv.index is not None
            assert not lv.children[lv.index].disabled

    @pytest.mark.asyncio
    async def test_paging_falls_back_when_nothing_ahead_is_enabled(self) -> None:
        app = _PagingApp(rows=100, disabled=set(range(3, 100)))
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 0
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 2

    @pytest.mark.asyncio
    async def test_home_and_end_skip_disabled_edges(self) -> None:
        app = _PagingApp(rows=50, disabled={0, 49})
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = 10
            await pilot.pause()
            await pilot.press("end")
            await pilot.pause()
            assert lv.index == 48
            await pilot.press("home")
            await pilot.pause()
            assert lv.index == 1

    @pytest.mark.asyncio
    async def test_paging_with_no_highlight_goes_to_an_edge(self) -> None:
        app = _PagingApp(rows=50)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            lv.index = None
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            assert lv.index == 49
            lv.index = None
            await pilot.press("pageup")
            await pilot.pause()
            assert lv.index == 0

    @pytest.mark.asyncio
    async def test_paging_an_empty_list_is_a_no_op(self) -> None:
        app = _PagingApp(rows=0)
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            await pilot.press("pagedown", "end")
            await pilot.pause()
            assert lv.index is None

    @pytest.mark.asyncio
    async def test_all_disabled_leaves_highlight_alone(self) -> None:
        app = _PagingApp(rows=20, disabled=set(range(20)))
        async with app.run_test(size=(40, 10)) as pilot:
            lv = app.query_one("#list", PagingListView)
            lv.focus()
            await pilot.press("pagedown", "home")
            await pilot.pause()
            assert lv.index is None or lv.children[lv.index].disabled

    @pytest.mark.asyncio
    async def test_home_list_pages(self, tmp_path: Path) -> None:
        worktrees = [tmp_path / f"20260309-wt-{i:02d}" for i in range(40)]
        with _patch_git_info(worktrees=worktrees):
            app = SessionApp()
            async with app.run_test(size=(80, 24)) as pilot:
                home_list = app.query_one("#home-list", ListView)
                assert isinstance(home_list, PagingListView)
                home_list.focus()
                await pilot.pause()
                start = home_list.index
                assert start is not None
                await pilot.press("pagedown")
                await pilot.pause()
                assert home_list.index is not None
                assert home_list.index > start + 1
                assert not home_list.children[home_list.index].disabled


class TestSessionAppHome:
    @pytest.mark.asyncio
    async def test_home_shows_create_option(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert app.query_one("#action-create")
                assert app.query_one("#action-direct")
                assert app.query_one("#home-list")

    @pytest.mark.asyncio
    async def test_home_shows_existing_worktrees(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test():
                assert len(app._session_map) == 2

    @pytest.mark.asyncio
    async def test_home_shows_active_indicator(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(
            sessions=["test-proj/20260309-fix-tests"],
            worktrees=[wt1],
        ):
            app = SessionApp()
            async with app.run_test():
                assert "test-proj/20260309-fix-tests" in app._active_sessions

    @pytest.mark.asyncio
    async def test_home_shows_inactive_with_black_circle(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        with _patch_git_info(worktrees=[wt1]):
            app = SessionApp()
            async with app.run_test():
                session = app._session_map["wt-20260309-fix-tests"]
                assert not session.is_active

    @pytest.mark.asyncio
    async def test_home_no_worktrees(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert len(app._session_map) == 0

    @pytest.mark.asyncio
    async def test_subtitle_shows_project(self) -> None:
        with _patch_git_info(project="my-project"):
            app = SessionApp()
            async with app.run_test():
                assert app.sub_title == "my-project"

    @pytest.mark.asyncio
    async def test_quit_binding(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("q")
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_escape_on_home_exits(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("escape")
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_direct_sessions_shown_in_active(self, tmp_path: Path) -> None:
        """Direct sessions (tmux sessions without matching worktrees) appear."""
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test():
                assert "ds-test-proj--direct-1" in app._session_map
                session = app._session_map["ds-test-proj--direct-1"]
                assert session.session_type == "direct"
                assert session.is_active


class TestHomeRefresh:
    """`r` re-runs discovery and rebuilds the home rows in place."""

    @pytest.mark.asyncio
    async def test_refresh_picks_up_a_new_session(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                assert "ds-test-proj--direct-1" not in app._session_map
                with patch(
                    "fujimoto.cli.list_project_sessions",
                    return_value=["test-proj/direct-1"],
                ):
                    await pilot.press("r")
                    await pilot.pause()
                assert "ds-test-proj--direct-1" in app._session_map

    @pytest.mark.asyncio
    async def test_refresh_drops_a_gone_session(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                assert "ds-test-proj--direct-1" in app._session_map
                with patch("fujimoto.cli.list_project_sessions", return_value=[]):
                    await pilot.press("r")
                    await pilot.pause()
                assert "ds-test-proj--direct-1" not in app._session_map

    @pytest.mark.asyncio
    async def test_refresh_keeps_the_highlighted_row(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                target = "wt-20260308-add-logging"
                for index, item in enumerate(home_list.children):
                    if item.id == target:
                        home_list.index = index
                await pilot.pause()
                await pilot.press("r")
                await pilot.pause()
                highlighted = app.query_one("#home-list", ListView).highlighted_child
                assert highlighted is not None
                assert highlighted.id == target

    @pytest.mark.asyncio
    async def test_refresh_keeps_the_filter(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.pause()
                app.query_one("#home-search", Input).value = "logging"
                await pilot.pause()
                assert app._search_query == "logging"
                await app.action_refresh()
                await pilot.pause()
                assert app._search_query == "logging"
                assert "wt-20260308-add-logging" in app._session_map
                assert "wt-20260309-fix-tests" not in app._session_map

    @pytest.mark.asyncio
    async def test_refresh_is_a_noop_off_the_home_screen(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_search()
                await pilot.pause()
                with patch("fujimoto.cli.get_project_name") as get_name:
                    await app.action_refresh()
                    assert not get_name.called


class TestPromptText:
    """What a home row's prompt line shows in each `p` mode."""

    def test_modes_cycle_off_line_full(self) -> None:
        assert PromptMode.OFF.next() is PromptMode.LINE
        assert PromptMode.LINE.next() is PromptMode.FULL
        assert PromptMode.FULL.next() is PromptMode.OFF

    def test_off_shows_nothing(self) -> None:
        assert _prompt_text("Fix the bug", PromptMode.OFF) is None

    @pytest.mark.parametrize("prompt", [None, "", "  \n \n"])
    def test_no_prompt_shows_nothing(self, prompt: str | None) -> None:
        assert _prompt_text(prompt, PromptMode.LINE) is None
        assert _prompt_text(prompt, PromptMode.FULL) is None

    def test_line_is_the_first_non_blank_line(self) -> None:
        prompt = "\n  Fix the bug  \nin the parser\n"
        assert _prompt_text(prompt, PromptMode.LINE) == "Fix the bug"

    def test_full_is_the_whole_prompt(self) -> None:
        prompt = "\nFix the bug\nin the parser\n"
        assert _prompt_text(prompt, PromptMode.FULL) == "Fix the bug\nin the parser"


class TestHomePromptToggle:
    """`p` cycles a first-prompt line under each session row."""

    PROMPT = "Fix the [bold] bug\nin the parser"

    def _sessions(self, prompt: str | None = PROMPT):
        cs = replace(_make_claude_session(), first_prompt=prompt)
        return lambda _path: [cs]

    @staticmethod
    def _prompt_lines(app: SessionApp, item_id: str) -> list[str]:
        item = app.query_one(f"#{item_id}")
        return [str(w.render()) for w in item.query(".session-prompt")]

    @pytest.mark.asyncio
    async def test_cycles_off_line_full_off(self) -> None:
        row = "ds-test-proj--direct-1"
        with _patch_git_info(
            sessions=["test-proj/direct-1"], claude_sessions_fn=self._sessions()
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                assert self._prompt_lines(app, row) == []
                await pilot.press("p")
                await pilot.pause()
                # Transcript text is Content, so `[bold]` is literal.
                assert self._prompt_lines(app, row) == ["Fix the [bold] bug"]
                assert app.query_one("#home-list").has_class("prompt-line")
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, row) == [self.PROMPT]
                assert app.query_one("#home-list").has_class("prompt-full")
                assert not app.query_one("#home-list").has_class("prompt-line")
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, row) == []
                assert app._prompt_mode is PromptMode.OFF

    @pytest.mark.asyncio
    async def test_line_mode_is_one_row_high(self) -> None:
        row = "ds-test-proj--direct-1"
        long_line = "word " * 100
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=self._sessions(long_line),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                prompt = app.query_one(f"#{row} .session-prompt")
                assert prompt.size.height == 1
                await pilot.press("p")
                await pilot.pause()
                prompt = app.query_one(f"#{row} .session-prompt")
                assert prompt.size.height > 1

    @pytest.mark.asyncio
    async def test_row_without_a_prompt_gets_no_line(self) -> None:
        row = "ds-test-proj--direct-1"
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=self._sessions(None),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, row) == []

    @pytest.mark.asyncio
    async def test_inactive_worktree_and_previous_rows_get_a_line(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-fix-tests"

        def sessions(path: Path) -> list[ClaudeSession]:
            # A distinct id per directory, so the root's isn't claimed by the
            # worktree row and is listed under previous sessions.
            cs = _make_claude_session(session_id=f"id-{path.name}", cwd=path)
            return [replace(cs, first_prompt=self.PROMPT)]

        with _patch_git_info(worktrees=[wt], claude_sessions_fn=sessions):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, f"wt-{wt.name}") == [
                    "Fix the [bold] bug"
                ]
                previous = [i for i in app._session_map if i.startswith("cs-")]
                assert previous
                assert self._prompt_lines(app, previous[0]) == ["Fix the [bold] bug"]

    @pytest.mark.asyncio
    async def test_keeps_the_highlighted_row(self, tmp_path: Path) -> None:
        wt1 = tmp_path / "20260309-fix-tests"
        wt2 = tmp_path / "20260308-add-logging"
        with _patch_git_info(worktrees=[wt1, wt2]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                target = "wt-20260308-add-logging"
                for index, item in enumerate(home_list.children):
                    if item.id == target:
                        home_list.index = index
                await pilot.pause()
                await pilot.press("p")
                await pilot.pause()
                highlighted = home_list.highlighted_child
                assert highlighted is not None
                assert highlighted.id == target

    @pytest.mark.asyncio
    async def test_inert_off_the_home_screen(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_search()
                await pilot.pause()
                assert app.check_action("cycle_prompt_mode", ()) is False
                await app.action_cycle_prompt_mode()
                assert app._prompt_mode is PromptMode.OFF

    @pytest.mark.asyncio
    async def test_resets_with_each_app(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert app._prompt_mode is PromptMode.LINE
            assert SessionApp()._prompt_mode is PromptMode.OFF

    @pytest.mark.asyncio
    async def test_sessions_sharing_a_directory_show_their_own_prompts(
        self,
    ) -> None:
        """Each row's prompt is its own conversation's, not the directory's latest."""
        newest = replace(_make_claude_session("aaaa"), first_prompt="Newest task")
        older = replace(_make_claude_session("bbbb"), first_prompt="Older task")
        records = {
            name: session_state.SessionRecord(
                cwd="/fake/repo",
                project="test-proj",
                session_type="direct",
                claude_session_id=cs_id,
            )
            for name, cs_id in (("test-proj/one", "aaaa"), ("test-proj/two", "bbbb"))
        }
        with _patch_git_info(
            sessions=list(records),
            session_paths={name: Path("/fake/repo") for name in records},
            open_sessions=records,
            claude_sessions_fn=lambda _p: [newest, older],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, "ds-test-proj--one") == ["Newest task"]
                assert self._prompt_lines(app, "ds-test-proj--two") == ["Older task"]

    @pytest.mark.asyncio
    async def test_closed_chat_shows_its_own_prompt(self) -> None:
        from fujimoto import chats

        chat_cs = replace(_make_claude_session("chat-c"), first_prompt="Chat question")
        root_cs = replace(_make_claude_session("root-c"), first_prompt="Root task")
        chats.record_open(
            "test-proj/ask",
            project="test-proj",
            cwd=Path("/fake/repo"),
            claude_session_id="chat-c",
        )
        chats.mark_closed("test-proj/ask", "test-proj", None)
        with (
            patch("fujimoto.cli.chats.prune", side_effect=chats.list_chats),
            _patch_git_info(claude_sessions_fn=lambda _p: [root_cs, chat_cs]),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, "ch-test-proj--ask") == ["Chat question"]
                assert self._prompt_lines(app, "cs-root-c") == ["Root task"]

    @pytest.mark.asyncio
    async def test_poll_follows_a_new_conversation(self) -> None:
        row = "ds-test-proj--direct-1"
        current = [
            replace(
                _make_claude_session(state=SessionState.WORKING),
                first_prompt="First task",
            )
        ]
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _path: current,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("p")
                await pilot.pause()
                assert self._prompt_lines(app, row) == ["First task"]

                current[:] = [
                    replace(
                        _make_claude_session(
                            session_id="new", state=SessionState.WAITING_FOR_USER
                        ),
                        first_prompt="Second task",
                    )
                ]
                await app._poll_session_states()
                await pilot.pause()
                assert self._prompt_lines(app, row) == ["Second task"]

                current[:] = [
                    replace(
                        _make_claude_session(session_id="x", state=SessionState.IDLE),
                        first_prompt=None,
                    )
                ]
                await app._poll_session_states()
                await pilot.pause()
                assert self._prompt_lines(app, row) == []

                current[:] = [
                    replace(
                        _make_claude_session(
                            session_id="y", state=SessionState.WORKING
                        ),
                        first_prompt="Third task",
                    )
                ]
                await app._poll_session_states()
                await pilot.pause()
                assert self._prompt_lines(app, row) == ["Third task"]


class TestSessionAppDirectSession:
    """A project-root session: titled like any other, run in the main clone."""

    @staticmethod
    async def _open_form(pilot) -> None:  # noqa: ANN001
        await pilot.press("down")  # "+ New project-root session"
        await pilot.press("enter")
        await pilot.pause()

    @pytest.mark.asyncio
    async def test_action_names_project_root_and_its_branch(self) -> None:
        with _patch_git_info(current="feature-x"):
            app = SessionApp()
            async with app.run_test():
                label = app.query_one("#action-direct").query_one(Label)
                text = str(label.render())
                assert "New project-root session" in text
                assert "feature-x" in text
                assert "direct" not in text

    @pytest.mark.asyncio
    async def test_title_is_optional_with_example_placeholder(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                title = app.query_one("#direct-title-input", Input)
                assert title.value == ""
                assert title.placeholder == "e.g. fix-unit-tests"

    @pytest.mark.asyncio
    async def test_blank_title_falls_back_to_session_n(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.tmux_name == "test-proj/session-1"
                assert app._launch_target.session_type == "direct"

    @pytest.mark.asyncio
    async def test_title_becomes_the_slug(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                await pilot.press(*"my task")
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.tmux_name == "test-proj/my-task"

    @pytest.mark.asyncio
    async def test_runs_in_project_root_not_cwd(self) -> None:
        """Run from inside a worktree, the cwd is that worktree."""
        with _patch_git_info():
            app = SessionApp()
            app._project_cwd = Path("/fake/worktrees/somewhere")
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.working_dir == Path("/fake/repo")

    @pytest.mark.asyncio
    async def test_taken_titles_are_numbered(self) -> None:
        """A running session and a stopped one both own their names."""
        stopped = session_state.SessionRecord(
            cwd="/fake/repo", project="test-proj", session_type="direct"
        )
        with _patch_git_info(
            sessions=["test-proj/my-task"],
            open_sessions={"test-proj/my-task-2": stopped},
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                await pilot.press(*"my task")
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.tmux_name == "test-proj/my-task-3"

    @pytest.mark.asyncio
    async def test_title_cannot_take_a_worktree_name(self, tmp_path: Path) -> None:
        wt_root = tmp_path / "test-proj"
        wt = wt_root / "20260309-x"
        with _patch_git_info(worktrees=[wt], worktree_root=wt_root):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_form(pilot)
                await pilot.press(*"20260309-x")
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.tmux_name == "test-proj/20260309-x-2"

    @pytest.mark.asyncio
    async def test_root_row_is_labelled_project_root(self) -> None:
        with _patch_git_info(
            sessions=["test-proj/my-task"],
            session_paths={"test-proj/my-task": Path("/fake/repo")},
        ):
            app = SessionApp()
            async with app.run_test():
                label = app.query_one("#ds-test-proj--my-task").query_one(Label)
                assert "(project-root " in str(label.render())

    @pytest.mark.asyncio
    async def test_filter_matches_project_root(self) -> None:
        with _patch_git_info(
            sessions=["test-proj/my-task"],
            session_paths={"test-proj/my-task": Path("/fake/repo")},
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press(*"project-root")
                await pilot.pause()
                assert "ds-test-proj--my-task" in app._session_map

    @pytest.mark.asyncio
    async def test_stopped_root_row_is_labelled_project_root(self) -> None:
        record = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            stop_kind=StopKind.STOPPED,
        )
        with _patch_git_info(open_sessions={"test-proj/my-task": record}):
            app = SessionApp()
            async with app.run_test():
                label = app.query_one("#ds-test-proj--my-task").query_one(Label)
                assert "(project-root " in str(label.render())


class TestRowConversation:
    """Two sessions in one directory each show their own conversation."""

    @staticmethod
    def _live(tmux: str, session_id: str, status: str | None = None):  # noqa: ANN205
        from fujimoto.claude.live import LiveSession

        return LiveSession(
            pid=1,
            session_id=session_id,
            cwd=Path("/fake/repo"),
            peer_name=None,
            status=status,
            tmux_session=tmux,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "transcript", "shown"),
        [
            # A busy session whose transcript last shows a finished turn.
            ("busy", SessionState.WAITING_FOR_USER, SessionState.WORKING),
            # A tool running vs a permission prompt: the transcript can't tell.
            ("busy", SessionState.WAITING_FOR_TOOL_APPROVAL, SessionState.WORKING),
            ("waiting", SessionState.WORKING, SessionState.WAITING_FOR_TOOL_APPROVAL),
            ("idle", SessionState.WORKING, SessionState.WAITING_FOR_USER),
            # Statuses fujimoto doesn't map leave the transcript's state.
            ("shell", SessionState.WORKING, SessionState.WORKING),
            (None, SessionState.WAITING_FOR_USER, SessionState.WAITING_FOR_USER),
        ],
    )
    async def test_registry_status_is_the_running_state(
        self, status: str | None, transcript: SessionState, shown: SessionState
    ) -> None:
        cs = _make_claude_session("aaaa", transcript)
        with _patch_git_info(
            sessions=["test-proj/one"],
            session_paths={"test-proj/one": Path("/fake/repo")},
            claude_sessions_fn=lambda _p: [cs],
            live_sessions=[self._live("test-proj/one", "aaaa", status)],
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._session_map["ds-test-proj--one"].claude_state == shown

    @pytest.mark.asyncio
    async def test_status_of_another_conversation_is_not_borrowed(self) -> None:
        """The registry names a conversation fujimoto has no transcript for."""
        cs = _make_claude_session("aaaa", SessionState.WAITING_FOR_USER)
        with _patch_git_info(
            sessions=["test-proj/one"],
            session_paths={"test-proj/one": Path("/fake/repo")},
            claude_sessions_fn=lambda _p: [cs],
            live_sessions=[self._live("test-proj/one", "zzzz", "busy")],
        ):
            app = SessionApp()
            async with app.run_test():
                row = app._session_map["ds-test-proj--one"]
                assert row.claude_state == SessionState.WAITING_FOR_USER

    @pytest.mark.asyncio
    async def test_registry_picks_each_rows_transcript(self) -> None:
        newest = _make_claude_session("aaaa", SessionState.WORKING)
        older = _make_claude_session("bbbb", SessionState.WAITING_FOR_USER)
        with _patch_git_info(
            sessions=["test-proj/one", "test-proj/two"],
            session_paths={
                "test-proj/one": Path("/fake/repo"),
                "test-proj/two": Path("/fake/repo"),
            },
            claude_sessions_fn=lambda _p: [newest, older],
            live_sessions=[
                self._live("test-proj/one", "aaaa"),
                self._live("test-proj/two", "bbbb"),
            ],
        ):
            app = SessionApp()
            async with app.run_test():
                one = app._session_map["ds-test-proj--one"]
                two = app._session_map["ds-test-proj--two"]
                assert (one.claude_session_id, one.claude_state) == (
                    "aaaa",
                    SessionState.WORKING,
                )
                assert (two.claude_session_id, two.claude_state) == (
                    "bbbb",
                    SessionState.WAITING_FOR_USER,
                )

    @pytest.mark.asyncio
    async def test_recorded_id_is_used_without_registry(self) -> None:
        newest = _make_claude_session("aaaa", SessionState.WORKING)
        older = _make_claude_session("bbbb", SessionState.IDLE)
        record = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            claude_session_id="bbbb",
        )
        with _patch_git_info(
            sessions=["test-proj/two"],
            session_paths={"test-proj/two": Path("/fake/repo")},
            open_sessions={"test-proj/two": record},
            claude_sessions_fn=lambda _p: [newest, older],
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._session_map["ds-test-proj--two"].claude_session_id == (
                    "bbbb"
                )

    @pytest.mark.asyncio
    async def test_stopped_row_resumes_its_own_conversation(self) -> None:
        newest = _make_claude_session("aaaa")
        older = _make_claude_session("bbbb")
        record = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            claude_session_id="bbbb",
            stop_kind=StopKind.STOPPED,
        )
        with _patch_git_info(
            open_sessions={"test-proj/two": record},
            claude_sessions_fn=lambda _p: [newest, older],
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._session_map["ds-test-proj--two"].claude_session_id == (
                    "bbbb"
                )

    @pytest.mark.asyncio
    async def test_falls_back_to_directory_latest(self) -> None:
        newest = _make_claude_session("aaaa", SessionState.WORKING)
        with _patch_git_info(
            sessions=["test-proj/one"],
            session_paths={"test-proj/one": Path("/fake/repo")},
            claude_sessions_fn=lambda _p: [newest],
            live_sessions=[self._live("test-proj/one", "unknown-id")],
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._session_map["ds-test-proj--one"].claude_session_id == (
                    "aaaa"
                )

    @pytest.mark.asyncio
    async def test_poll_keeps_a_recorded_id_with_no_transcript(self) -> None:
        """A session launched with `--session-id` has an id before a log."""
        record = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            claude_session_id="dddd",
            stop_kind=StopKind.STOPPED,
        )
        with _patch_git_info(open_sessions={"test-proj/one": record}):
            app = SessionApp()
            async with app.run_test() as pilot:
                row = app._session_map["ds-test-proj--one"]
                label = app.query_one("#ds-test-proj--one").query_one(Label)
                with patch.object(label, "update") as update:
                    await app._poll_session_states()
                    await pilot.pause()
                    update.assert_not_called()
                assert row.claude_session_id == "dddd"

    @pytest.mark.asyncio
    async def test_poll_follows_a_clear(self) -> None:
        """`/clear` starts a new conversation; the registry says which."""
        first = _make_claude_session("aaaa", SessionState.IDLE)
        second = _make_claude_session("cccc", SessionState.WORKING)
        live = [self._live("test-proj/one", "aaaa")]
        with (
            _patch_git_info(
                sessions=["test-proj/one"],
                session_paths={"test-proj/one": Path("/fake/repo")},
                claude_sessions_fn=lambda _p: [second, first],
            ),
            patch(
                "fujimoto.claude.live.list_live_sessions",
                side_effect=lambda: list(live),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                row = app._session_map["ds-test-proj--one"]
                assert row.claude_session_id == "aaaa"
                live[0] = self._live("test-proj/one", "cccc")
                await app._poll_session_states()
                await pilot.pause()
                assert row.claude_session_id == "cccc"
                assert row.claude_state == SessionState.WORKING


class TestDirectSessionLocation:
    """A `direct-N` row reports where tmux says it runs, not the repo root."""

    @staticmethod
    def _worktree_session(wt: Path) -> ClaudeSession:
        return ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.WORKING,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.TOOL_USE,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title="In a worktree",
            first_prompt="Fix the bug",
        )

    @pytest.mark.asyncio
    async def test_direct_row_in_worktree_uses_worktree_path_and_state(
        self, tmp_path: Path
    ) -> None:
        wt_root = tmp_path / "worktrees" / "test-proj"
        wt = wt_root / "20260309-test"
        cs = self._worktree_session(wt)
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            worktrees=[wt],
            worktree_root=wt_root,
            session_paths={"test-proj/direct-1": wt},
            claude_sessions_fn=lambda path: [cs] if path == wt else [],
        ):
            app = SessionApp()
            async with app.run_test():
                info = app._session_map["ds-test-proj--direct-1"]
                assert info.path == wt
                # State comes from the worktree's transcript, not the root's
                assert info.claude_session_id == cs.session_id
                assert info.claude_state == SessionState.WORKING
                label = app.query_one("#ds-test-proj--direct-1").query_one(Label)
                assert "(20260309-test " in str(label.render())

    @pytest.mark.asyncio
    async def test_direct_row_falls_back_to_session_record(
        self, tmp_path: Path
    ) -> None:
        """tmux can't answer (session gone mid-render) → use the record."""
        recorded = tmp_path / "somewhere"
        record = session_state.SessionRecord(cwd=str(recorded))
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            open_sessions={"test-proj/direct-1": record},
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._session_map["ds-test-proj--direct-1"].path == recorded

    @pytest.mark.asyncio
    async def test_direct_row_ignores_relative_record_cwd(self) -> None:
        """A relative `cwd` is the old bug's own output — not a location."""
        record = session_state.SessionRecord(cwd=".")
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            open_sessions={"test-proj/direct-1": record},
        ):
            app = SessionApp()
            async with app.run_test():
                info = app._session_map["ds-test-proj--direct-1"]
                assert info.path == Path("/fake/repo")

    @pytest.mark.asyncio
    async def test_direct_session_cwd_is_memoized(self) -> None:
        with (
            _patch_git_info(sessions=["test-proj/direct-1"]),
            patch("fujimoto.cli.get_session_path", return_value=None) as get_path,
        ):
            app = SessionApp()
            async with app.run_test():
                calls = get_path.call_count
                app._direct_session_cwd("test-proj/direct-1")
                assert get_path.call_count == calls


class TestResumeTarget:
    """Resuming names the tmux session after the transcript's directory."""

    @staticmethod
    def _session(wt: Path) -> ClaudeSession:
        return ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title="In a worktree",
            first_prompt="Fix the bug",
        )

    @pytest.mark.asyncio
    async def test_transcript_in_idle_worktree_reuses_worktree_name(
        self, tmp_path: Path
    ) -> None:
        wt_root = tmp_path / "worktrees" / "test-proj"
        wt = wt_root / "20260309-test"
        with _patch_git_info(worktrees=[wt], worktree_root=wt_root):
            app = SessionApp()
            async with app.run_test():
                assert app._resume_target("test-proj", wt) == (
                    "test-proj/20260309-test",
                    "worktree",
                )

    @pytest.mark.asyncio
    async def test_transcript_in_busy_worktree_falls_back_to_root_session(
        self, tmp_path: Path
    ) -> None:
        wt_root = tmp_path / "worktrees" / "test-proj"
        wt = wt_root / "20260309-test"
        with (
            _patch_git_info(
                worktrees=[wt],
                worktree_root=wt_root,
                sessions=["test-proj/20260309-test"],
            ),
        ):
            app = SessionApp()
            async with app.run_test():
                assert app._resume_target("test-proj", wt) == (
                    "test-proj/session-1",
                    "direct",
                )

    @pytest.mark.asyncio
    async def test_resuming_a_claude_row_lands_in_its_worktree(
        self, tmp_path: Path
    ) -> None:
        """The regression: a transcript row whose cwd is a worktree.

        It used to launch as `direct-N`, which detached the session from the
        worktree and let the worktree be resumed again alongside it.
        """
        wt_root = tmp_path / "worktrees" / "test-proj"
        wt = wt_root / "20260309-test"
        cs = self._session(wt)
        with _patch_git_info(
            worktrees=[wt],
            worktree_root=wt_root,
            # Reached from the project root's listing, as a search hit is
            claude_sessions_fn=lambda path: [cs] if path == Path("/fake/repo") else [],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == f"cs-{cs.session_id}":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # "Resume" is the first action for a claude row
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target[2] == "test-proj/20260309-test"
                assert app._launch_target[3] == "worktree"
                assert app._launch_target[1] == wt


async def _settle(app: SessionApp, pilot, done, timeout: float = 10.0) -> None:  # noqa: ANN001
    """Wait for a debounced, worker-backed UI update, however slow the machine.

    A fixed pause raced the debounce timer under a loaded full test run: the
    timer had not fired, so there was no worker yet to wait for.
    """
    import time

    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "UI never settled"
        await pilot.pause(0.05)
        await app.workers.wait_for_complete()
    # What made `done()` true may have queued a follow-up worker (a list
    # refresh after a status update); let that finish too.
    await app.workers.wait_for_complete()
    await pilot.pause()


def _chat_record(cwd: Path | str, **fields: object) -> session_state.SessionRecord:
    return session_state.SessionRecord(
        cwd=str(cwd), project="test-proj", session_type="chat", **fields
    )


class TestNewChat:
    """`+ New chat`: an optional title, then where it runs."""

    @staticmethod
    async def _open_locations(app: SessionApp, pilot, title: str = "") -> None:  # noqa: ANN001
        await pilot.press("down", "down")  # "+ New chat"
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#chat-title-input", Input).placeholder == (
            "e.g. fix-unit-tests"
        )
        if title:
            await pilot.press(*title)
        await pilot.press("enter")
        await pilot.pause()

    @staticmethod
    def _location_ids(app: SessionApp) -> list[str]:
        listing = app.query_one("#chat-location-list", ListView)
        return [item.id or "" for item in listing.children]

    @pytest.mark.asyncio
    async def test_home_offers_chat_not_adhoc(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert app.query("#action-chat")
                assert not app.query("#action-adhoc")

    @pytest.mark.asyncio
    async def test_untitled_chat_in_project_root(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                assert self._location_ids(app)[:2] == ["cl-root", "cl-scratch"]
                await pilot.press("enter")  # project-root is first
                await pilot.pause()
                target = app._launch_target
                assert target is not None
                assert target.tmux_name == "test-proj/chat-1"
                assert target.session_type == "chat"
                assert target.working_dir == Path("/fake/repo")
                assert target.session_id is not None

    @pytest.mark.asyncio
    async def test_titled_chat_in_scratch(self) -> None:
        with _patch_git_info(sessions=["test-proj/chat-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot, "quick q")
                listing = app.query_one("#chat-location-list", ListView)
                listing.index = 1
                await pilot.press("enter")
                await pilot.pause()
                target = app._launch_target
                assert target is not None
                assert target.tmux_name == "test-proj/quick-q"
                assert target.working_dir.parts[-2:] == ("chats", "test-proj")
                assert target.working_dir.is_dir()

    @pytest.mark.asyncio
    async def test_worktrees_follow_root_and_temp_most_recent_first(
        self, tmp_path: Path
    ) -> None:
        wt_root = tmp_path / "test-proj"
        old, new = wt_root / "20260101-old", wt_root / "20260102-new"
        recent = datetime(2026, 11, 20, tzinfo=timezone.utc)
        stale = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def sessions(path: Path) -> list[ClaudeSession]:
            # The older worktree was used last.
            if path == old:
                return [_make_claude_session("o", cwd=old, last_activity=recent)]
            if path == new:
                return [_make_claude_session("n", cwd=new, last_activity=stale)]
            return []

        with _patch_git_info(
            worktrees=[old, new], worktree_root=wt_root, claude_sessions_fn=sessions
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                ids = self._location_ids(app)
                assert [app._chat_locations[i] for i in ids[2:]] == [old, new]
                listing = app.query_one("#chat-location-list", ListView)
                listing.index = 2
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.working_dir == old

    @pytest.mark.asyncio
    async def test_slash_filters_worktrees_by_name(self, tmp_path: Path) -> None:
        wt_root = tmp_path / "test-proj"
        a, b = wt_root / "20260101-alpha", wt_root / "20260102-beta"
        with _patch_git_info(worktrees=[a, b], worktree_root=wt_root):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("slash")
                await pilot.press(*"alp")
                await pilot.pause()
                await pilot.pause()
                shown = [app._chat_locations.get(i) for i in self._location_ids(app)]
                assert a in shown and b not in shown
                # root and temp are always offered
                assert self._location_ids(app)[:2] == ["cl-root", "cl-scratch"]
                await pilot.press("escape")
                await pilot.pause()
                assert app._chat_filter_query == ""
                assert b in [
                    app._chat_locations.get(i) for i in self._location_ids(app)
                ]
                assert app.focused is app.query_one("#chat-location-list")

    @pytest.mark.asyncio
    async def test_no_name_match_says_so(self, tmp_path: Path) -> None:
        wt_root = tmp_path / "test-proj"
        with _patch_git_info(
            worktrees=[wt_root / "20260101-alpha"], worktree_root=wt_root
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("slash")
                await pilot.press(*"zzz")
                await pilot.pause()
                await pilot.pause()
                labels = app.query_one("#chat-location-list").query(Static)
                assert any("no matching worktrees" in str(w.render()) for w in labels)

    @pytest.mark.asyncio
    async def test_s_filters_worktrees_by_transcript_text(self, tmp_path: Path) -> None:
        wt_root = tmp_path / "test-proj"
        a, b = wt_root / "20260101-alpha", wt_root / "20260102-beta"
        hit = SearchHit(
            session=_make_claude_session("x", cwd=b), match_count=1, snippets=()
        )
        with (
            _patch_git_info(worktrees=[a, b], worktree_root=wt_root),
            patch(
                "fujimoto.cli.claude_search.list_session_logs", return_value=[Path("x")]
            ),
            patch(
                "fujimoto.cli.claude_search.iter_hits",
                side_effect=lambda logs, matcher, is_cancelled: iter([(1, (hit,))]),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("s")
                await pilot.press(*"flaky")
                await _settle(
                    app,
                    pilot,
                    lambda: (
                        "mention"
                        in str(app.query_one("#chat-location-status", Static).render())
                    ),
                )
                shown = [app._chat_locations.get(i) for i in self._location_ids(app)]
                assert b in shown and a not in shown
                status = app.query_one("#chat-location-status", Static)
                assert "1 worktree mention" in str(status.render())
                # Enter in the box hands focus to the list, keeping the filter.
                app.query_one("#chat-location-filter", Input).focus()
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is app.query_one("#chat-location-list")
                # Escape on the list drops the filter before leaving the view.
                await pilot.press("escape")
                await pilot.pause()
                assert app._chat_text_matches is None
                assert app._on_chat_location

    @pytest.mark.asyncio
    async def test_short_text_query_asks_for_more(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("s")
                await pilot.press("x")
                await _settle(
                    app,
                    pilot,
                    lambda: (
                        "at least"
                        in str(app.query_one("#chat-location-status", Static).render())
                    ),
                )
                status = app.query_one("#chat-location-status", Static)
                assert "at least" in str(status.render())

    @pytest.mark.asyncio
    async def test_stale_text_result_is_dropped(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                app._apply_chat_text_search(-1, "q", {Path("/x")}, 1)
                assert app._chat_text_matches is None

    @pytest.mark.asyncio
    async def test_pending_text_scan_is_cancelled_by_escape_and_teardown(
        self,
    ) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("s")
                await pilot.press(*"ab")
                assert app._chat_debounce is not None
                await pilot.press("escape")  # in the box: clears the filter
                await pilot.pause()
                assert app._chat_debounce is None
                await pilot.press("s")
                await pilot.press(*"ab")
                assert app._chat_debounce is not None
                await app._show_home()
                assert app._chat_debounce is None
                assert not app._on_chat_location

    @pytest.mark.asyncio
    async def test_chat_filter_helpers_are_inert_off_the_picker(self) -> None:
        """A refresh queued just before the view went away must not fail."""
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                await app._refresh_chat_locations()
                app._open_chat_filter("name")
                assert not app.query("#chat-location-filter")

    @pytest.mark.asyncio
    async def test_escape_leaves_for_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("escape")
                await pilot.pause()
                assert not app._on_chat_location
                assert app.query("#home-list")

    @pytest.mark.asyncio
    async def test_up_down_in_filter_move_the_list(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_locations(app, pilot)
                await pilot.press("slash")
                await pilot.press("down")
                assert app.query_one("#chat-location-list", ListView).index == 1
                await pilot.press("up")
                assert app.query_one("#chat-location-list", ListView).index == 0


class TestChatRows:
    """Chats on the home screen and in the session menu."""

    @pytest.mark.asyncio
    async def test_running_chat_in_root(self) -> None:
        with _patch_git_info(
            sessions=["test-proj/ask"],
            session_paths={"test-proj/ask": Path("/fake/repo")},
            open_sessions={"test-proj/ask": _chat_record("/fake/repo")},
        ):
            app = SessionApp()
            async with app.run_test():
                info = app._session_map["ch-test-proj--ask"]
                assert info.session_type == "chat"
                label = app.query_one("#ch-test-proj--ask").query_one(Label)
                assert f"({ICON_CHAT} project-root)" in str(label.render())

    @pytest.mark.asyncio
    async def test_chat_in_worktree_and_temp(self, tmp_path: Path) -> None:
        wt_root = tmp_path / "test-proj"
        wt = wt_root / "20260101-x"
        temp = tmp_path / "fujimoto-chat-1"
        temp.mkdir()
        with _patch_git_info(
            worktrees=[wt],
            worktree_root=wt_root,
            sessions=["test-proj/in-wt"],
            session_paths={"test-proj/in-wt": wt},
            open_sessions={
                "test-proj/in-wt": _chat_record(wt),
                "test-proj/scratch": _chat_record(temp, stop_kind=StopKind.STOPPED),
            },
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                text = _list_text(app)
                assert f"({ICON_CHAT} 20260101-x)" in text
                assert f"({ICON_CHAT} scratch)" in text
                # The worktree itself is still an inactive worktree row.
                assert "wt-20260101-x" in app._session_map
                await pilot.press("slash")
                await pilot.press(*"scratch")
                await pilot.pause()
                assert list(app._session_map) == ["ch-test-proj--scratch"]

    @pytest.mark.asyncio
    async def test_temp_chat_transcript_gives_state(self, tmp_path: Path) -> None:
        temp = tmp_path / "fujimoto-chat-1"
        temp.mkdir()
        cs = _make_claude_session("tttt", SessionState.WORKING, cwd=temp)
        with _patch_git_info(
            sessions=["test-proj/scratch"],
            session_paths={"test-proj/scratch": temp},
            open_sessions={"test-proj/scratch": _chat_record(temp)},
            claude_sessions_fn=lambda p: [cs] if p == temp else [],
        ):
            app = SessionApp()
            async with app.run_test():
                info = app._session_map["ch-test-proj--scratch"]
                assert info.claude_state == SessionState.WORKING

    @staticmethod
    async def _open_menu(app: SessionApp, pilot, item_id: str) -> list[str]:  # noqa: ANN001
        home = app.query_one("#home-list", ListView)
        home.index = next(i for i, c in enumerate(home.children) if c.id == item_id)
        await pilot.press("enter")
        await pilot.pause()
        return [c.id or "" for c in app.query_one("#session-actions").children]

    @pytest.mark.asyncio
    async def test_running_chat_menu(self) -> None:
        cs = _make_claude_session("aaaa")
        with _patch_git_info(
            sessions=["test-proj/ask"],
            session_paths={"test-proj/ask": Path("/fake/repo")},
            open_sessions={
                "test-proj/ask": _chat_record("/fake/repo", claude_session_id="aaaa")
            },
            claude_sessions_fn=lambda _p: [cs],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._open_menu(app, pilot, "ch-test-proj--ask")
                assert ids[0] == "sa-connect"
                assert "sa-fork" not in ids
                assert "sa-resume-picker" not in ids
                assert "sa-finish" not in ids
                assert {"sa-viewlog", "sa-rename", "sa-park", "sa-stop"} <= set(ids)
                info = str(app.query_one(".session-info", Static).render())
                assert info.startswith("chat | active")
                assert f"{ICON_CHAT} project-root" in info

    @pytest.mark.asyncio
    async def test_stopped_chat_resumes_its_conversation(self) -> None:
        newer = _make_claude_session("nnnn")
        mine = _make_claude_session("mmmm")
        record = _chat_record(
            "/fake/repo", claude_session_id="mmmm", stop_kind=StopKind.STOPPED
        )
        with _patch_git_info(
            open_sessions={"test-proj/ask": record},
            claude_sessions_fn=lambda _p: [newer, mine],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._open_menu(app, pilot, "ch-test-proj--ask")
                assert ids[:2] == ["sa-resume-chat", "sa-launch"]
                await pilot.press("enter")
                await pilot.pause()
                target = app._launch_target
                assert target is not None
                assert target.tmux_name == "test-proj/ask"
                assert target.session_type == "chat"
                assert target.resume_session_id == "mmmm"

    @pytest.mark.asyncio
    async def test_stopped_chat_new_conversation(self) -> None:
        record = _chat_record("/fake/repo", stop_kind=StopKind.STOPPED)
        with _patch_git_info(open_sessions={"test-proj/ask": record}):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._open_menu(app, pilot, "ch-test-proj--ask")
                assert ids[0] == "sa-launch"
                await pilot.press("enter")
                await pilot.pause()
                target = app._launch_target
                assert target is not None
                assert target.resume_session_id is None
                assert target.session_id is not None

    @pytest.mark.asyncio
    async def test_chat_log_opens_its_own_transcript(self) -> None:
        newer = _make_claude_session("nnnn")
        mine = _make_claude_session("mmmm")
        record = _chat_record(
            "/fake/repo", claude_session_id="mmmm", stop_kind=StopKind.STOPPED
        )
        with (
            _patch_git_info(
                open_sessions={"test-proj/ask": record},
                claude_sessions_fn=lambda _p: [newer, mine],
            ),
            patch.object(SessionApp, "_show_session_log") as show,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_menu(app, pilot, "ch-test-proj--ask")
                await app._show_log_picker(app._session_map["ch-test-proj--ask"])
                assert show.call_args.args[0].session_id == "mmmm"


class TestPreviousChats:
    """Terminated chats stay listed under *previous sessions*."""

    @pytest.fixture(autouse=True)
    def _no_prune(self):
        """The test project root (`/fake/repo`) doesn't exist on disk."""
        from fujimoto import chats

        with patch("fujimoto.cli.chats.prune", side_effect=chats.list_chats):
            yield

    @staticmethod
    def _meta(name: str, cwd: Path | str, claude_session_id: str | None = None) -> None:
        from fujimoto import chats

        chats.record_open(
            name,
            project="test-proj",
            cwd=Path(cwd),
            claude_session_id=claude_session_id,
        )

    @staticmethod
    async def _select(app: SessionApp, pilot, item_id: str) -> list[str]:  # noqa: ANN001
        home = app.query_one("#home-list", ListView)
        home.index = next(i for i, c in enumerate(home.children) if c.id == item_id)
        await pilot.press("enter")
        await pilot.pause()
        return [c.id or "" for c in app.query_one("#session-actions").children]

    @pytest.mark.asyncio
    async def test_terminated_chat_with_a_transcript_stays(self) -> None:
        from fujimoto import chats

        cs = _make_claude_session("mmmm")
        self._meta("test-proj/ask", "/fake/repo", claude_session_id="mmmm")
        with (
            _patch_git_info(
                sessions=["test-proj/ask"],
                session_paths={"test-proj/ask": Path("/fake/repo")},
                open_sessions={
                    "test-proj/ask": _chat_record(
                        "/fake/repo", claude_session_id="mmmm"
                    )
                },
                claude_sessions_fn=lambda _p: [cs],
            ),
            patch("fujimoto.cli.kill_session"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._select(app, pilot, "ch-test-proj--ask")
                listing = app.query_one("#session-actions", ListView)
                listing.index = ids.index("sa-terminate")
                with patch.object(app, "_init_git_info"):
                    await pilot.press("enter")
                    await pilot.pause()
        meta = chats.get("test-proj/ask", "test-proj")
        assert meta is not None and meta.closed
        assert meta.claude_session_id == "mmmm"

    @pytest.mark.asyncio
    async def test_terminate_from_ctrl_a_x_prompt_keeps_a_chat_that_spoke(
        self,
    ) -> None:
        """The prompt's row has no conversation id; the chat's own file does.

        The bug: the id came only from the row, so a chat ended with
        `Ctrl-A x` always looked silent and was forgotten.
        """
        from fujimoto import chats
        from fujimoto.cli import get_chat_scratch_dir

        scratch = get_chat_scratch_dir("test-proj")
        cs = _make_claude_session("mmmm", cwd=scratch)
        self._meta("test-proj/ask", scratch, claude_session_id="mmmm")
        target = LaunchTarget("test-proj", scratch, "test-proj/ask", "chat")
        with (
            _patch_git_info(claude_sessions_fn=lambda p: [cs] if p == scratch else []),
            patch("fujimoto.cli.kill_session"),
        ):
            app = SessionApp(pending_close=target)
            async with app.run_test() as pilot:
                await pilot.pause()
                assert app.query("#terminate-prompt")
                with patch.object(app, "_init_git_info"):
                    await pilot.press("enter")  # Terminate is highlighted
                    await pilot.pause()
        meta = chats.get("test-proj/ask", "test-proj")
        assert meta is not None and meta.closed
        assert meta.claude_session_id == "mmmm"

    @pytest.mark.asyncio
    async def test_registry_id_wins_for_a_cleared_chat(self) -> None:
        """After `/clear` the running conversation is a new one."""
        from fujimoto.claude.live import LiveSession

        self._meta("test-proj/ask", "/fake/repo", claude_session_id="old")
        live = LiveSession(
            pid=1,
            session_id="new",
            cwd=None,
            peer_name=None,
            status=None,
            tmux_session="test-proj/ask",
        )
        with _patch_git_info(live_sessions=[live]):
            app = SessionApp()
            async with app.run_test():
                info = SessionInfo(
                    name="ask",
                    session_type="chat",
                    project="test-proj",
                    path=Path("/fake/repo"),
                    tmux_session="test-proj/ask",
                    is_active=True,
                    branch="",
                )
                assert app._chat_conversation(info) == "new"
                info.tmux_session = "test-proj/unknown"
                assert app._chat_conversation(info) is None

    @pytest.mark.asyncio
    async def test_terminated_chat_that_never_spoke_is_forgotten(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import chats
        from fujimoto.cli import get_chat_scratch_dir

        scratch = get_chat_scratch_dir("test-proj")
        (scratch / "ask").mkdir()
        self._meta("test-proj/ask", scratch)
        with (
            _patch_git_info(
                sessions=["test-proj/ask"],
                session_paths={"test-proj/ask": scratch},
                open_sessions={"test-proj/ask": _chat_record(scratch)},
            ),
            patch("fujimoto.cli.kill_session"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._select(app, pilot, "ch-test-proj--ask")
                listing = app.query_one("#session-actions", ListView)
                listing.index = ids.index("sa-terminate")
                with patch.object(app, "_init_git_info"):
                    await pilot.press("enter")
                    await pilot.pause()
        assert chats.get("test-proj/ask", "test-proj") is None
        assert not (scratch / "ask").exists()

    @pytest.mark.asyncio
    async def test_previous_section_mixes_worktrees_chats_and_conversations(
        self, tmp_path: Path
    ) -> None:
        from datetime import timedelta

        now = datetime.now(tz=timezone.utc)
        wt_root = tmp_path / "test-proj"
        wt = wt_root / "20260101-old"
        chat_cs = _make_claude_session("chat-c", last_activity=now)
        wt_cs = _make_claude_session(
            "wt-c", cwd=wt, last_activity=now - timedelta(days=2)
        )
        root_cs = _make_claude_session("root-c", last_activity=now - timedelta(days=1))
        self._meta("test-proj/ask", "/fake/repo", claude_session_id="chat-c")
        from fujimoto import chats

        chats.mark_closed("test-proj/ask", "test-proj", None)

        def sessions(path: Path) -> list[ClaudeSession]:
            return [wt_cs] if path == wt else [chat_cs, root_cs]

        with _patch_git_info(
            worktrees=[wt], worktree_root=wt_root, claude_sessions_fn=sessions
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                text = _list_text(app)
                assert "previous sessions" in text
                assert "inactive worktrees" not in text
                assert "previous claude sessions" not in text
                assert f"⚫ ask  ({ICON_CHAT} project-root)" in text
                ids = [c.id for c in app.query_one("#home-list", ListView).children]
                order = [
                    i
                    for i in ids
                    if i in ("ch-test-proj--ask", "cs-root-c", "wt-20260101-old")
                ]
                # Most recently used first; the chat's own conversation is not
                # listed again as a root conversation.
                assert order == ["ch-test-proj--ask", "cs-root-c", "wt-20260101-old"]
                assert "cs-chat-c" not in ids
                # `/` reaches previous chats too.
                await pilot.press("slash")
                await pilot.press(*"ask")
                await pilot.pause()
                assert "ch-test-proj--ask" in app._session_map

    @pytest.mark.asyncio
    async def test_previous_chat_menu_and_resume(self) -> None:
        from fujimoto import chats

        cs = _make_claude_session("mmmm")
        self._meta("test-proj/ask", "/fake/repo", claude_session_id="mmmm")
        chats.mark_closed("test-proj/ask", "test-proj", None)
        with _patch_git_info(claude_sessions_fn=lambda _p: [cs]):
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._select(app, pilot, "ch-test-proj--ask")
                assert ids[:2] == ["sa-resume-chat", "sa-launch"]
                assert "sa-remove-chat" in ids
                assert "sa-rename" not in ids
                assert "sa-terminate" not in ids
                await pilot.press("enter")
                await pilot.pause()
                target = app._launch_target
                assert target is not None
                assert (target.tmux_name, target.session_type) == (
                    "test-proj/ask",
                    "chat",
                )
                assert target.resume_session_id == "mmmm"

    @pytest.mark.asyncio
    async def test_remove_from_list_keeps_files(self) -> None:
        from fujimoto import chats
        from fujimoto.cli import get_chat_scratch_dir

        scratch = get_chat_scratch_dir("test-proj")
        files = scratch / "ask"
        files.mkdir()
        (files / "notes.md").write_text("x")
        self._meta("test-proj/ask", scratch, claude_session_id="mmmm")
        chats.mark_closed("test-proj/ask", "test-proj", None)
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                ids = await self._select(app, pilot, "ch-test-proj--ask")
                app.query_one("#session-actions", ListView).index = ids.index(
                    "sa-remove-chat"
                )
                with patch.object(app, "notify") as notify:
                    await pilot.press("enter")
                    await pilot.pause()
                assert str(files) in notify.call_args.args[0]
                assert "ch-test-proj--ask" not in app._session_map
        assert chats.get("test-proj/ask", "test-proj") is None
        assert (files / "notes.md").exists()

    @pytest.mark.asyncio
    async def test_filter_hides_a_non_matching_previous_chat(self) -> None:
        from fujimoto import chats

        self._meta("test-proj/ask", "/fake/repo", claude_session_id="c")
        chats.mark_closed("test-proj/ask", "test-proj", None)
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.press(*"zzz")
                await pilot.pause()
                assert "ch-test-proj--ask" not in app._session_map

    @pytest.mark.asyncio
    async def test_forgetting_chats_outside_scratch_or_without_files(self) -> None:
        from fujimoto import chats
        from fujimoto.cli import get_chat_scratch_dir

        scratch = get_chat_scratch_dir("test-proj")
        self._meta("test-proj/root", "/fake/repo")
        self._meta("test-proj/bare", scratch)
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                for name, path in (("root", Path("/fake/repo")), ("bare", scratch)):
                    info = SessionInfo(
                        name=name,
                        session_type="chat",
                        project="test-proj",
                        path=path,
                        tmux_session=f"test-proj/{name}",
                        is_active=False,
                        branch="",
                    )
                    assert app._forget_chat(info) is None
        assert chats.list_chats("test-proj") == []

    @pytest.mark.asyncio
    async def test_closed_chat_name_is_not_reused(self) -> None:
        from fujimoto import chats

        self._meta("test-proj/chat-1", "/fake/repo", claude_session_id="c")
        chats.mark_closed("test-proj/chat-1", "test-proj", None)
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert "test-proj/chat-1" in app._taken_session_names()

    @pytest.mark.asyncio
    async def test_conversation_row_of_a_chat_resumes_as_the_chat(self) -> None:
        from fujimoto import chats

        self._meta("test-proj/ask", "/fake/repo", claude_session_id="mmmm")
        chats.mark_closed("test-proj/ask", "test-proj", None)
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert app._resume_target(
                    "test-proj", Path("/fake/repo"), None, "mmmm"
                ) == ("test-proj/ask", "chat")

    @pytest.mark.asyncio
    async def test_stopped_session_owns_its_conversation(self) -> None:
        record = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            claude_session_id="dddd",
            stop_kind=StopKind.STOPPED,
        )
        with _patch_git_info(open_sessions={"test-proj/mine": record}):
            app = SessionApp()
            async with app.run_test():
                assert app._resume_target(
                    "test-proj", Path("/fake/repo"), None, "dddd"
                ) == ("test-proj/mine", "direct")

    @pytest.mark.asyncio
    async def test_transcript_search_covers_chat_dirs(self) -> None:
        from fujimoto.cli import get_chat_scratch_dir

        scratch = get_chat_scratch_dir("test-proj")
        self._meta("test-proj/ask", scratch, claude_session_id="c")
        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.claude_search.list_session_logs", return_value=[]
            ) as logs,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.press(*"hello")
                await _settle(app, pilot, lambda: logs.called)
                assert scratch in logs.call_args.args[1]


class TestSessionAppSessionActions:
    @pytest.mark.asyncio
    async def test_shows_submenu_for_active_worktree(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate past create options and separator to active worktree
                for _ in range(10):
                    await pilot.press("down")
                # Find the worktree item and select it
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#session-actions")) > 0

    @pytest.mark.asyncio
    async def test_connect_exits_with_target(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # "Connect" is the first option
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None

    @pytest.mark.asyncio
    async def test_terminate_kills_session(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]),
            patch("fujimoto.cli.kill_session") as mock_kill,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-terminate":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                mock_kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_inactive_worktree_shows_launch(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#session-actions")) > 0
                # No previous sessions → Resume hidden, Launch is first
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None

    @pytest.mark.asyncio
    async def test_cancel_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Navigate to cancel (last item)
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_resume_picker_shown_for_active_worktree(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        fake_session = ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title=None,
            first_prompt=None,
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _path: [fake_session],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-resume-picker" in action_ids

    @pytest.mark.asyncio
    async def test_resume_picker_shown_for_inactive_worktree(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        fake_session = ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title=None,
            first_prompt=None,
        )
        with _patch_git_info(
            worktrees=[wt],
            claude_sessions_fn=lambda _path: [fake_session],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-resume-picker" in action_ids

    @pytest.mark.asyncio
    async def test_resume_picker_hidden_when_no_previous_sessions(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-resume-picker" not in action_ids

    @pytest.mark.asyncio
    async def test_resume_picker_sets_launch_target(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        fake_session = ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title="My test session",
            first_prompt="Add resume session picker to worktree menu",
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _path: [fake_session],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # With a single previous session, the picker is skipped and the
                # session launches directly.
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-resume-picker":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target[4] == fake_session.session_id
                # Active worktree → direct-N name, not the worktree name
                assert app._launch_target[2].startswith("test-proj/session-")
                # Working dir comes from cs.cwd, not session.path
                assert app._launch_target[1] == fake_session.cwd

    @pytest.mark.asyncio
    async def test_resume_picker_inactive_worktree_uses_worktree_session_name(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        fake_session = ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title="My test session",
            first_prompt="Fix the bug",
        )
        # No active sessions → worktree is inactive
        with _patch_git_info(
            worktrees=[wt],
            claude_sessions_fn=lambda _path: [fake_session],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # "Resume previous session" is the first option for inactive worktrees.
                # Single previous session → auto-launch, no picker.
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target[4] == fake_session.session_id
                # Inactive worktree → reuse the worktree's session name
                assert app._launch_target[2] == "test-proj/20260309-test"
                # Working dir is cs.cwd
                assert app._launch_target[1] == fake_session.cwd

    @pytest.mark.asyncio
    async def test_resume_picker_cancel_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        fake_session = ClaudeSession(
            jsonl_path=wt / "session.jsonl",
            session_id="abc12345-def6-7890-abcd-ef1234567890",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc),
            title=None,
            first_prompt=None,
        )
        fake_session_2 = ClaudeSession(
            jsonl_path=wt / "session-2.jsonl",
            session_id="bcd23456-ef78-9012-bcde-f23456789012",
            state=SessionState.IDLE,
            last_entry_type=EntryType.ASSISTANT,
            stop_reason=StopReason.END_TURN,
            cwd=wt,
            git_branch="worktree/20260309-test",
            last_activity=datetime(2026, 3, 8, 12, 0, 0, tzinfo=timezone.utc),
            title=None,
            first_prompt=None,
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _path: [fake_session, fake_session_2],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-resume-picker":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Two sessions → picker shown
                assert len(app.query("#resume-picker")) > 0
                # Navigate to cancel (past both sessions) and press enter
                picker = app.query_one("#resume-picker", ListView)
                for i, item in enumerate(picker.children):
                    if item.id == "rp-cancel":
                        picker.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_direct_session_has_no_finish(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Should show session-actions but no "Finish" option
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-finish" not in action_ids
                assert "sa-connect" in action_ids
                assert "sa-terminate" in action_ids


class TestSessionAppOpenTerminal:
    @pytest.mark.asyncio
    async def test_open_terminal_in_session_actions(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-terminal" in action_ids

    @pytest.mark.asyncio
    async def test_open_terminal_shows_mode_submenu(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-terminal":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                mode_list = app.query_one("#terminal-mode-list", ListView)
                ids = [c.id for c in mode_list.children]
                assert ids == ["term-this", "term-window", "term-cancel"]

    async def _navigate_to_terminal_mode(self, pilot: object, app: SessionApp) -> None:
        home_list = app.query_one("#home-list", ListView)
        for i, item in enumerate(home_list.children):
            if item.id == "ds-test-proj--direct-1":
                home_list.index = i
                break
        await pilot.press("enter")  # type: ignore[attr-defined]
        await pilot.pause()  # type: ignore[attr-defined]
        actions = app.query_one("#session-actions", ListView)
        for i, item in enumerate(actions.children):
            if item.id == "sa-terminal":
                actions.index = i
                break
        await pilot.press("enter")  # type: ignore[attr-defined]
        await pilot.pause()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_term_window_calls_open_terminal_and_returns_to_actions(
        self,
    ) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._navigate_to_terminal_mode(pilot, app)
                mode_list = app.query_one("#terminal-mode-list", ListView)
                for i, item in enumerate(mode_list.children):
                    if item.id == "term-window":
                        mode_list.index = i
                        break
                with patch("fujimoto.cli.open_terminal") as mock_open:
                    await pilot.press("enter")
                    await pilot.pause()
                    mock_open.assert_called_once()
                    # Returned to the session actions menu, not home.
                    assert len(app.query("#session-actions")) > 0
                    assert len(app.query("#terminal-mode-list")) == 0

    @pytest.mark.asyncio
    async def test_term_window_error_shows_error(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._navigate_to_terminal_mode(pilot, app)
                mode_list = app.query_one("#terminal-mode-list", ListView)
                for i, item in enumerate(mode_list.children):
                    if item.id == "term-window":
                        mode_list.index = i
                        break
                with patch(
                    "fujimoto.cli.open_terminal",
                    side_effect=OSError("osascript not found"),
                ):
                    await pilot.press("enter")
                    await pilot.pause()
                    assert len(app.query("#terminal-mode-list")) == 0
                    assert len(app.query("#home-list")) == 0

    @pytest.mark.asyncio
    async def test_term_this_runs_shell_subprocess_and_returns_to_actions(
        self,
    ) -> None:
        import contextlib

        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._navigate_to_terminal_mode(pilot, app)
                mode_list = app.query_one("#terminal-mode-list", ListView)
                for i, item in enumerate(mode_list.children):
                    if item.id == "term-this":
                        mode_list.index = i
                        break
                with (
                    patch("fujimoto.cli.subprocess.run", return_value=None) as mock_run,
                    patch.object(
                        SessionApp, "suspend", return_value=contextlib.nullcontext()
                    ),
                    patch.dict("os.environ", {"SHELL": "/bin/zsh"}),
                ):
                    await pilot.press("enter")
                    await pilot.pause()
                    mock_run.assert_called_once()
                    args, kwargs = mock_run.call_args
                    assert args[0] == ["/bin/zsh"]
                    assert kwargs["cwd"] is not None
                assert len(app.query("#session-actions")) > 0
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_term_this_shell_error_shows_error(self) -> None:
        import contextlib

        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._navigate_to_terminal_mode(pilot, app)
                mode_list = app.query_one("#terminal-mode-list", ListView)
                for i, item in enumerate(mode_list.children):
                    if item.id == "term-this":
                        mode_list.index = i
                        break
                with (
                    patch(
                        "fujimoto.cli.subprocess.run",
                        side_effect=OSError("shell missing"),
                    ),
                    patch.object(
                        SessionApp, "suspend", return_value=contextlib.nullcontext()
                    ),
                ):
                    await pilot.press("enter")
                    await pilot.pause()
                    assert len(app.query("#session-actions")) == 0
                    assert len(app.query("#terminal-mode-list")) == 0

    @pytest.mark.asyncio
    async def test_term_cancel_returns_to_session_actions(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._navigate_to_terminal_mode(pilot, app)
                mode_list = app.query_one("#terminal-mode-list", ListView)
                for i, item in enumerate(mode_list.children):
                    if item.id == "term-cancel":
                        mode_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#session-actions")) > 0
                assert len(app.query("#terminal-mode-list")) == 0


class TestSessionAppOpenVscode:
    @pytest.mark.asyncio
    async def test_open_vscode_in_session_actions(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                action_ids = [child.id for child in actions.children]
                assert "sa-vscode" in action_ids

    @pytest.mark.asyncio
    async def test_open_vscode_calls_open_vscode(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-vscode":
                        actions.index = i
                        break
                with patch("fujimoto.cli.open_vscode") as mock_open:
                    await pilot.press("enter")
                    await pilot.pause()
                    mock_open.assert_called_once()
                    # Should stay on session actions menu
                    assert len(app.query("#session-actions")) > 0

    @pytest.mark.asyncio
    async def test_open_vscode_error_shows_error(self) -> None:
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "ds-test-proj--direct-1":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-vscode":
                        actions.index = i
                        break
                with patch(
                    "fujimoto.cli.open_vscode",
                    side_effect=OSError("'code' CLI not found"),
                ):
                    await pilot.press("enter")
                    await pilot.pause()
                    # Error view: no session-actions, no home-list
                    assert len(app.query("#session-actions")) == 0
                    assert len(app.query("#home-list")) == 0


class TestSessionAppRename:
    @pytest.mark.asyncio
    async def test_rename_shows_input(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Navigate to Rename option
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-rename":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#rename-input")) > 0

    @pytest.mark.asyncio
    async def test_rename_calls_tmux_rename(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]),
            patch("fujimoto.cli.rename_session") as mock_rename,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-rename":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Clear and type new name
                rename_input = app.query_one("#rename-input", Input)
                rename_input.value = "new-name"
                await pilot.press("enter")
                await pilot.pause()
                mock_rename.assert_called_once_with(
                    "test-proj/20260309-test", "test-proj/new-name"
                )
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_rename_same_name_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]),
            patch("fujimoto.cli.rename_session") as mock_rename,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-rename":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Submit with same name (default value)
                await pilot.press("enter")
                await pilot.pause()
                mock_rename.assert_not_called()
                assert len(app.query("#home-list")) > 0


class TestSessionAppFinishFlow:
    @pytest.mark.asyncio
    async def test_finish_shows_options_for_unmerged(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=["abc fix"]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Navigate to "Finish"
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#finish-list")) > 0
                finish_list = app.query_one("#finish-list", ListView)
                action_ids = [child.id for child in finish_list.children]
                assert "finish-pr" in action_ids
                assert "finish-cherry-pick" in action_ids
                assert "finish-discard" in action_ids

    @pytest.mark.asyncio
    async def test_finish_shows_delete_for_merged(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=[]),
            patch("fujimoto.cli.is_branch_merged", return_value=True),
            patch("fujimoto.cli.has_remote_branch", return_value=True),
            patch("fujimoto.cli.read_session_meta", return_value={}),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                finish_list = app.query_one("#finish-list", ListView)
                action_ids = [child.id for child in finish_list.children]
                assert "finish-delete" in action_ids
                assert "finish-delete-remote" in action_ids

    @pytest.mark.asyncio
    async def test_discard_shows_confirmation(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=["abc fix"]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Select "Discard & Delete"
                finish_list = app.query_one("#finish-list", ListView)
                for i, item in enumerate(finish_list.children):
                    if item.id == "finish-discard":
                        finish_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#confirm-list")) > 0

    @pytest.mark.asyncio
    async def test_confirm_delete_removes_worktree(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=[]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
            patch("fujimoto.cli.remove_worktree") as mock_remove,
            patch("fujimoto.cli.delete_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                finish_list = app.query_one("#finish-list", ListView)
                for i, item in enumerate(finish_list.children):
                    if item.id == "finish-discard":
                        finish_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Confirm delete
                await pilot.press("enter")
                await pilot.pause()
                mock_remove.assert_called_once()

    @pytest.mark.asyncio
    async def test_confirm_cancel_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=[]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                finish_list = app.query_one("#finish-list", ListView)
                for i, item in enumerate(finish_list.children):
                    if item.id == "finish-discard":
                        finish_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Cancel
                await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_push_and_pr(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=["abc fix"]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
            patch("fujimoto.cli.push_branch") as mock_push,
            patch("fujimoto.cli.create_session_with_command") as mock_pr_session,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Select "Push & Create PR"
                await pilot.press("enter")
                await pilot.pause()
                mock_push.assert_called_once()
                mock_pr_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_cherry_pick_and_delete(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=["abc fix"]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch(
                "fujimoto.cli.read_session_meta",
                return_value={"base_branch": "main"},
            ),
            patch("fujimoto.cli.cherry_pick_branch") as mock_cherry,
            patch("fujimoto.cli.remove_worktree") as mock_remove,
            patch("fujimoto.cli.delete_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Select "Cherry-pick to main"
                finish_list = app.query_one("#finish-list", ListView)
                for i, item in enumerate(finish_list.children):
                    if item.id == "finish-cherry-pick":
                        finish_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                mock_cherry.assert_called_once()
                mock_remove.assert_called_once()

    @pytest.mark.asyncio
    async def test_finish_cancel_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.get_unpushed_commits", return_value=[]),
            patch("fujimoto.cli.is_branch_merged", return_value=False),
            patch("fujimoto.cli.has_remote_branch", return_value=False),
            patch("fujimoto.cli.read_session_meta", return_value={}),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, item in enumerate(home_list.children):
                    if item.id == "wt-20260309-test":
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                for i, item in enumerate(actions.children):
                    if item.id == "sa-finish":
                        actions.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Navigate to Cancel
                finish_list = app.query_one("#finish-list", ListView)
                for i, item in enumerate(finish_list.children):
                    if item.id == "finish-cancel":
                        finish_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#home-list")) > 0


class TestSessionAppCreateFlow:
    @pytest.mark.asyncio
    async def test_navigate_to_create_form(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Create new"
                await pilot.pause()
                assert len(app.query("#title-input")) > 0

    @pytest.mark.asyncio
    async def test_create_form_empty_title_stays(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Create new"
                await pilot.pause()
                await pilot.press("enter")  # Submit empty title
                await pilot.pause()
                # Should still be on create form
                assert len(app.query("#title-input")) > 0

    @pytest.mark.asyncio
    async def test_escape_from_create_returns_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Create new"
                await pilot.pause()
                await pilot.press("escape")  # Go back
                await pilot.pause()
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_create_always_shows_branch_select(self) -> None:
        with _patch_git_info(current="main", default="main"):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Create new"
                await pilot.pause()
                await pilot.press(*"test-title")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#branch-list")) > 0

    @pytest.mark.asyncio
    async def test_branch_select_always_shows_three_options(self) -> None:
        with _patch_git_info(current="feat/test", default="main"):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Create new"
                await pilot.pause()
                await pilot.press(*"test-title")
                await pilot.press("enter")
                await pilot.pause()
                branch_list = app.query_one("#branch-list", ListView)
                # Default, current, another = 3 items
                assert len(branch_list) == 3

    @pytest.mark.asyncio
    async def test_branch_select_shows_current_even_when_on_default(self) -> None:
        with _patch_git_info(current="main", default="main"):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"test-title")
                await pilot.press("enter")
                await pilot.pause()
                branch_list = app.query_one("#branch-list", ListView)
                # Default, current, another = always 3 items
                assert len(branch_list) == 3

    @pytest.mark.asyncio
    async def test_branch_select_default_with_fetch(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
            patch("fujimoto.cli.fetch_branch") as mock_fetch,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                await pilot.press("enter")  # Select default branch (first option)
                await pilot.pause()
                mock_fetch.assert_called_once_with("main", cwd=None)
                mock_create.assert_called_once()
                # Worktree starts from origin/main, not local main
                assert mock_create.call_args[0][1] == "origin/main"
                assert app._base_branch == "main"
                assert app._start_point == "origin/main"

    @pytest.mark.asyncio
    async def test_branch_select_default_fetch_failure_continues(
        self, tmp_path: Path
    ) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
            patch(
                "fujimoto.cli.fetch_branch",
                side_effect=GitError("no remote"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                # Should still create despite fetch failure, using local branch
                mock_create.assert_called_once()
                assert mock_create.call_args[0][1] == "main"
                assert app._start_point == ""

    @pytest.mark.asyncio
    async def test_branch_select_current(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                await pilot.press("down")  # Move to current branch (second option)
                await pilot.press("enter")
                await pilot.pause()
                mock_create.assert_called_once()
                assert app._base_branch == "feat/test"

    @pytest.mark.asyncio
    async def test_branch_select_other_shows_picker(self) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.list_branches",
                return_value=[
                    "develop",
                    "feat/test",
                    "main",
                    "worktree/20260309-old",
                ],
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                # Move to "Another branch…" (3rd option)
                await pilot.press("down", "down")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#branch-picker-list")) > 0
                # worktree/ branches should be excluded
                branch_list = app.query_one("#branch-picker-list", ListView)
                assert len(branch_list) == 3

    @pytest.mark.asyncio
    async def test_branch_picker_select(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.list_branches",
                return_value=["develop", "feat/test", "main"],
            ),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                await pilot.press("down", "down")  # Another branch
                await pilot.press("enter")
                await pilot.pause()
                # Select "develop" (first in list)
                branch_list = app.query_one("#branch-picker-list", ListView)
                branch_list.index = 0
                await pilot.press("enter")
                await pilot.pause()
                mock_create.assert_called_once()
                assert app._base_branch == "develop"

    @pytest.mark.asyncio
    async def test_branch_picker_filter(self) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.list_branches",
                return_value=["develop", "feat/test", "main", "release/1.0"],
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                await pilot.press("down", "down")  # Another branch
                await pilot.press("enter")
                await pilot.pause()
                # Type filter
                await pilot.press(*"dev")
                await pilot.pause()
                branch_list = app.query_one("#branch-picker-list", ListView)
                assert len(branch_list) == 1

    @pytest.mark.asyncio
    async def test_branch_picker_submit_filter(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="feat/test", default="main"),
            patch(
                "fujimoto.cli.list_branches",
                return_value=["develop", "feat/test", "main"],
            ),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("down", "down")  # Another branch
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"dev")
                await pilot.press("enter")  # Submit filter selects highlighted
                await pilot.pause()
                mock_create.assert_called_once()
                assert app._base_branch == "develop"

    @pytest.mark.asyncio
    async def test_create_stores_session_meta(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="main", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree"),
            patch("fujimoto.cli.store_session_meta") as mock_meta,
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                mock_meta.assert_called_once_with(
                    tmp_path / "new-wt",
                    "main",
                    source_root=Path("/fake/repo"),
                    forked_from_session_id=None,
                    forked_from_worktree=None,
                )

    @pytest.mark.asyncio
    async def test_create_defers_config_to_launch(self, tmp_path: Path) -> None:
        # Project config is applied in main() before launch, not in the create
        # flow — so creating a worktree must not call apply_project_config.
        with (
            _patch_git_info(current="main", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch("fujimoto.cli.create_worktree"),
            patch("fujimoto.cli.store_session_meta"),
            patch("fujimoto.cli.fetch_branch"),
            patch("fujimoto.cli.apply_project_config") as mock_apply,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                mock_apply.assert_not_called()
                assert app._launch_target is not None
                assert app._launch_target[3] == "worktree"


def _fake_claude_session(
    wt: Path,
    session_id: str = "abc12345-def6-7890-abcd-ef1234567890",
    title: str = "Parent session",
    minute: int = 0,
) -> ClaudeSession:
    return ClaudeSession(
        jsonl_path=wt / f"{session_id}.jsonl",
        session_id=session_id,
        state=SessionState.IDLE,
        last_entry_type=EntryType.ASSISTANT,
        stop_reason=StopReason.END_TURN,
        cwd=wt,
        git_branch=f"worktree/{wt.name}",
        last_activity=datetime(2026, 3, 9, 12, minute, 0, tzinfo=timezone.utc),
        title=title,
        first_prompt="Do the thing",
    )


class TestBuildForkSystemPrompt:
    def test_names_both_worktrees_and_the_caveat(self) -> None:
        prompt = _build_fork_system_prompt(
            "test-proj",
            Path("/wt/20260309-fork"),
            Path("/wt/20260101-parent"),
            "worktree/20260101-parent",
        )
        assert "/wt/20260101-parent" in prompt
        assert "/wt/20260309-fork" in prompt
        assert "worktree/20260309-fork" in prompt
        assert "worktree/20260101-parent" in prompt
        assert "uncommitted" in prompt

    def test_survives_unknown_parent(self) -> None:
        prompt = _build_fork_system_prompt("test-proj", Path("/wt/fork"), None, "main")
        assert "different git worktree" in prompt
        assert "None" not in prompt


class TestForkMenuItem:
    """Fork needs a conversation to inherit and a branch to base the tree on."""

    @staticmethod
    def _action_ids(app: SessionApp) -> list[str]:
        return [i.id for i in app.query_one("#session-actions", ListView).children]

    async def _open_actions(self, app: SessionApp, pilot, item_id: str) -> None:
        home_list = app.query_one("#home-list", ListView)
        for i, item in enumerate(home_list.children):
            if item.id == item_id:
                home_list.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    @pytest.mark.asyncio
    async def test_second_item_for_active_worktree(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                ids = self._action_ids(app)
                assert ids[0] == "sa-connect"
                assert ids[1] == "sa-fork"

    @pytest.mark.asyncio
    async def test_second_item_for_inactive_worktree(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                ids = self._action_ids(app)
                assert ids[0] == "sa-resume-picker"
                assert ids[1] == "sa-fork"

    @pytest.mark.asyncio
    async def test_offered_for_direct_session(self, tmp_path: Path) -> None:
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _p: [_fake_claude_session(tmp_path)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "ds-test-proj--direct-1")
                assert "sa-fork" in self._action_ids(app)

    @pytest.mark.asyncio
    async def test_absent_without_previous_sessions(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                assert "sa-fork" not in self._action_ids(app)

    @pytest.mark.asyncio
    async def test_absent_for_claude_session_row(self, tmp_path: Path) -> None:
        cs = _fake_claude_session(tmp_path)
        with _patch_git_info(claude_sessions_fn=lambda _p: [cs]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, f"cs-{cs.session_id}")
                assert "sa-fork" not in self._action_ids(app)


class TestForkFlow:
    async def _start_fork(self, app: SessionApp, pilot, item_id: str) -> None:
        home_list = app.query_one("#home-list", ListView)
        for i, item in enumerate(home_list.children):
            if item.id == item_id:
                home_list.index = i
                break
        await pilot.press("enter")
        await pilot.pause()
        actions = app.query_one("#session-actions", ListView)
        for i, item in enumerate(actions.children):
            if item.id == "sa-fork":
                actions.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    @staticmethod
    async def _pick(app: SessionApp, pilot, list_id: str, item_id: str) -> None:
        lv = app.query_one(list_id, ListView)
        for i, item in enumerate(lv.children):
            if item.id == item_id:
                lv.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    @pytest.mark.asyncio
    async def test_forks_off_parent_branch(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        parent = _fake_claude_session(wt)
        new_wt = tmp_path / "20260309-fork"
        with (
            _patch_git_info(
                sessions=["test-proj/20260309-test"],
                worktrees=[wt],
                claude_sessions_fn=lambda _p: [parent],
            ),
            patch("fujimoto.cli.build_worktree_path", return_value=new_wt),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta") as mock_meta,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                assert len(app.query("#fork-title-input")) > 0
                await pilot.press(*"fork")
                await pilot.press("enter")
                await pilot.pause()
                # Parent branch is the default (first) option.
                assert len(app.query("#fork-branch-list")) > 0
                await self._pick(app, pilot, "#fork-branch-list", "fork-branch-parent")

            mock_create.assert_called_once_with(
                new_wt,
                "worktree/20260309-test",
                "worktree/20260309-fork",
                cwd=None,
            )
            # The worktree dir the TUI listed, not the fake session's cwd.
            parent_path = app._fork_parent_path
            assert parent_path is not None
            assert parent_path.name == "20260309-test"
            mock_meta.assert_called_once_with(
                new_wt,
                "worktree/20260309-test",
                source_root=Path("/fake/repo"),
                forked_from_session_id=parent.session_id,
                forked_from_worktree=parent_path,
            )
            target = app._launch_target
            assert target is not None
            assert target.working_dir == new_wt
            assert target.session_type == "worktree"
            assert target.forked_from_session_id == parent.session_id
            assert target.forked_from_worktree == parent_path
            # A fork is not a resume-in-place.
            assert target.resume_session_id is None

    @pytest.mark.asyncio
    async def test_forks_off_parents_base_branch(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        parent = _fake_claude_session(wt)
        new_wt = tmp_path / "20260309-fork"
        with (
            _patch_git_info(
                sessions=["test-proj/20260309-test"],
                worktrees=[wt],
                claude_sessions_fn=lambda _p: [parent],
            ),
            patch("fujimoto.cli.build_worktree_path", return_value=new_wt),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
            patch(
                "fujimoto.cli.read_session_meta",
                return_value={"base_branch": "develop"},
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await pilot.press(*"fork")
                await pilot.press("enter")
                await pilot.pause()
                await self._pick(app, pilot, "#fork-branch-list", "fork-branch-base")

            assert mock_create.call_args.args[1] == "develop"

    @pytest.mark.asyncio
    async def test_picker_shown_for_multiple_sessions(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        older = _fake_claude_session(wt, session_id="older-1", title="Older", minute=0)
        newer = _fake_claude_session(wt, session_id="newer-2", title="Newer", minute=5)
        new_wt = tmp_path / "20260309-fork"
        with (
            _patch_git_info(
                sessions=["test-proj/20260309-test"],
                worktrees=[wt],
                claude_sessions_fn=lambda _p: [newer, older],
            ),
            patch("fujimoto.cli.build_worktree_path", return_value=new_wt),
            patch("fujimoto.cli.create_worktree"),
            patch("fujimoto.cli.store_session_meta"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await pilot.press(*"fork")
                await pilot.press("enter")
                await pilot.pause()
                await self._pick(app, pilot, "#fork-branch-list", "fork-branch-parent")
                # Two candidates → pick which conversation to fork.
                assert len(app.query("#fork-picker")) > 0
                await self._pick(app, pilot, "#fork-picker", "fp-1")

            target = app._launch_target
            assert target is not None
            assert target.forked_from_session_id == "older-1"

    @pytest.mark.asyncio
    async def test_picker_cancel_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        sessions = [
            _fake_claude_session(wt, session_id="a-1", minute=1),
            _fake_claude_session(wt, session_id="b-2", minute=2),
        ]
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: sessions,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await pilot.press(*"fork")
                await pilot.press("enter")
                await pilot.pause()
                await self._pick(app, pilot, "#fork-branch-list", "fork-branch-parent")
                await self._pick(app, pilot, "#fork-picker", "fp-cancel")
                assert len(app.query("#home-list")) > 0
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_empty_title_stays_on_form(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#fork-title-input")) > 0

    @pytest.mark.asyncio
    async def test_branch_picker_offers_worktree_branches(self, tmp_path: Path) -> None:
        # Plain create hides worktree/* as base candidates; a fork wants them.
        wt = tmp_path / "20260309-test"
        new_wt = tmp_path / "20260309-fork"
        with (
            _patch_git_info(
                sessions=["test-proj/20260309-test"],
                worktrees=[wt],
                claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
            ),
            patch(
                "fujimoto.cli.list_branches",
                return_value=["main", "worktree/20260309-test"],
            ),
            patch("fujimoto.cli.build_worktree_path", return_value=new_wt),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await pilot.press(*"fork")
                await pilot.press("enter")
                await pilot.pause()
                await self._pick(app, pilot, "#fork-branch-list", "fork-branch-other")
                assert set(app._branch_picker_names.values()) == {
                    "main",
                    "worktree/20260309-test",
                }
                await self._pick(app, pilot, "#branch-picker-list", "bp-1")

            assert mock_create.call_args.args[1] == "worktree/20260309-test"

    @pytest.mark.asyncio
    async def test_plain_create_clears_fork_state(self, tmp_path: Path) -> None:
        # A cancelled fork must not turn the next plain create into a fork.
        wt = tmp_path / "20260309-test"
        new_wt = tmp_path / "20260309-plain"
        with (
            _patch_git_info(
                sessions=["test-proj/20260309-test"],
                worktrees=[wt],
                claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
            ),
            patch("fujimoto.cli.build_worktree_path", return_value=new_wt),
            patch("fujimoto.cli.create_worktree"),
            patch("fujimoto.cli.store_session_meta") as mock_meta,
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._start_fork(app, pilot, "wt-20260309-test")
                await app._show_home()
                await pilot.pause()
                await self._pick(app, pilot, "#home-list", "action-create")
                await pilot.press(*"plain")
                await pilot.press("enter")
                await pilot.pause()
                await self._pick(app, pilot, "#branch-list", "branch-current")

            assert mock_meta.call_args.kwargs["forked_from_session_id"] is None
            assert app._launch_target is not None
            assert app._launch_target.forked_from_session_id is None


class TestPendingFork:
    """`Ctrl-A f` detaches and hands the fork to the TUI."""

    @pytest.mark.asyncio
    async def test_opens_fork_flow_for_the_requesting_worktree(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                # The worktree dir the TUI actually listed.
                listed = app._session_map["wt-20260309-test"].path
                app._pending_fork = listed
                await app._open_pending_fork()
                await pilot.pause()
                assert len(app.query("#fork-title-input")) > 0
                assert app._forking is True
                assert app._fork_parent_path == listed
                # Consumed, so a later detach doesn't re-trigger it.
                assert app._pending_fork is None

    @pytest.mark.asyncio
    async def test_no_pending_fork_stays_on_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._open_pending_fork()
                await pilot.pause()
                assert len(app.query("#home-list")) > 0
                assert len(app.query("#fork-title-input")) == 0

    @pytest.mark.asyncio
    async def test_unknown_path_stays_on_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                app._pending_fork = tmp_path / "somewhere-else"
                await app._open_pending_fork()
                await pilot.pause()
                assert len(app.query("#home-list")) > 0
                assert len(app.query("#fork-title-input")) == 0

    @pytest.mark.asyncio
    async def test_errors_when_no_conversation_to_fork(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                app._pending_fork = app._session_map["wt-20260309-test"].path
                await app._open_pending_fork()
                await pilot.pause()
                assert len(app.query("#fork-title-input")) == 0

    def test_constructor_accepts_pending_fork(self, tmp_path: Path) -> None:
        assert SessionApp()._pending_fork is None
        assert SessionApp(pending_fork=tmp_path)._pending_fork == tmp_path


class TestMainPendingFork:
    def _app(self, target: LaunchTarget | None) -> SessionApp:
        app = SessionApp.__new__(SessionApp)
        app._launch_target = target
        return app

    def test_pending_fork_passed_to_next_app(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        app1 = self._app(LaunchTarget("proj", wt, "proj/20260309-test", "worktree"))
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]) as mock_cls,
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value="fork") as mock_take,
        ):
            main()
        mock_take.assert_called_once_with("proj/20260309-test")
        # First app opens normally; the one after the detach opens on the fork.
        assert mock_cls.call_args_list[0].kwargs["pending_fork"] is None
        assert mock_cls.call_args_list[1].kwargs["pending_fork"] == wt

    def test_no_pending_action_leaves_next_app_clean(self, tmp_path: Path) -> None:
        app1 = self._app(LaunchTarget("proj", tmp_path / "wt", "proj/wt", "worktree"))
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]) as mock_cls,
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value=None),
        ):
            main()
        assert mock_cls.call_args_list[1].kwargs["pending_fork"] is None

    def test_derives_session_name_when_not_given(self, tmp_path: Path) -> None:
        # tmux_name is None for a freshly created worktree; the flag is keyed by
        # the name launch_claude_in_tmux would have derived.
        app1 = self._app(
            LaunchTarget("proj", tmp_path / "20260309-new", None, "worktree")
        )
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.session_name", return_value="proj/20260309-new"),
            patch("fujimoto.cli.take_pending_action", return_value=None) as mock_take,
        ):
            main()
        mock_take.assert_called_once_with("proj/20260309-new")


class TestForkHomeMarker:
    @pytest.mark.asyncio
    async def test_fork_worktree_gets_marker(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-fork"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli._is_fork_worktree", return_value=True),
        ):
            app = SessionApp()
            async with app.run_test():
                item = app.query_one("#wt-20260309-fork", ListItem)
                label = item.query_one(Label)
                assert ICON_FORK in str(label.content)
                assert app._session_map["wt-20260309-fork"].is_fork is True

    @pytest.mark.asyncio
    async def test_plain_worktree_has_no_marker(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-plain"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test():
                item = app.query_one("#wt-20260309-plain", ListItem)
                label = item.query_one(Label)
                assert ICON_FORK not in str(label.content)
                assert app._session_map["wt-20260309-plain"].is_fork is False


class TestIsForkWorktree:
    def test_true_when_recorded(self, tmp_path: Path) -> None:
        from fujimoto.cli import _is_fork_worktree
        from fujimoto.config import store_session_meta as real_store

        real_store(tmp_path, "main", forked_from_session_id="abc")
        assert _is_fork_worktree(tmp_path) is True

    def test_false_for_plain_worktree(self, tmp_path: Path) -> None:
        from fujimoto.cli import _is_fork_worktree
        from fujimoto.config import store_session_meta as real_store

        real_store(tmp_path, "main")
        assert _is_fork_worktree(tmp_path) is False

    def test_false_without_meta(self, tmp_path: Path) -> None:
        from fujimoto.cli import _is_fork_worktree

        assert _is_fork_worktree(tmp_path) is False


class TestSessionAppConflict:
    @pytest.mark.asyncio
    async def test_shows_conflict_when_path_exists(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing-wt"
        existing.mkdir()
        with (
            _patch_git_info(current="main", default="main"),
            patch("fujimoto.cli.build_worktree_path", return_value=existing),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")  # Submit title
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                assert len(app.query("#conflict-list")) > 0

    @pytest.mark.asyncio
    async def test_conflict_connect_exits(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing-wt"
        existing.mkdir()
        with (
            _patch_git_info(current="main", default="main"),
            patch("fujimoto.cli.build_worktree_path", return_value=existing),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                await pilot.press("enter")  # Connect to existing
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target[1] == existing

    @pytest.mark.asyncio
    async def test_conflict_suffix_creates_new(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing-wt"
        existing.mkdir()
        with (
            _patch_git_info(current="main", default="main"),
            patch("fujimoto.cli.build_worktree_path", return_value=existing),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                await pilot.press("down")  # Move to "Create new with suffix"
                await pilot.press("enter")
                await pilot.pause()
                mock_create.assert_called_once()
                called_path = mock_create.call_args[0][0]
                assert called_path.name == "existing-wt-2"


class TestSessionAppErrors:
    @pytest.mark.asyncio
    async def test_shows_error_on_git_failure(self) -> None:
        with (
            patch("fujimoto.cli.is_tmux_installed", return_value=True),
            patch(
                "fujimoto.cli.get_project_name",
                side_effect=GitError("not a repo"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                app.query_one("#main").render()

    @pytest.mark.asyncio
    async def test_shows_error_on_config_error(self) -> None:
        with (
            patch("fujimoto.cli.is_tmux_installed", return_value=True),
            patch(
                "fujimoto.cli.get_project_name",
                side_effect=ConfigError("env not set"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()

    @pytest.mark.asyncio
    async def test_create_worktree_config_error(self) -> None:
        with (
            _patch_git_info(current="main", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                side_effect=ConfigError("FUJIMOTO_WORKTREE_ROOT is not set."),
            ),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                # Should show error in TUI, not crash
                assert app._launch_target is None
                main = app.query_one("#main")
                text = main.query("Static")[0].render().plain
                assert "FUJIMOTO_WORKTREE_ROOT" in text

    @pytest.mark.asyncio
    async def test_create_worktree_git_error(self, tmp_path: Path) -> None:
        with (
            _patch_git_info(current="main", default="main"),
            patch(
                "fujimoto.cli.build_worktree_path",
                return_value=tmp_path / "new-wt",
            ),
            patch(
                "fujimoto.cli.create_worktree",
                side_effect=GitError("branch already exists"),
            ),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                # Should show error, not crash
                assert app._launch_target is None


class TestSessionAppTmuxInstall:
    @pytest.mark.asyncio
    async def test_shows_install_prompt_when_missing(self) -> None:
        with patch("fujimoto.cli.is_tmux_installed", return_value=False):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert len(app.query("#tmux-install-list")) > 0

    @pytest.mark.asyncio
    async def test_quit_from_install_prompt(self) -> None:
        with patch("fujimoto.cli.is_tmux_installed", return_value=False):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("down")  # Move to "Quit"
                await pilot.press("enter")
                await pilot.pause()

    @pytest.mark.asyncio
    async def test_install_success_shows_home(self) -> None:
        installed = False

        def fake_is_installed() -> bool:
            return installed

        with (
            patch("fujimoto.cli.is_tmux_installed", side_effect=fake_is_installed),
            patch("fujimoto.cli.install_tmux") as mock_install,
            patch("fujimoto.cli.get_project_name", return_value="proj"),
            patch("fujimoto.cli.get_project_root", return_value=Path("/fake/repo")),
            patch("fujimoto.cli.get_current_branch", return_value="main"),
            patch("fujimoto.cli.get_default_branch", return_value="main"),
            patch("fujimoto.cli.list_project_sessions", return_value=[]),
            patch(
                "fujimoto.cli.get_project_worktrees_dir",
                return_value=Path("/nonexistent"),
            ),
            patch("fujimoto.cli.get_sessions_for_path", return_value=[]),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()

                def do_install() -> None:
                    nonlocal installed
                    installed = True

                mock_install.side_effect = do_install
                await pilot.press("enter")  # Select "Install with brew"
                await pilot.pause()
                mock_install.assert_called_once()

    @pytest.mark.asyncio
    async def test_install_failure_shows_error(self) -> None:
        with (
            patch("fujimoto.cli.is_tmux_installed", return_value=False),
            patch(
                "fujimoto.cli.install_tmux",
                side_effect=TmuxError("brew failed"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Select "Install with brew"
                await pilot.pause()


class TestSessionAppProjectSwitch:
    @pytest.mark.asyncio
    async def test_switch_project_shown_when_projects_available(
        self, tmp_path: Path
    ) -> None:
        proj = tmp_path / "other-repo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test():
                assert len(app.query("#action-switch-project")) > 0

    @pytest.mark.asyncio
    async def test_switch_project_hidden_when_no_projects(self) -> None:
        with _patch_git_info(projects=[]):
            app = SessionApp()
            async with app.run_test():
                assert len(app.query("#action-switch-project")) == 0

    @pytest.mark.asyncio
    async def test_navigate_to_project_select(self, tmp_path: Path) -> None:
        proj = tmp_path / "other-repo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to switch project (last item)
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#project-list")) > 0
                assert len(app.query("#project-filter")) > 0

    @pytest.mark.asyncio
    async def test_filter_narrows_project_list(self, tmp_path: Path) -> None:
        proj_a = tmp_path / "alpha"
        proj_a.mkdir()
        proj_b = tmp_path / "bravo"
        proj_b.mkdir()
        proj_c = tmp_path / "charlie"
        proj_c.mkdir()
        with _patch_git_info(projects=[proj_a, proj_b, proj_c]):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to switch project
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                # All three projects visible
                project_list = app.query_one("#project-list", ListView)
                assert len(project_list) == 3
                # Type to filter
                await pilot.press(*"bra")
                await pilot.pause()
                assert len(project_list) == 1

    @pytest.mark.asyncio
    async def test_filter_then_enter_selects(self, tmp_path: Path) -> None:
        proj_a = tmp_path / "alpha"
        proj_a.mkdir()
        proj_b = tmp_path / "bravo"
        proj_b.mkdir()
        with (
            _patch_git_info(projects=[proj_a, proj_b]),
            patch(
                "fujimoto.cli.get_project_worktrees_dir",
                return_value=Path("/nonexistent"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to switch project
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                # Filter to "bravo"
                await pilot.press(*"bravo")
                await pilot.pause()
                # Enter selects directly from the filter input
                await pilot.press("enter")
                await pilot.pause()
                assert app._project_cwd == proj_b

    @pytest.mark.asyncio
    async def test_arrow_down_moves_list_highlight(self, tmp_path: Path) -> None:
        proj_a = tmp_path / "alpha"
        proj_a.mkdir()
        proj_b = tmp_path / "bravo"
        proj_b.mkdir()
        proj_c = tmp_path / "charlie"
        proj_c.mkdir()
        with _patch_git_info(projects=[proj_a, proj_b, proj_c]):
            app = SessionApp()
            async with app.run_test() as pilot:
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                project_list = app.query_one("#project-list", ListView)
                assert project_list.index == 0
                # Arrow down moves highlight while focus stays on filter
                await pilot.press("down")
                await pilot.pause()
                assert project_list.index == 1
                assert app.focused.id == "project-filter"
                await pilot.press("down")
                await pilot.pause()
                assert project_list.index == 2

    @pytest.mark.asyncio
    async def test_arrow_up_moves_list_highlight(self, tmp_path: Path) -> None:
        proj_a = tmp_path / "alpha"
        proj_a.mkdir()
        proj_b = tmp_path / "bravo"
        proj_b.mkdir()
        with _patch_git_info(projects=[proj_a, proj_b]):
            app = SessionApp()
            async with app.run_test() as pilot:
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                project_list = app.query_one("#project-list", ListView)
                # Move down then back up
                await pilot.press("down")
                await pilot.pause()
                assert project_list.index == 1
                await pilot.press("up")
                await pilot.pause()
                assert project_list.index == 0

    @pytest.mark.asyncio
    async def test_ghost_text_shown_for_startswith_match(self, tmp_path: Path) -> None:
        proj = tmp_path / "bravo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test() as pilot:
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"bra")
                await pilot.pause()
                filter_input = app.query_one("#project-filter", Input)
                assert filter_input._suggestion == "bravo"

    @pytest.mark.asyncio
    async def test_tab_autocompletes_suggestion(self, tmp_path: Path) -> None:
        proj = tmp_path / "bravo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test() as pilot:
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press(*"bra")
                await pilot.pause()
                await pilot.press("tab")
                await pilot.pause()
                filter_input = app.query_one("#project-filter", Input)
                assert filter_input.value == "bravo"

    @pytest.mark.asyncio
    async def test_arrow_then_enter_selects(self, tmp_path: Path) -> None:
        proj_a = tmp_path / "alpha"
        proj_a.mkdir()
        proj_b = tmp_path / "bravo"
        proj_b.mkdir()
        with (
            _patch_git_info(projects=[proj_a, proj_b]),
            patch(
                "fujimoto.cli.get_project_worktrees_dir",
                return_value=Path("/nonexistent"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                # Arrow down to bravo, then enter
                await pilot.press("down")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                assert app._project_cwd == proj_b

    @pytest.mark.asyncio
    async def test_select_project_reinitializes(self, tmp_path: Path) -> None:
        proj1 = tmp_path / "repo-a"
        proj1.mkdir()
        proj2 = tmp_path / "repo-b"
        proj2.mkdir()
        with (
            _patch_git_info(projects=[proj1, proj2]),
            patch(
                "fujimoto.cli.get_project_worktrees_dir",
                return_value=Path("/nonexistent"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to switch project
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                # Enter selects the first (highlighted) project
                await pilot.press("enter")
                await pilot.pause()
                # Should reinitialize and show home
                assert app._project_cwd == proj1

    @pytest.mark.asyncio
    async def test_project_select_error_shows_error(self, tmp_path: Path) -> None:
        proj = tmp_path / "bad-repo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to switch project
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                # Mock git failure for next init, then Enter selects
                with patch(
                    "fujimoto.cli.get_project_name",
                    side_effect=GitError("not a repo"),
                ):
                    await pilot.press("enter")
                    await pilot.pause()
                    # Should not crash


class TestSessionAppConflictSuffix:
    @pytest.mark.asyncio
    async def test_suffix_increments_past_existing(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing-wt"
        existing.mkdir()
        # Also create -2 so it needs to go to -3
        (tmp_path / "existing-wt-2").mkdir()
        with (
            _patch_git_info(current="main", default="main"),
            patch("fujimoto.cli.build_worktree_path", return_value=existing),
            patch("fujimoto.cli.create_worktree") as mock_create,
            patch("fujimoto.cli.store_session_meta"),
            patch("fujimoto.cli.fetch_branch"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("enter")  # Create new
                await pilot.pause()
                await pilot.press(*"title")
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")  # Select default branch
                await pilot.pause()
                await pilot.press("down")  # Move to "Create new with suffix"
                await pilot.press("enter")
                await pilot.pause()
                mock_create.assert_called_once()
                called_path = mock_create.call_args[0][0]
                assert called_path.name == "existing-wt-3"


class TestSessionAppEscapeFromNested:
    @pytest.mark.asyncio
    async def test_escape_from_project_select_returns_home(
        self, tmp_path: Path
    ) -> None:
        proj = tmp_path / "repo"
        proj.mkdir()
        with _patch_git_info(projects=[proj]):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to project select
                for _ in range(10):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#project-list")) > 0
                # Escape back
                await pilot.press("escape")
                await pilot.pause()
                assert len(app.query("#home-list")) > 0


def _make_claude_session(
    session_id: str = "abc12345-def6-7890",
    state: SessionState = SessionState.IDLE,
    cwd: Path = Path("/fake/repo"),
    git_branch: str | None = "main",
    last_activity: datetime | None = None,
) -> ClaudeSession:
    return ClaudeSession(
        jsonl_path=Path(f"/fake/.claude/projects/test/{session_id}.jsonl"),
        session_id=session_id,
        state=state,
        last_entry_type=EntryType.ASSISTANT,
        stop_reason=StopReason.END_TURN,
        cwd=cwd,
        git_branch=git_branch,
        last_activity=last_activity or datetime.now(tz=timezone.utc),
    )


class TestClaudeStateLabel:
    def test_waiting_for_user(self) -> None:
        label = _claude_state_label(SessionState.WAITING_FOR_USER)
        assert ICON_EYES in label
        assert "awaiting input" in label

    def test_waiting_for_tool_approval(self) -> None:
        label = _claude_state_label(SessionState.WAITING_FOR_TOOL_APPROVAL)
        assert ICON_SHIELD in label
        assert "approve tool" in label

    def test_processing(self) -> None:
        label = _claude_state_label(SessionState.WORKING)
        assert ICON_GEAR in label
        assert "working" in label

    def test_unknown(self) -> None:
        assert _claude_state_label(SessionState.UNKNOWN) == ""


class TestRelativeTime:
    def test_just_now(self) -> None:
        now = datetime.now(tz=timezone.utc)
        assert _relative_time(now) == "just now"

    def test_minutes_ago(self) -> None:
        from datetime import timedelta

        dt = datetime.now(tz=timezone.utc) - timedelta(minutes=5)
        assert _relative_time(dt) == "5m ago"

    def test_hours_ago(self) -> None:
        from datetime import timedelta

        dt = datetime.now(tz=timezone.utc) - timedelta(hours=3)
        assert _relative_time(dt) == "3h ago"

    def test_days_ago(self) -> None:
        from datetime import timedelta

        dt = datetime.now(tz=timezone.utc) - timedelta(days=7)
        assert _relative_time(dt) == "7d ago"

    def test_months_ago(self) -> None:
        from datetime import timedelta

        dt = datetime.now(tz=timezone.utc) - timedelta(days=60)
        assert _relative_time(dt) == "2mo ago"


class TestFormatPromptLines:
    def test_single_line_unchanged(self) -> None:
        assert _format_prompt_lines("hello world", 80) == ["hello world"]

    def test_two_lines_returned_as_is(self) -> None:
        assert _format_prompt_lines("line one\nline two", 80) == [
            "line one",
            "line two",
        ]

    def test_three_lines_all_shown(self) -> None:
        result = _format_prompt_lines("a\nb\nc", 80)
        assert result == ["a", "b", "…", "c"]

    def test_four_lines_shows_first_two_ellipsis_last(self) -> None:
        result = _format_prompt_lines("a\nb\nc\nd", 80)
        assert result == ["a", "b", "…", "d"]

    def test_long_single_line_word_wrapped(self) -> None:
        # A long line with spaces should be word-wrapped into multiple display lines
        words = " ".join(["word"] * 20)  # "word word word ..." — well over 20 chars
        result = _format_prompt_lines(words, 20)
        assert len(result) > 1
        for ln in result:
            assert len(ln) <= 20

    def test_long_line_no_spaces_word_wrapped(self) -> None:
        # textwrap breaks long words by default — 100 chars at width 20 → 5 chunks
        result = _format_prompt_lines("a" * 100, 20)
        # 5 chunks → first 2 + ellipsis + last
        assert result == ["a" * 20, "a" * 20, "…", "a" * 20]

    def test_empty_lines_skipped(self) -> None:
        assert _format_prompt_lines("a\n\nb", 80) == ["a", "b"]

    def test_exact_width_not_truncated(self) -> None:
        text = "a" * 20
        assert _format_prompt_lines(text, 20) == [text]


class TestGetClaudeSessions:
    def test_extra_dirs_are_indexed_once(self) -> None:
        temp = Path("/tmp/fujimoto-chat-x")
        cs = _make_claude_session("tttt", cwd=temp)
        with patch("fujimoto.cli.get_sessions_for_path", return_value=[cs]) as get:
            data = _get_claude_sessions(None, [], [temp, temp])
        assert data.path_to_latest[str(temp)] is cs
        assert data.by_id["tttt"] is cs
        assert get.call_count == 1

    def test_returns_empty_when_no_sessions(self) -> None:
        with patch("fujimoto.cli.get_sessions_for_path", return_value=[]):
            path_to_latest, root_sessions, _ = _get_claude_sessions(
                Path("/fake/repo"), []
            )
        assert path_to_latest == {}
        assert root_sessions == []

    def test_returns_root_sessions(self) -> None:
        cs = _make_claude_session()
        with patch("fujimoto.cli.get_sessions_for_path", return_value=[cs]):
            path_to_latest, root_sessions, _ = _get_claude_sessions(
                Path("/fake/repo"), []
            )
        assert str(Path("/fake/repo")) in path_to_latest
        assert root_sessions == [cs]

    def test_returns_worktree_sessions(self) -> None:
        wt_path = Path("/fake/worktrees/wt1")
        cs = _make_claude_session(cwd=wt_path)

        def fake_sessions(path: Path) -> list[ClaudeSession]:
            if path == wt_path:
                return [cs]
            return []

        with patch("fujimoto.cli.get_sessions_for_path", side_effect=fake_sessions):
            path_to_latest, root_sessions, _ = _get_claude_sessions(
                Path("/fake/repo"), [wt_path]
            )
        assert str(wt_path) in path_to_latest
        assert root_sessions == []

    def test_none_project_root(self) -> None:
        with patch("fujimoto.cli.get_sessions_for_path", return_value=[]):
            path_to_latest, root_sessions, _ = _get_claude_sessions(None, [])
        assert path_to_latest == {}
        assert root_sessions == []


class TestClaudeSessionsOnHome:
    @pytest.mark.asyncio
    async def test_active_session_shows_claude_state(self, tmp_path: Path) -> None:
        cs = _make_claude_session(state=SessionState.WAITING_FOR_USER)

        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _path: [cs],
        ):
            app = SessionApp()
            async with app.run_test():
                session = app._session_map["ds-test-proj--direct-1"]
                assert session.claude_state == SessionState.WAITING_FOR_USER
                assert session.claude_session_id == cs.session_id

    @pytest.mark.asyncio
    async def test_inactive_worktree_shows_claude_state(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-fix"
        cs = _make_claude_session(
            state=SessionState.WORKING,
            cwd=wt,
        )

        def fake_sessions(path: Path) -> list[ClaudeSession]:
            # Match on dir name since _patch_git_info creates a temp copy
            if path.name == "20260309-fix":
                return [cs]
            return []

        with _patch_git_info(
            worktrees=[wt],
            claude_sessions_fn=fake_sessions,
        ):
            app = SessionApp()
            async with app.run_test():
                session = app._session_map["wt-20260309-fix"]
                assert session.claude_state == SessionState.WORKING

    @pytest.mark.asyncio
    async def test_previous_claude_sessions_shown(self) -> None:
        cs1 = _make_claude_session(session_id="session-1111-aaaa")
        cs2 = _make_claude_session(session_id="session-2222-bbbb")

        with _patch_git_info(
            claude_sessions_fn=lambda _path: [cs1, cs2],
        ):
            app = SessionApp()
            async with app.run_test():
                assert "cs-session-" in str(list(app._session_map.keys()))
                # Both sessions should be in the map (no active tmux to claim them)
                claude_sessions = [
                    s for s in app._session_map.values() if s.session_type == "claude"
                ]
                assert len(claude_sessions) == 2

    @pytest.mark.asyncio
    async def test_claimed_session_not_in_previous(self) -> None:
        """The latest Claude session for an active direct tmux session is claimed."""
        cs1 = _make_claude_session(session_id="session-1111-aaaa")
        cs2 = _make_claude_session(session_id="session-2222-bbbb")

        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _path: [cs1, cs2],
        ):
            app = SessionApp()
            async with app.run_test():
                # cs1 is the latest and should be claimed by the active session
                direct = app._session_map["ds-test-proj--direct-1"]
                assert direct.claude_session_id == cs1.session_id
                # Only cs2 should appear as a previous Claude session
                claude_sessions = [
                    s for s in app._session_map.values() if s.session_type == "claude"
                ]
                assert len(claude_sessions) == 1
                assert claude_sessions[0].claude_session_id == cs2.session_id

    @pytest.mark.asyncio
    async def test_previous_sessions_limited_to_five(self) -> None:
        sessions = [
            _make_claude_session(session_id=f"sess-{i:04d}-aaaa") for i in range(10)
        ]
        with _patch_git_info(
            claude_sessions_fn=lambda _path: sessions,
        ):
            app = SessionApp()
            async with app.run_test():
                claude_sessions = [
                    s for s in app._session_map.values() if s.session_type == "claude"
                ]
                assert len(claude_sessions) == 5


class TestClaudeSessionActions:
    @pytest.mark.asyncio
    async def test_resume_action_shown_for_claude_session(self) -> None:
        cs = _make_claude_session()
        with _patch_git_info(
            claude_sessions_fn=lambda _path: [cs],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate to the claude session item
                home_list = app.query_one("#home-list", ListView)
                # Find the claude session item index
                for i, child in enumerate(home_list.children):
                    if child.id and child.id.startswith("cs-"):
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Should show session actions with Resume
                assert len(app.query("#sa-resume")) > 0
                # Should NOT show Rename
                assert len(app.query("#sa-rename")) == 0

    @pytest.mark.asyncio
    async def test_resume_sets_launch_target(self) -> None:
        cs = _make_claude_session()
        with (
            _patch_git_info(
                claude_sessions_fn=lambda _path: [cs],
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                for i, child in enumerate(home_list.children):
                    if child.id and child.id.startswith("cs-"):
                        home_list.index = i
                        break
                await pilot.press("enter")
                await pilot.pause()
                # Select Resume
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target[4] == cs.session_id
                assert app._launch_target[2] == "test-proj/session-1"


class TestPolling:
    @pytest.mark.asyncio
    async def test_poll_timer_starts_on_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert app._poll_timer is not None

    @pytest.mark.asyncio
    async def test_poll_timer_stops_on_navigate_away(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                assert app._poll_timer is not None
                # Navigate to create form
                await pilot.press("enter")
                await pilot.pause()
                assert app._poll_timer is None

    @pytest.mark.asyncio
    async def test_poll_updates_label_on_state_change(self) -> None:
        cs = _make_claude_session(state=SessionState.WORKING)
        call_count = 0

        def counting_sessions(path: Path) -> list[ClaudeSession]:
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return [cs]
            return [_make_claude_session(state=SessionState.WAITING_FOR_USER)]

        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=counting_sessions,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                session = app._session_map["ds-test-proj--direct-1"]
                assert session.claude_state == SessionState.WORKING
                # Trigger a poll — should update label in-place
                await app._poll_session_states()
                await pilot.pause()
                session = app._session_map["ds-test-proj--direct-1"]
                assert session.claude_state == SessionState.WAITING_FOR_USER
                # Home list should still exist (no rebuild)
                assert len(app.query("#home-list")) > 0

    @pytest.mark.asyncio
    async def test_poll_no_update_when_unchanged(self) -> None:
        cs = _make_claude_session(state=SessionState.WAITING_FOR_USER)
        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=lambda _path: [cs],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                home_list.index = 1
                await app._poll_session_states()
                await pilot.pause()
                # Index preserved — no rebuild
                home_list = app.query_one("#home-list", ListView)
                assert home_list.index == 1

    @pytest.mark.asyncio
    async def test_poll_preserves_selection(self) -> None:
        call_count = 0

        def changing_sessions(path: Path) -> list[ClaudeSession]:
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return [_make_claude_session(state=SessionState.WORKING)]
            return [_make_claude_session(state=SessionState.WAITING_FOR_USER)]

        with _patch_git_info(
            sessions=["test-proj/direct-1"],
            claude_sessions_fn=changing_sessions,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                home_list.index = 1
                await app._poll_session_states()
                await pilot.pause()
                # In-place update should not change selection
                home_list = app.query_one("#home-list", ListView)
                assert home_list.index == 1

    @pytest.mark.asyncio
    async def test_poll_skipped_when_not_on_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                # Navigate away from home
                await pilot.press("enter")
                await pilot.pause()
                # Poll should be a no-op (no #home-list)
                await app._poll_session_states()
                # Should not crash


class TestMainResume:
    def test_resume_gets_only_the_cli_prompt(self) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj",
            Path("/tmp/repo"),
            "proj/direct-1",
            "direct",
            "resume-session-id",
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
        ):
            main()
            mock_launch.assert_called_once_with(
                "proj",
                Path("/tmp/repo"),
                "proj/direct-1",
                # Only the CLI pointer: a resume carries its own context.
                system_prompt=FUJIMOTO_CLI_PROMPT,
                resume_session_id="resume-session-id",
                fork_session=False,
                extra_args=(),
                session_id=None,
                prompt=None,
                attach=True,
                command_prefix=(),
            )

    def test_resume_restates_parent_session(self, tmp_path: Path) -> None:
        store_session_meta(tmp_path, "main")
        write_parent_session(tmp_path, "p-9f")
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj", tmp_path, "proj/wt", "worktree", "resume-session-id"
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._launch_claude_args", return_value=()),
            patch("fujimoto.cli._session_branch", return_value="worktree/wt"),
        ):
            main()
        system_prompt = mock_launch.call_args.kwargs["system_prompt"]
        assert "peer address is 'p-9f'" in system_prompt
        assert mock_launch.call_args.kwargs["resume_session_id"] == "resume-session-id"

    def test_fork_resumes_parent_with_fork_flag(self, tmp_path: Path) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget(
            "proj",
            tmp_path / "20260309-fork",
            "proj/20260309-fork",
            "worktree",
            forked_from_session_id="parent-session-id",
            forked_from_worktree=tmp_path / "20260101-parent",
        )
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None

        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch(
                "fujimoto.cli.read_session_meta",
                return_value={"base_branch": "worktree/20260101-parent"},
            ),
        ):
            main()

        kwargs = mock_launch.call_args.kwargs
        # A fork resumes the PARENT conversation, with --fork-session so the
        # parent's transcript is left untouched.
        assert kwargs["resume_session_id"] == "parent-session-id"
        assert kwargs["fork_session"] is True
        # Unlike a plain resume, a fork does get a system prompt — it has moved
        # to a different worktree and needs to be told.
        prompt = kwargs["system_prompt"]
        assert prompt is not None
        assert str(tmp_path / "20260101-parent") in prompt
        assert str(tmp_path / "20260309-fork") in prompt
        assert "worktree/20260101-parent" in prompt


# -- Update banner tests --


class TestUpdateBanner:
    @pytest.mark.asyncio
    async def test_banner_shows_when_update_version_set(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                app._update_banner_version = "9.9.9"
                await app._show_home()
                await pilot.pause()
                banner = app.query("#update-banner")
                assert len(banner) == 1

    @pytest.mark.asyncio
    async def test_no_banner_when_version_not_set(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                assert app._update_banner_version is None
                assert len(app.query("#update-banner")) == 0

    @pytest.mark.asyncio
    async def test_dismiss_clears_banner_and_persists(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                app._update_banner_version = "9.9.9"
                await app._show_home()
                await pilot.pause()
                with patch("fujimoto.cli.dismiss_update_version") as mock_dismiss:
                    await app.action_dismiss_update()
                    await pilot.pause()
                    mock_dismiss.assert_called_once_with("9.9.9")
                assert app._update_banner_version is None
                assert len(app.query("#update-banner")) == 0

    @pytest.mark.asyncio
    async def test_dismiss_noop_when_not_on_home(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                app._update_banner_version = "9.9.9"
                app._on_home = False
                with patch("fujimoto.cli.dismiss_update_version") as mock_dismiss:
                    await app.action_dismiss_update()
                    mock_dismiss.assert_not_called()
                assert app._update_banner_version == "9.9.9"

    @pytest.mark.asyncio
    async def test_version_label_rendered(self) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test():
                label = app.query_one("#version-label")
                rendered = str(label.render())
                assert rendered.startswith("fujimoto v")


class TestQuickTerminalPromptAndToggle:
    @pytest.mark.asyncio
    async def test_first_launch_shows_modal_when_setting_unset(self) -> None:
        from fujimoto.cli import QuickTerminalPrompt
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert isinstance(app.screen, QuickTerminalPrompt)
                # Home is rendered underneath so the toggle row exists.
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_first_launch_skips_modal_when_env_disables_key(self) -> None:
        from fujimoto.cli import QuickTerminalPrompt
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value=""),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert not isinstance(app.screen, QuickTerminalPrompt)
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_modal_yes_saves_true_and_enables_binding(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("y")
                await pilot.pause()
                mock_save.assert_called_once_with(Settings(quick_terminal_enabled=True))
                mock_enable.assert_called_once()

    @pytest.mark.asyncio
    async def test_modal_no_saves_false_and_skips_binding(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()
                mock_save.assert_called_once_with(
                    Settings(quick_terminal_enabled=False)
                )
                mock_enable.assert_not_called()

    @pytest.mark.asyncio
    async def test_modal_escape_saves_false(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                mock_save.assert_called_once_with(
                    Settings(quick_terminal_enabled=False)
                )
                mock_enable.assert_not_called()

    @pytest.mark.asyncio
    async def test_home_toggle_off_to_on(self) -> None:
        from fujimoto.settings import Settings

        load_calls: list[Settings] = []

        def fake_load() -> Settings:
            # First call: in on_mount → False (skip prompt).
            # Subsequent: reflect current toggle state.
            if not load_calls:
                load_calls.append(Settings(quick_terminal_enabled=False))
                return load_calls[-1]
            return load_calls[-1]

        with (
            _patch_git_info(),
            patch("fujimoto.cli.load_settings", side_effect=fake_load),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
            patch("fujimoto.cli.disable_quick_terminal_binding") as mock_disable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._toggle_quick_terminal()
                await pilot.pause()
                mock_save.assert_called_once_with(Settings(quick_terminal_enabled=True))
                mock_enable.assert_called_once()
                mock_disable.assert_not_called()

    @pytest.mark.asyncio
    async def test_home_toggle_on_to_off(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=True),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
            patch("fujimoto.cli.disable_quick_terminal_binding") as mock_disable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._toggle_quick_terminal()
                await pilot.pause()
                mock_save.assert_called_once_with(
                    Settings(quick_terminal_enabled=False)
                )
                mock_disable.assert_called_once()
                mock_enable.assert_not_called()

    @pytest.mark.asyncio
    async def test_home_toggle_noop_when_env_disables(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=None),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value=""),
            patch("fujimoto.cli.save_settings") as mock_save,
            patch("fujimoto.cli.enable_quick_terminal_binding") as mock_enable,
            patch("fujimoto.cli.disable_quick_terminal_binding") as mock_disable,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._toggle_quick_terminal()
                mock_save.assert_not_called()
                mock_enable.assert_not_called()
                mock_disable.assert_not_called()

    @pytest.mark.asyncio
    async def test_home_renders_settings_row(self) -> None:
        from fujimoto.settings import Settings

        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.load_settings",
                return_value=Settings(quick_terminal_enabled=True),
            ),
            patch("fujimoto.cli.quick_terminal_key", return_value="C-`"),
        ):
            app = SessionApp()
            async with app.run_test():
                assert len(app.query("#action-toggle-quick-terminal")) == 1


class TestFriendlyKeyLabel:
    def test_ctrl_backtick(self) -> None:
        assert _friendly_key_label("C-`") == "Ctrl+`"

    def test_ctrl_letter_preserves_case(self) -> None:
        assert _friendly_key_label("C-f") == "Ctrl+f"

    def test_meta_alt(self) -> None:
        assert _friendly_key_label("M-x") == "Alt+x"

    def test_shift(self) -> None:
        assert _friendly_key_label("S-Tab") == "Shift+Tab"

    def test_combination(self) -> None:
        assert _friendly_key_label("C-M-x") == "Ctrl+Alt+x"

    def test_no_prefix_returned_as_is(self) -> None:
        assert _friendly_key_label("Space") == "Space"


# -- Stopped sessions (remembered across a restart) --


def _list_text(app: SessionApp) -> str:
    """All text currently rendered in the home list."""
    parts: list[str] = []
    for widget in app.query("#home-list").first(ListView).query(Label):
        parts.append(str(widget.render()))
    for widget in app.query("#home-list").first(ListView).query(Static):
        parts.append(str(widget.render()))
    return "\n".join(parts)


def _record(
    tmp_path: Path,
    name: str = "wt-a",
    project: str = "test-proj",
    session_type: str = "worktree",
    claude_session_id: str | None = None,
    stop_kind: StopKind = StopKind.STOPPED,
    created: str = "",
):
    """Build an open-session record whose directory actually exists."""
    from fujimoto.session_state import SessionRecord

    cwd = tmp_path / name
    cwd.mkdir(exist_ok=True)
    return SessionRecord(
        cwd=str(cwd),
        project=project,
        session_type=session_type,
        branch=f"worktree/{name}" if session_type == "worktree" else "feat/test",
        claude_session_id=claude_session_id,
        stop_kind=stop_kind,
        created=created,
    )


class TestStoppedSessions:
    @pytest.mark.asyncio
    async def test_renders_orange_in_sessions_section(self, tmp_path: Path) -> None:
        records = {"test-proj/wt-a": _record(tmp_path)}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                info = app._session_map["wt-wt-a"]
                assert info.is_stopped is True
                assert info.is_active is False
                label = app._build_session_label(info, "")
                assert label.startswith(ICON_ORANGE_CIRCLE)
                text = _list_text(app)
                assert "───── sessions ─────" in text

    @pytest.mark.asyncio
    async def test_running_session_is_not_stopped(self, tmp_path: Path) -> None:
        # The record exists but tmux still has the session: it is simply live.
        records = {"test-proj/wt-a": _record(tmp_path)}
        with _patch_git_info(
            sessions=["test-proj/wt-a"],
            worktrees=[Path("wt-a")],
            open_sessions=records,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert app._session_map["wt-wt-a"].is_active is True
                assert app._session_map["wt-wt-a"].is_stopped is False

    @pytest.mark.asyncio
    async def test_stopped_worktree_leaves_inactive_section(
        self, tmp_path: Path
    ) -> None:
        # A worktree with an open record must appear once, as stopped — not
        # again under "previous sessions".
        records = {"test-proj/wt-a": _record(tmp_path)}
        with _patch_git_info(worktrees=[Path("wt-a")], open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert "previous sessions" not in _list_text(app)
                assert app._session_map["wt-wt-a"].is_stopped is True

    @pytest.mark.asyncio
    async def test_untracked_worktree_stays_inactive(self, tmp_path: Path) -> None:
        # No record at all means the user never had it open, or terminated it.
        # Either way it is dim — this is what keeps an upgrade from turning
        # every existing worktree orange.
        with _patch_git_info(worktrees=[Path("wt-a")], open_sessions={}):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert "previous sessions" in _list_text(app)
                assert app._session_map["wt-wt-a"].is_stopped is False

    @pytest.mark.asyncio
    async def test_other_projects_records_are_ignored(self, tmp_path: Path) -> None:
        records = {"other/wt-a": _record(tmp_path, project="other")}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert app._idle_records() == {}

    @pytest.mark.asyncio
    async def test_stopped_direct_session_renders(self, tmp_path: Path) -> None:
        records = {
            "test-proj/direct-1": _record(
                tmp_path, name="direct-1", session_type="direct"
            )
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                info = app._session_map["ds-test-proj--direct-1"]
                assert info.is_stopped is True
                assert info.session_type == "direct"

    @pytest.mark.asyncio
    async def test_search_filters_stopped_rows(self, tmp_path: Path) -> None:
        records = {
            "test-proj/wt-a": _record(tmp_path, name="wt-a"),
            "test-proj/wt-b": _record(tmp_path, name="wt-b"),
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                app._search_query = "wt-b"
                await app._refresh_home_list()
                await pilot.pause()
                assert "wt-b" in _list_text(app)
                assert "wt-a" not in _list_text(app)


class TestParkedSessions:
    @pytest.mark.asyncio
    async def test_renders_blue_p(self, tmp_path: Path) -> None:
        records = {"test-proj/wt-a": _record(tmp_path, stop_kind=StopKind.PARKED)}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                info = app._session_map["wt-wt-a"]
                assert info.stop_kind is StopKind.PARKED
                # Parked is a flavour of stopped, so everything that keys off
                # is_stopped (resume, terminate, the sessions section) still works.
                assert info.is_stopped is True
                assert app._build_session_label(info, "").startswith(ICON_PARKED)

    @pytest.mark.asyncio
    async def test_sorts_between_running_and_stopped(self, tmp_path: Path) -> None:
        records = {
            "test-proj/wt-live": _record(tmp_path, name="wt-live"),
            "test-proj/wt-park": _record(
                tmp_path, name="wt-park", stop_kind=StopKind.PARKED
            ),
            "test-proj/wt-stop": _record(tmp_path, name="wt-stop"),
        }
        with _patch_git_info(
            sessions=["test-proj/wt-live"],
            worktrees=[Path("wt-live")],
            open_sessions=records,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                rows = [
                    i.id
                    for i in app.query("#home-list").first(ListView).children
                    if i.id and i.id.startswith("wt-")
                ]
                assert rows == ["wt-wt-live", "wt-wt-park", "wt-wt-stop"]

    @pytest.mark.asyncio
    async def test_park_flags_the_record_and_launch_clears_it(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import session_state

        session = SessionInfo(
            name="wt-a",
            session_type="worktree",
            project="test-proj",
            path=tmp_path / "wt-a",
            tmux_session="test-proj/wt-a",
            is_active=True,
            branch="worktree/wt-a",
        )
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session") as kill:
                    await app._end_session(session, terminate=False, park=True)
                kill.assert_called_once_with("test-proj/wt-a")
                record = session_state.load_state()["test-proj/wt-a"]
                assert record.stop_kind is StopKind.PARKED

                # Relaunching is how a session leaves the parked state — and
                # arms recovery, so a crash from here reads as recovered.
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                record = session_state.load_state()["test-proj/wt-a"]
                assert record.stop_kind is StopKind.RECOVERED

    @pytest.mark.asyncio
    async def test_stopping_a_parked_session_records_the_new_choice(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import session_state

        session = SessionInfo(
            name="wt-a",
            session_type="worktree",
            project="test-proj",
            path=tmp_path / "wt-a",
            tmux_session="test-proj/wt-a",
            is_active=True,
            branch="worktree/wt-a",
        )
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                session_state.mark_stopped("test-proj/wt-a", kind=StopKind.PARKED)
                with patch("fujimoto.cli.kill_session"):
                    await app._end_session(session, terminate=False)
                # Park and stop are both statements of intent, so the latest
                # one wins rather than the first one sticking.
                record = session_state.load_state()["test-proj/wt-a"]
                assert record.stop_kind is StopKind.STOPPED

    @pytest.mark.asyncio
    async def test_actions_menu_offers_park_and_says_parked(
        self, tmp_path: Path
    ) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                active = SessionInfo(
                    name="wt-a",
                    session_type="worktree",
                    project="test-proj",
                    path=tmp_path / "wt-a",
                    tmux_session="test-proj/wt-a",
                    is_active=True,
                    branch="worktree/wt-a",
                )
                await app._show_session_actions(active)
                await pilot.pause()
                ids = [
                    i.id for i in app.query("#session-actions").first(ListView).children
                ]
                assert "sa-park" in ids

                parked = SessionInfo(
                    name="wt-a",
                    session_type="worktree",
                    project="test-proj",
                    path=tmp_path / "wt-a",
                    tmux_session="test-proj/wt-a",
                    is_active=False,
                    stop_kind=StopKind.PARKED,
                    branch="worktree/wt-a",
                )
                await app._show_session_actions(parked)
                await pilot.pause()
                info = " ".join(
                    str(w.render()) for w in app.query("#main").first().query(Static)
                )
                assert "parked" in info


class TestRecoveredSessions:
    """A session nobody stopped — the laptop restarted, the window closed."""

    @pytest.mark.asyncio
    async def test_renders_with_the_recovered_icon(self, tmp_path: Path) -> None:
        records = {"test-proj/wt-a": _record(tmp_path, stop_kind=StopKind.RECOVERED)}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                info = app._session_map["wt-wt-a"]
                assert info.stop_kind is StopKind.RECOVERED
                # Still stopped for every purpose that matters: resume,
                # terminate and the session actions menu all key off this.
                assert info.is_stopped is True
                label = app._build_session_label(info, "")
                assert label.startswith(ICON_RECOVERED)

    @pytest.mark.asyncio
    async def test_gets_its_own_section_above_the_sessions(
        self, tmp_path: Path
    ) -> None:
        records = {
            "test-proj/wt-gone": _record(
                tmp_path, name="wt-gone", stop_kind=StopKind.RECOVERED
            ),
            "test-proj/wt-stop": _record(tmp_path, name="wt-stop"),
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                text = _list_text(app)
                assert "───── recovered ─────" in text
                assert text.index("───── recovered ─────") < text.index(
                    "───── sessions ─────"
                )
                rows = [
                    i.id
                    for i in app.query("#home-list").first(ListView).children
                    if i.id and i.id.startswith("wt-")
                ]
                assert rows == ["wt-wt-gone", "wt-wt-stop"]

    @pytest.mark.asyncio
    async def test_no_section_when_nothing_was_recovered(self, tmp_path: Path) -> None:
        records = {"test-proj/wt-a": _record(tmp_path, stop_kind=StopKind.PARKED)}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert "recovered" not in _list_text(app)

    @pytest.mark.asyncio
    async def test_a_launch_that_is_never_stopped_reads_as_recovered(
        self, tmp_path: Path
    ) -> None:
        # The whole detection mechanism: nothing but a deliberate stop ever
        # writes a kind, so a session that just vanished keeps the default.
        session_state.mark_open(
            "test-proj/wt-a",
            cwd=tmp_path,
            project="test-proj",
            session_type="worktree",
        )
        record = session_state.load_state()["test-proj/wt-a"]
        assert record.stop_kind is StopKind.RECOVERED

    @pytest.mark.asyncio
    async def test_the_bulk_restore_row_is_gone(self, tmp_path: Path) -> None:
        # It could only restart the claude processes, not the terminals and
        # window layout the user actually lost, so it never earned its row.
        records = {"test-proj/wt-a": _record(tmp_path, stop_kind=StopKind.RECOVERED)}
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert "Restore" not in _list_text(app)
                ids = [i.id for i in app.query("#home-list").first(ListView).children]
                assert "action-restore" not in ids

    @pytest.mark.asyncio
    async def test_actions_menu_says_recovered(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._show_session_actions(
                    SessionInfo(
                        name="wt-a",
                        session_type="worktree",
                        project="test-proj",
                        path=tmp_path / "wt-a",
                        tmux_session="test-proj/wt-a",
                        is_active=False,
                        stop_kind=StopKind.RECOVERED,
                        branch="worktree/wt-a",
                    )
                )
                await pilot.pause()
                info = " ".join(
                    str(w.render()) for w in app.query("#main").first().query(Static)
                )
                assert "recovered" in info


class TestStopAndTerminate:
    def _session(self, tmp_path: Path, active: bool = True, stopped: bool = False):
        return SessionInfo(
            name="wt-a",
            session_type="worktree",
            project="test-proj",
            path=tmp_path / "wt-a",
            tmux_session="test-proj/wt-a",
            is_active=active,
            stop_kind=StopKind.STOPPED if stopped else None,
            branch="worktree/wt-a",
            claude_session_id="cid",
        )

    @pytest.mark.asyncio
    async def test_active_session_offers_both(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._show_session_actions(self._session(tmp_path))
                await pilot.pause()
                ids = [
                    i.id for i in app.query("#session-actions").first(ListView).children
                ]
                assert "sa-stop" in ids
                assert "sa-terminate" in ids

    @pytest.mark.asyncio
    async def test_stopped_session_offers_terminate_only(self, tmp_path: Path) -> None:
        # There is nothing left to stop, but the user still needs a way to
        # dismiss an orange row without launching it first.
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._show_session_actions(
                    self._session(tmp_path, active=False, stopped=True)
                )
                await pilot.pause()
                ids = [
                    i.id for i in app.query("#session-actions").first(ListView).children
                ]
                assert "sa-stop" not in ids
                assert "sa-terminate" in ids
                info = " ".join(
                    str(w.render()) for w in app.query("#main").first().query(Static)
                )
                assert "stopped" in info

    @pytest.mark.asyncio
    async def test_inactive_worktree_offers_neither(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                await app._show_session_actions(self._session(tmp_path, active=False))
                await pilot.pause()
                ids = [
                    i.id for i in app.query("#session-actions").first(ListView).children
                ]
                assert "sa-stop" not in ids
                assert "sa-terminate" not in ids

    @pytest.mark.asyncio
    async def test_stop_keeps_record_open(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session") as kill:
                    await app._end_session(self._session(tmp_path), terminate=False)
                kill.assert_called_once_with("test-proj/wt-a")
                state = session_state.load_state()
                assert "test-proj/wt-a" in state
                assert state["test-proj/wt-a"].claude_session_id == "cid"

    @pytest.mark.asyncio
    async def test_terminate_forgets_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session") as kill:
                    await app._end_session(self._session(tmp_path), terminate=True)
                kill.assert_called_once()
                assert session_state.load_state() == {}

    @pytest.mark.asyncio
    async def test_terminating_a_stopped_session_kills_nothing(
        self, tmp_path: Path
    ) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                with patch("fujimoto.cli.kill_session") as kill:
                    await app._end_session(
                        self._session(tmp_path, active=False, stopped=True),
                        terminate=True,
                    )
                kill.assert_not_called()

    @pytest.mark.asyncio
    async def test_kill_failure_on_a_live_session_is_surfaced(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                with (
                    patch("fujimoto.cli.kill_session", side_effect=TmuxError("boom")),
                    patch("fujimoto.cli.session_exists", return_value=True),
                ):
                    await app._end_session(self._session(tmp_path), terminate=True)
                await pilot.pause()
                text = " ".join(
                    str(w.render()) for w in app.query("#main").first().query(Static)
                )
                assert "boom" in text
                # Marking a still-running session closed would hide it.
                assert "test-proj/wt-a" in session_state.load_state()

    @pytest.mark.asyncio
    async def test_kill_failure_on_a_vanished_session_proceeds(
        self, tmp_path: Path
    ) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                # It died between being listed and being acted on — which is
                # the state the kill was aiming for anyway.
                with (
                    patch("fujimoto.cli.kill_session", side_effect=TmuxError("gone")),
                    patch("fujimoto.cli.session_exists", return_value=False),
                ):
                    await app._end_session(self._session(tmp_path), terminate=True)
                assert session_state.load_state() == {}

    @pytest.mark.asyncio
    async def test_menu_items_route_to_one_handler(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                app._selected_session = self._session(tmp_path)
                with patch.object(app, "_end_session") as end:
                    for item_id, terminate, park in (
                        ("sa-stop", False, False),
                        ("sa-park", False, True),
                        ("sa-terminate", True, False),
                    ):
                        event = SimpleNamespace(item=SimpleNamespace(id=item_id))
                        await app.on_session_action_selected(event)  # type: ignore[arg-type]
                        assert end.call_args.kwargs["terminate"] is terminate
                        assert end.call_args.kwargs["park"] is park


class TestTerminatePrompt:
    def _target(self, tmp_path: Path) -> LaunchTarget:
        return LaunchTarget(
            "test-proj", tmp_path / "wt-a", "test-proj/wt-a", "worktree"
        )

    @pytest.mark.asyncio
    async def test_opens_on_mount_with_terminate_default(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp(pending_close=self._target(tmp_path))
            async with app.run_test() as pilot:
                await pilot.pause()
                prompt = app.query("#terminate-prompt").first(ListView)
                ids = [i.id for i in prompt.children]
                assert ids == ["tp-terminate", "tp-park", "tp-stop", "tp-cancel"]
                # Enter therefore terminates, matching the confirm it replaces.
                assert prompt.index == 0

    @pytest.mark.asyncio
    async def test_mentions_the_stop_shortcut(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp(pending_close=self._target(tmp_path))
            async with app.run_test() as pilot:
                await pilot.pause()
                text = " ".join(
                    str(w.render()) for w in app.query("#main").first().query(Static)
                )
                assert "s stops without asking" in text

    @pytest.mark.asyncio
    async def test_terminate_forgets_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        (tmp_path / "wt-a").mkdir()
        with _patch_git_info():
            app = SessionApp(pending_close=self._target(tmp_path))
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path / "wt-a",
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session"):
                    event = SimpleNamespace(item=SimpleNamespace(id="tp-terminate"))
                    await app.on_terminate_prompt_selected(event)  # type: ignore[arg-type]
                assert session_state.load_state() == {}

    @pytest.mark.asyncio
    async def test_stop_keeps_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        (tmp_path / "wt-a").mkdir()
        with _patch_git_info():
            app = SessionApp(pending_close=self._target(tmp_path))
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path / "wt-a",
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session") as kill:
                    event = SimpleNamespace(item=SimpleNamespace(id="tp-stop"))
                    await app.on_terminate_prompt_selected(event)  # type: ignore[arg-type]
                kill.assert_called_once_with("test-proj/wt-a")
                assert "test-proj/wt-a" in session_state.load_state()

    @pytest.mark.asyncio
    async def test_park_flags_the_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        (tmp_path / "wt-a").mkdir(exist_ok=True)
        with _patch_git_info():
            app = SessionApp(pending_close=self._target(tmp_path))
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path / "wt-a",
                    project="test-proj",
                    session_type="worktree",
                )
                with patch("fujimoto.cli.kill_session") as kill:
                    event = SimpleNamespace(item=SimpleNamespace(id="tp-park"))
                    await app.on_terminate_prompt_selected(event)  # type: ignore[arg-type]
                kill.assert_called_once_with("test-proj/wt-a")
                record = session_state.load_state()["test-proj/wt-a"]
                assert record.stop_kind is StopKind.PARKED

    @pytest.mark.asyncio
    async def test_cancel_reattaches(self, tmp_path: Path) -> None:
        target = self._target(tmp_path)
        with _patch_git_info():
            app = SessionApp(pending_close=target)
            async with app.run_test() as pilot:
                await pilot.pause()
                with patch("fujimoto.cli.kill_session") as kill:
                    event = SimpleNamespace(item=SimpleNamespace(id="tp-cancel"))
                    await app.on_terminate_prompt_selected(event)  # type: ignore[arg-type]
                # Cancel must cost nothing: nothing killed, session re-attached.
                kill.assert_not_called()
                assert app._launch_target == target

    @pytest.mark.asyncio
    async def test_no_pending_close_opens_home(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert not app.query("#terminate-prompt")
                assert app.query("#home-list")


class TestMainPendingStopAndClose:
    def _app(self, target: LaunchTarget | None) -> SessionApp:
        app = SessionApp.__new__(SessionApp)
        app._launch_target = target
        return app

    def test_records_session_as_open_before_attaching(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        wt = tmp_path / "wt-a"
        wt.mkdir()
        app1 = self._app(LaunchTarget("proj", wt, "proj/wt-a", "worktree"))
        app2 = self._app(None)
        seen: list[dict] = []
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            # The record must exist before the attach blocks, or a host that
            # dies mid-session leaves nothing to restore.
            patch(
                "fujimoto.cli.launch_claude_in_tmux",
                side_effect=lambda *a, **k: seen.append(session_state.load_state()),
            ),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value=None),
        ):
            main()
        assert "proj/wt-a" in seen[0]

    def test_stop_kills_session_without_prompting(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        wt = tmp_path / "wt-a"
        wt.mkdir()
        app1 = self._app(LaunchTarget("proj", wt, "proj/wt-a", "worktree"))
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]) as mock_cls,
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value="stop"),
            patch("fujimoto.cli.kill_session") as kill,
        ):
            main()
        kill.assert_called_once_with("proj/wt-a")
        # No prompt, and the record stays open so it comes back orange.
        assert mock_cls.call_args_list[1].kwargs["pending_close"] is None
        assert "proj/wt-a" in session_state.load_state()

    def test_stop_tolerates_a_session_already_gone(self, tmp_path: Path) -> None:
        wt = tmp_path / "wt-a"
        wt.mkdir()
        app1 = self._app(LaunchTarget("proj", wt, "proj/wt-a", "worktree"))
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value="stop"),
            patch("fujimoto.cli.kill_session", side_effect=TmuxError("gone")),
        ):
            main()  # must not raise

    def test_close_hands_the_prompt_to_the_next_app(self, tmp_path: Path) -> None:
        wt = tmp_path / "wt-a"
        wt.mkdir()
        app1 = self._app(LaunchTarget("proj", wt, "proj/wt-a", "worktree"))
        app2 = self._app(None)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]) as mock_cls,
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.take_pending_action", return_value="close"),
            patch("fujimoto.cli.kill_session") as kill,
        ):
            main()
        # The TUI asks first; nothing is killed by main().
        kill.assert_not_called()
        pending = mock_cls.call_args_list[1].kwargs["pending_close"]
        assert pending == LaunchTarget("proj", wt, "proj/wt-a", "worktree")


class TestSessionStateBookkeeping:
    @pytest.mark.asyncio
    async def test_rename_follows_the_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/old",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                app._selected_session = SessionInfo(
                    name="old",
                    session_type="worktree",
                    project="test-proj",
                    path=tmp_path,
                    tmux_session="test-proj/old",
                    is_active=True,
                    branch="worktree/old",
                )
                with patch("fujimoto.cli.rename_session"):
                    event = SimpleNamespace(value="new")
                    await app.on_rename_submitted(event)  # type: ignore[arg-type]
                # A renamed session must not be orphaned as a stale record.
                assert set(session_state.load_state()) == {"test-proj/new"}

    @pytest.mark.asyncio
    async def test_deleting_a_worktree_forgets_the_record(self, tmp_path: Path) -> None:
        from fujimoto import session_state

        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session_state.mark_open(
                    "test-proj/wt-a",
                    cwd=tmp_path,
                    project="test-proj",
                    session_type="worktree",
                )
                session = SessionInfo(
                    name="wt-a",
                    session_type="worktree",
                    project="test-proj",
                    path=tmp_path,
                    tmux_session="test-proj/wt-a",
                    is_active=True,
                    branch="worktree/wt-a",
                )
                with (
                    patch("fujimoto.cli.kill_session"),
                    patch("fujimoto.cli.remove_worktree"),
                    patch("fujimoto.cli.delete_branch"),
                ):
                    await app._do_delete_worktree(session, remove_remote=False)
                # Otherwise it would come back as a stopped row pointing at a
                # directory that no longer exists.
                assert session_state.load_state() == {}


class TestHomeListHeight:
    """The session list fills the available screen height (no fixed cap)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("rows", "expected"), [(30, 25), (60, 55)])
    async def test_list_grows_with_terminal_height(
        self, rows: int, expected: int
    ) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test(size=(100, rows)) as pilot:
                await pilot.pause()
                assert app.query_one("#home-list", ListView).size.height == expected


# -- Transcript search (`s`) --


_SNIPPET_TEXT = "a snippet with the needle in it"
_SNIPPET_SPAN = (
    _SNIPPET_TEXT.index("needle"),
    _SNIPPET_TEXT.index("needle") + len("needle"),
)


def _make_hit(
    session_id: str = "abcdef12",
    *,
    matches: int = 2,
    cwd: str = "/repo/wt",
    snippets: tuple[object, ...] | None = None,
):
    """A SearchHit with just enough of a ClaudeSession to render a row."""
    from fujimoto.claude.search import SearchHit

    return SearchHit(
        session=ClaudeSession(
            jsonl_path=Path(f"/logs/{session_id}.jsonl"),
            session_id=session_id,
            state=SessionState.IDLE,
            last_entry_type=EntryType.USER,
            stop_reason=None,
            cwd=Path(cwd),
            git_branch="worktree/x",
            last_activity=datetime.now(tz=timezone.utc),
        ),
        match_count=matches,
        snippets=snippets
        if snippets is not None
        else (Snippet(text=_SNIPPET_TEXT, spans=(_SNIPPET_SPAN,)),),
    )


def _write_transcript(directory: Path, name: str, text: str) -> Path:
    import json

    directory.mkdir(parents=True, exist_ok=True)
    log = directory / f"{name}.jsonl"
    log.write_text(
        json.dumps(
            {
                "type": "user",
                "cwd": "/repo",
                "gitBranch": "main",
                "timestamp": "2026-08-26T10:00:00Z",
                "message": {"content": text},
            }
        )
        + "\n"
    )
    return log


class TestTranscriptSearchView:
    @pytest.mark.asyncio
    async def test_s_opens_the_search_view(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                assert app._on_search is True
                assert len(app.query("#search-input")) == 1
                assert len(app.query("#search-results")) == 1
                assert app.focused is not None
                assert app.focused.id == "search-input"

    @pytest.mark.asyncio
    async def test_s_is_ignored_away_from_the_home_screen(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await app._show_create_form()
                await pilot.press("s")
                await pilot.pause()
                assert app._on_search is False

    @pytest.mark.asyncio
    async def test_escape_returns_to_the_home_screen(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_go_back()
                await pilot.pause()
                assert app._on_search is False
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_query_survives_leaving_and_reopening(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "needle"
                await pilot.pause()
                await app.action_go_back()
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause()
                assert app.query_one("#search-input", Input).value == "needle"

    @pytest.mark.asyncio
    async def test_status_line_shows_the_default_modes(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                status = str(app.query_one("#search-status", Static).render())
                assert "literal" in status
                assert "message text" in status
                assert app._transcript_mode is ContentMode.TEXT


class TestTranscriptSearchModeToggles:
    @pytest.mark.asyncio
    async def test_ctrl_r_toggles_regex(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_toggle_search_regex()
                await pilot.pause()
                assert app._transcript_regex is True
                assert "regex" in str(app.query_one("#search-status", Static).render())
                await app.action_toggle_search_regex()
                await pilot.pause()
                assert app._transcript_regex is False

    @pytest.mark.asyncio
    async def test_ctrl_t_toggles_content_mode(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_toggle_search_mode()
                await pilot.pause()
                assert app._transcript_mode is ContentMode.RAW
                assert "raw" in str(app.query_one("#search-status", Static).render())
                await app.action_toggle_search_mode()
                await pilot.pause()
                assert app._transcript_mode is ContentMode.TEXT

    @pytest.mark.asyncio
    async def test_content_mode_sticks_across_reopening_the_view(self) -> None:
        """`ctrl+t` is a preference for the session, not for one visit."""
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_toggle_search_mode()
                await app.action_go_back()
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause()
                assert app._transcript_mode is ContentMode.RAW

    @pytest.mark.asyncio
    async def test_toggles_are_ignored_off_the_search_view(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test():
                await app.action_toggle_search_regex()
                await app.action_toggle_search_mode()
                assert app._transcript_regex is False
                assert app._transcript_mode is ContentMode.TEXT

    @pytest.mark.asyncio
    async def test_toggling_clears_stale_results(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                assert len(app.query_one("#search-results", ListView)) == 1
                await app.action_toggle_search_regex()
                await pilot.pause()
                assert app._search_hits == []
                assert len(app.query_one("#search-results", ListView)) == 0


class TestTranscriptSearchBatches:
    @pytest.mark.asyncio
    async def test_a_batch_in_flight_when_results_are_cleared_is_dropped(self) -> None:
        """The crash this guards: `DuplicateIds` on `sr-0` mid-search.

        `ListView.clear()` yields, so a batch the outgoing scan had already
        handed to the event loop lands *during* the clear. Bumping the token
        after that await left it looking current, so it mounted `sr-0` into
        the list the fresh scan then appended its own `sr-0` to.
        """
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                stale = app._search_token
                app._apply_search_batch(stale, 1, 2, (_make_hit("aaa"),))
                await app._clear_search_results()
                # Queued before the clear, delivered after it.
                app._apply_search_batch(stale, 2, 2, (_make_hit("bbb"),))
                app._apply_search_batch(app._search_token, 1, 2, (_make_hit("ccc"),))
                results = app.query_one("#search-results", ListView)
                assert [item.id for item in results.children] == ["sr-0"]
                assert [h.session.session_id for h in app._search_hits] == ["ccc"]

    @pytest.mark.asyncio
    async def test_a_row_that_cannot_be_mounted_is_skipped(self) -> None:
        """One unrenderable result costs that result, not the session."""
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                build = app._build_search_result_item

                def explode(index, hit, max_width):
                    if hit.session.session_id == "bad":
                        raise ValueError("unmountable")
                    return build(index, hit, max_width)

                with patch.object(app, "_build_search_result_item", explode):
                    app._apply_search_batch(
                        app._search_token,
                        2,
                        2,
                        (_make_hit("bad"), _make_hit("good")),
                    )
                results = app.query_one("#search-results", ListView)
                assert [item.id for item in results.children] == ["sr-0"]
                assert [h.session.session_id for h in app._search_hits] == ["good"]
                # The row id still indexes into the hits it was built from.
                assert app._search_result_map["sr-0"].claude_session_id == "good"

    @pytest.mark.asyncio
    async def test_batch_appends_rows_and_reports_progress(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(
                    app._search_token, 10, 40, (_make_hit("aaa"), _make_hit("bbb"))
                )
                results = app.query_one("#search-results", ListView)
                assert len(results) == 2
                status = str(app.query_one("#search-status", Static).render())
                assert "10/40" in status
                assert "2 found" in status
                # First row is highlighted so Enter works straight away.
                assert results.index == 0

    @pytest.mark.asyncio
    async def test_final_batch_reports_a_summary(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 7, 7, (_make_hit(),))
                status = str(app.query_one("#search-status", Static).render())
                assert "1 session of 7 matched" in status

    @pytest.mark.asyncio
    async def test_no_transcripts_is_reported(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 0, 0, ())
                status = str(app.query_one("#search-status", Static).render())
                assert "no transcripts" in status

    @pytest.mark.asyncio
    async def test_stale_batches_are_dropped(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token - 1, 5, 5, (_make_hit(),))
                assert len(app.query_one("#search-results", ListView)) == 0

    @pytest.mark.asyncio
    async def test_batches_are_dropped_after_leaving_the_view(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                token = app._search_token
                await app.action_go_back()
                await pilot.pause()
                app._apply_search_batch(token, 5, 5, (_make_hit(),))
                assert app._search_hits == []

    @pytest.mark.asyncio
    async def test_row_shows_match_count_branch_and_snippet(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(
                    app._search_token, 1, 1, (_make_hit("abcdef12", matches=3),)
                )
                await pilot.pause()
                item = app.query_one("#search-results", ListView).children[0]
                text = " ".join(str(label.render()) for label in item.query(Label))
                assert "wt" in text
                assert "3 matches" in text
                assert "worktree/x" in text
                assert "needle" in text

    @pytest.mark.asyncio
    async def test_single_match_is_not_pluralised(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(
                    app._search_token, 1, 1, (_make_hit(matches=1),)
                )
                await pilot.pause()
                item = app.query_one("#search-results", ListView).children[0]
                text = " ".join(str(label.render()) for label in item.query(Label))
                assert "1 match" in text
                assert "1 matches" not in text

    @pytest.mark.asyncio
    async def test_long_snippets_are_truncated_to_the_panel_width(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                long_hit = _make_hit(
                    matches=1,
                    snippets=(Snippet(text="z" * 500, spans=((0, 1),)),),
                )
                app._apply_search_batch(app._search_token, 1, 1, (long_hit,))
                await pilot.pause()
                item = app.query_one("#search-results", ListView).children[0]
                snippet_label = str(item.query(Label)[1].render())
                assert snippet_label.endswith("…")
                assert len(snippet_label) < 500


class TestTranscriptSearchQuery:
    @pytest.mark.asyncio
    async def test_short_query_does_not_start_a_scan(self) -> None:
        app = SessionApp()
        with (
            _patch_git_info(),
            patch("fujimoto.cli.claude_search.list_session_logs") as mock_list,
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "n"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                mock_list.assert_not_called()
                status = str(app.query_one("#search-status", Static).render())
                assert "at least 2 characters" in status

    @pytest.mark.asyncio
    async def test_keystrokes_are_debounced_into_one_scan(self) -> None:
        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.claude_search.list_session_logs", return_value=[]
            ) as mock_list,
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                search_input = app.query_one("#search-input", Input)
                for value in ("ne", "nee", "need", "needle"):
                    search_input.value = value
                    await pilot.pause()
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert mock_list.call_count == 1

    @pytest.mark.asyncio
    async def test_invalid_regex_is_reported_without_crashing(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._transcript_regex = True
                app.query_one("#search-input", Input).value = "(unclosed"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                status = str(app.query_one("#search-status", Static).render())
                assert "invalid regex" in status

    @pytest.mark.asyncio
    async def test_enter_moves_focus_to_the_results(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                app.query_one("#search-input", Input).focus()
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is not None
                assert app.focused.id == "search-results"


class TestTranscriptSearchEndToEnd:
    @pytest.mark.asyncio
    async def test_matching_transcript_becomes_a_result_row(
        self, tmp_path: Path
    ) -> None:
        projects = tmp_path / "projects"
        _write_transcript(projects / "-fake-repo", "sess-a", "the needle is here")
        _write_transcript(projects / "-fake-repo", "sess-b", "only hay in this one")

        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.claude.log_parser.get_claude_projects_dir",
                return_value=projects,
            ),
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._search_hits) == 1
                assert app._search_hits[0].session.session_id == "sess-a"
                status = str(app.query_one("#search-status", Static).render())
                assert "1 session of 2 matched" in status

    @pytest.mark.asyncio
    async def test_default_mode_excludes_json_scaffolding_and_ctrl_t_finds_it(
        self, tmp_path: Path
    ) -> None:
        projects = tmp_path / "projects"
        _write_transcript(projects / "-fake-repo", "sess-a", "nothing relevant")

        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.claude.log_parser.get_claude_projects_dir",
                return_value=projects,
            ),
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                # `gitBranch` exists only as a JSON key, so the default
                # message-text mode must not match it.
                app.query_one("#search-input", Input).value = "gitBranch"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._search_hits == []

                # ctrl+t drops to raw, which sees the scaffolding.
                await app.action_toggle_search_mode()
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._search_hits) == 1

    @pytest.mark.asyncio
    async def test_worktree_transcripts_are_searched_too(self, tmp_path: Path) -> None:
        projects = tmp_path / "projects"
        worktree = tmp_path / "wt" / "20260826-thing"
        _write_transcript(
            projects / str(worktree).replace("/", "-"), "wt-sess", "needle in worktree"
        )

        app = SessionApp()
        with (
            _patch_git_info(worktrees=[worktree]),
            patch(
                "fujimoto.claude.log_parser.get_claude_projects_dir",
                return_value=projects,
            ),
        ):
            async with app.run_test() as pilot:
                # `_patch_git_info` materializes worktrees under its own root,
                # so point the app at the path the transcript was written for.
                app._existing_worktrees = [worktree]
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert [h.session.session_id for h in app._search_hits] == ["wt-sess"]


class TestTranscriptSearchSelection:
    @pytest.mark.asyncio
    async def test_selecting_a_result_opens_the_session_actions_menu(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit("abc123"),))
                results = app.query_one("#search-results", ListView)
                results.focus()
                results.index = 0
                await pilot.press("enter")
                await pilot.pause()
                assert len(app.query("#session-actions")) == 1
                assert app._actions_from_search is True
                assert app._selected_session is not None
                assert app._selected_session.claude_session_id == "abc123"
                assert app._selected_session.session_type == "claude"
                assert app._selected_session.path == Path("/repo/wt")

    @pytest.mark.asyncio
    async def test_cancel_returns_to_the_results(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                await app._show_session_actions(
                    app._search_result_map["sr-0"], from_search=True
                )
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                actions.index = [
                    i
                    for i, item in enumerate(actions.children)
                    if item.id == "sa-cancel"
                ][0]
                await pilot.press("enter")
                await pilot.pause()
                assert app._on_search is True
                # The hits are re-rendered rather than rescanned.
                assert len(app.query_one("#search-results", ListView)) == 1
                status = str(app.query_one("#search-status", Static).render())
                assert "1 session matched" in status

    @pytest.mark.asyncio
    async def test_escape_from_actions_returns_to_the_results(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                await app._show_session_actions(
                    app._search_result_map["sr-0"], from_search=True
                )
                await pilot.pause()
                await app.action_go_back()
                await pilot.pause()
                assert app._on_search is True
                assert len(app.query_one("#search-results", ListView)) == 1

    @pytest.mark.asyncio
    async def test_returning_lands_on_the_result_that_was_opened(self) -> None:
        """Walking a list of results shouldn't restart at the top each time."""
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(
                    app._search_token,
                    3,
                    3,
                    (_make_hit("aaa"), _make_hit("bbb"), _make_hit("ccc")),
                )
                results = app.query_one("#search-results", ListView)
                results.focus()
                results.index = 1
                await pilot.press("enter")
                await pilot.pause()
                assert app._search_selected_index == 1

                await app.action_go_back()
                await pilot.pause()
                results = app.query_one("#search-results", ListView)
                assert results.index == 1
                assert app.focused is results

    @pytest.mark.asyncio
    async def test_a_fresh_scan_forgets_the_remembered_row(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._search_selected_index = 2
                await app._clear_search_results()
                await pilot.pause()
                assert app._search_selected_index is None

    @pytest.mark.asyncio
    async def test_actions_opened_from_home_still_return_home(self) -> None:
        app = SessionApp()
        session = SessionInfo(
            name="direct-1",
            session_type="direct",
            project="test-proj",
            path=Path("/fake/repo"),
            tmux_session="test-proj/direct-1",
            is_active=True,
            branch="feat/test",
        )
        with _patch_git_info(sessions=["test-proj/direct-1"]):
            async with app.run_test() as pilot:
                await app._show_session_actions(session)
                await pilot.pause()
                assert app._actions_from_search is False
                await app.action_go_back()
                await pilot.pause()
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_resuming_a_result_launches_with_its_session_id(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit("xyz789"),))
                await app._show_session_actions(
                    app._search_result_map["sr-0"], from_search=True
                )
                await pilot.pause()
                actions = app.query_one("#session-actions", ListView)
                actions.index = [
                    i
                    for i, item in enumerate(actions.children)
                    if item.id == "sa-resume"
                ][0]
                await pilot.press("enter")
                await pilot.pause()
        assert app._launch_target is not None
        assert app._launch_target.resume_session_id == "xyz789"
        assert app._launch_target.working_dir == Path("/repo/wt")


class TestHomeFilterCaching:
    @pytest.mark.asyncio
    async def test_filter_keystrokes_do_not_reparse_transcripts(self) -> None:
        """The `/` filter must not re-read every JSONL log per keystroke."""
        calls: list[Path] = []

        def _sessions_for(path: Path) -> list[ClaudeSession]:
            calls.append(path)
            return []

        app = SessionApp()
        with _patch_git_info(claude_sessions_fn=_sessions_for):
            async with app.run_test() as pilot:
                await pilot.pause()
                app._stop_polling()  # keep the 3s poller out of the count
                baseline = len(calls)
                await pilot.press("slash")
                await pilot.pause()
                search = app.query_one("#home-search", Input)
                for value in ("a", "ab", "abc"):
                    search.value = value
                    await pilot.pause()
                assert len(calls) == baseline

    @pytest.mark.asyncio
    async def test_reopening_home_refetches_transcripts(self) -> None:
        calls: list[Path] = []

        def _sessions_for(path: Path) -> list[ClaudeSession]:
            calls.append(path)
            return []

        app = SessionApp()
        with _patch_git_info(claude_sessions_fn=_sessions_for):
            async with app.run_test() as pilot:
                await pilot.pause()
                app._stop_polling()
                baseline = len(calls)
                await app._show_create_form()
                await app._show_home()
                app._stop_polling()
                await pilot.pause()
                assert len(calls) > baseline

    @pytest.mark.asyncio
    async def test_poller_refreshes_the_render_cache(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.pause()
                app._claude_cache = None
                await app._poll_session_states()
                assert app._claude_cache is not None

    @pytest.mark.asyncio
    async def test_fork_marker_is_read_once_per_worktree(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260826-thing"
        wt.mkdir()
        app = SessionApp()
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli._is_fork_worktree", return_value=False) as mock_fork,
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                app._stop_polling()
                baseline = mock_fork.call_count
                assert baseline >= 1
                await app._refresh_home_list()
                await app._refresh_home_list()
                await pilot.pause()
                assert mock_fork.call_count == baseline


class TestTranscriptSearchGuards:
    @pytest.mark.asyncio
    async def test_action_is_a_no_op_off_the_home_screen(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await app._show_create_form()
                await pilot.pause()
                await app.action_session_search()
                await pilot.pause()
                assert app._on_search is False
                assert len(app.query("#search-input")) == 0

    @pytest.mark.asyncio
    async def test_restore_does_not_rescan_the_same_query(self) -> None:
        """Remounting the box with a preserved query must not wipe the hits."""
        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.cli.claude_search.list_session_logs", return_value=[]
            ) as mock_list,
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._transcript_query = "needle"
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                await pilot.pause()
                await app._show_session_search(restore=True)
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._search_hits) == 1
                mock_list.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_arriving_after_the_list_is_gone_is_ignored(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                # Still "on search" as far as the flags go, but the widget has
                # been removed — as happens between a teardown and its batch.
                await app.query_one("#search-results").remove()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                assert app._search_hits == []

    @pytest.mark.asyncio
    async def test_stale_regex_error_is_not_shown(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._search_failed(app._search_token - 1, "invalid regex: nope")
                status = str(app.query_one("#search-status", Static).render())
                assert "invalid regex" not in status


# -- Snippet highlighting --


def _styled(content) -> list[tuple[str, str]]:
    """(text, style) pairs of a Content, in reading order."""
    return [(content.plain[sp.start : sp.end], sp.style) for sp in content.spans]


class TestRenderSnippet:
    def test_match_is_highlighted_and_context_is_dimmed(self) -> None:
        content = _render_snippet(Snippet(text="say needle now", spans=((4, 10),)), 80)
        assert content.plain == "say needle now"
        assert _styled(content) == [
            ("say ", "dim"),
            ("needle", SNIPPET_MATCH_STYLE),
            (" now", "dim"),
        ]

    def test_every_span_is_highlighted(self) -> None:
        content = _render_snippet(
            Snippet(text="needle and needle", spans=((0, 6), (11, 17))), 80
        )
        highlighted = [
            t for t, style in _styled(content) if style == SNIPPET_MATCH_STYLE
        ]
        assert highlighted == ["needle", "needle"]

    def test_match_at_the_start_emits_no_leading_context(self) -> None:
        content = _render_snippet(Snippet(text="needle b", spans=((0, 6),)), 80)
        assert _styled(content)[0] == ("needle", SNIPPET_MATCH_STYLE)

    def test_match_at_the_end_emits_no_trailing_context(self) -> None:
        content = _render_snippet(Snippet(text="a needle", spans=((2, 8),)), 80)
        assert _styled(content)[-1] == ("needle", SNIPPET_MATCH_STYLE)

    def test_snippet_with_no_spans_is_all_dim(self) -> None:
        content = _render_snippet(Snippet(text="no match here", spans=()), 80)
        assert _styled(content) == [("no match here", "dim")]

    def test_empty_snippet_renders_nothing(self) -> None:
        assert _render_snippet(Snippet(text="", spans=()), 80).plain == ""

    def test_text_is_never_parsed_as_markup(self) -> None:
        """Transcript bytes are full of brackets; none of it may become a tag."""
        raw = '{"a": [needle]}'
        content = _render_snippet(Snippet(text=raw, spans=((7, 13),)), 80)
        assert content.plain == raw
        assert ("needle", SNIPPET_MATCH_STYLE) in _styled(content)

    def test_a_fragment_ending_in_a_bracket_keeps_its_styling(self) -> None:
        """The failure mode markup splicing has: `[` swallows the closing tag."""
        content = _render_snippet(Snippet(text="x[needle", spans=((2, 8),)), 80)
        assert content.plain == "x[needle"
        assert _styled(content) == [("x[", "dim"), ("needle", SNIPPET_MATCH_STYLE)]

    def test_a_fragment_ending_in_a_backslash_keeps_its_styling(self) -> None:
        """The other markup-splicing failure mode: `\\` escapes the closing tag."""
        content = _render_snippet(Snippet(text="path\\ needle", spans=((6, 12),)), 80)
        assert content.plain == "path\\ needle"
        assert ("needle", SNIPPET_MATCH_STYLE) in _styled(content)


class TestFitSnippet:
    def test_short_snippet_is_untouched(self) -> None:
        snippet = Snippet(text="a needle b", spans=((2, 8),))
        assert _fit_snippet(snippet, 80) == ("a needle b", ((2, 8),))

    def test_match_beyond_the_width_is_kept_on_screen(self) -> None:
        """A plain right-truncation would cut the match off entirely."""
        text = "x" * 100 + "needle" + "y" * 100
        fitted, spans = _fit_snippet(Snippet(text=text, spans=((100, 106),)), 40)
        assert len(fitted) <= 40
        assert len(spans) == 1
        start, end = spans[0]
        assert fitted[start:end] == "needle"

    def test_truncation_marks_both_elided_ends(self) -> None:
        text = "x" * 100 + "needle" + "y" * 100
        fitted, _ = _fit_snippet(Snippet(text=text, spans=((100, 106),)), 40)
        assert fitted.startswith("…")
        assert fitted.endswith("…")

    def test_match_near_the_start_keeps_the_left_edge(self) -> None:
        text = "needle" + "y" * 200
        fitted, spans = _fit_snippet(Snippet(text=text, spans=((0, 6),)), 40)
        assert not fitted.startswith("…")
        assert fitted.endswith("…")
        assert fitted[spans[0][0] : spans[0][1]] == "needle"

    def test_match_near_the_end_keeps_the_right_edge(self) -> None:
        text = "x" * 200 + "needle"
        fitted, spans = _fit_snippet(Snippet(text=text, spans=((200, 206),)), 40)
        assert fitted.startswith("…")
        assert not fitted.endswith("…")
        assert fitted[spans[0][0] : spans[0][1]] == "needle"

    def test_spans_scrolled_out_of_the_window_are_dropped(self) -> None:
        text = "needle" + "-" * 300 + "needle"
        fitted, spans = _fit_snippet(Snippet(text=text, spans=((0, 6), (306, 312))), 40)
        assert len(spans) == 1
        assert fitted[spans[0][0] : spans[0][1]] == "needle"

    def test_no_spans_still_truncates(self) -> None:
        fitted, spans = _fit_snippet(Snippet(text="z" * 200, spans=()), 40)
        assert len(fitted) <= 40
        assert spans == ()

    @pytest.mark.parametrize("width", [10, 20, 40, 80, 120])
    def test_every_span_remains_inside_the_fitted_text(self, width: int) -> None:
        """Whatever the window, a span must never index past the text."""
        import re

        text = "".join("needle" if i % 7 == 0 else "-" * 6 for i in range(40))
        spans = tuple((m.start(), m.end()) for m in re.finditer("needle", text))
        fitted, fitted_spans = _fit_snippet(Snippet(text=text, spans=spans), width)
        assert len(fitted) <= width
        for start, end in fitted_spans:
            assert 0 <= start < end <= len(fitted)
            assert fitted[start:end] == "needle"

    @pytest.mark.parametrize("width", [10, 20, 40, 80])
    def test_the_first_match_is_always_visible(self, width: int) -> None:
        text = "-" * 500 + "needle" + "-" * 500
        fitted, spans = _fit_snippet(Snippet(text=text, spans=((500, 506),)), width)
        assert spans, f"first match lost at width {width}"
        assert fitted[spans[0][0] : spans[0][1]] == "needle"


class TestHighlightedResultRows:
    @pytest.mark.asyncio
    async def test_result_row_highlights_the_match(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                await pilot.pause()
                item = app.query_one("#search-results", ListView).children[0]
                content = item.query(Label)[1].render()
                assert content.plain == _SNIPPET_TEXT
                # Resolve through a real render so the assertion covers the
                # theme lookup of `$warning`, not just the style string.
                segments = [
                    (seg.text, seg.style)
                    for seg in Console().render(content)
                    if seg.text.strip()
                ]
                highlighted = [t for t, style in segments if style and style.bold]
                assert highlighted == ["needle"]
                for text, style in segments:
                    if text == "needle":
                        # The highlight must not inherit the surrounding dim,
                        # which would wash its colour out.
                        assert not style.dim
                        assert style.color is not None
                    else:
                        assert style.dim

    @pytest.mark.asyncio
    async def test_end_to_end_scan_highlights_the_typed_term(
        self, tmp_path: Path
    ) -> None:
        projects = tmp_path / "projects"
        _write_transcript(projects / "-fake-repo", "sess-a", "the NeEdLe is here")

        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.claude.log_parser.get_claude_projects_dir",
                return_value=projects,
            ),
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._search_hits) == 1
                snippet = app._search_hits[0].snippets[0]
                start, end = snippet.spans[0]
                # Matching is case-insensitive, so the span covers the text as
                # it was written, not as it was typed.
                assert snippet.text[start:end] == "NeEdLe"


class TestTranscriptSearchCaseToggle:
    @pytest.mark.asyncio
    async def test_default_is_case_insensitive(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                assert app._transcript_case_sensitive is False
                assert "ignore case" in str(
                    app.query_one("#search-status", Static).render()
                )

    @pytest.mark.asyncio
    async def test_ctrl_i_toggles_case_sensitivity(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await pilot.press("ctrl+i")
                await pilot.pause()
                assert app._transcript_case_sensitive is True
                assert "match case" in str(
                    app.query_one("#search-status", Static).render()
                )
                await pilot.press("ctrl+i")
                await pilot.pause()
                assert app._transcript_case_sensitive is False

    @pytest.mark.asyncio
    async def test_tab_does_not_toggle_case(self) -> None:
        """Ctrl+I shares a byte with Tab; a Tab must not flip the mode."""
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await pilot.press("tab")
                await pilot.pause()
                assert app._transcript_case_sensitive is False

    @pytest.mark.asyncio
    async def test_toggle_is_ignored_off_the_search_view(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test():
                await app.action_toggle_search_case()
                assert app._transcript_case_sensitive is False

    @pytest.mark.asyncio
    async def test_toggling_case_clears_stale_results(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app._apply_search_batch(app._search_token, 1, 1, (_make_hit(),))
                await pilot.pause()
                await app.action_toggle_search_case()
                await pilot.pause()
                assert app._search_hits == []

    @pytest.mark.asyncio
    async def test_case_choice_sticks_across_reopening_the_view(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_toggle_search_case()
                await app.action_go_back()
                await pilot.pause()
                await pilot.press("s")
                await pilot.pause()
                assert app._transcript_case_sensitive is True

    @pytest.mark.asyncio
    async def test_all_three_modes_are_shown_together(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                await app.action_toggle_search_regex()
                await app.action_toggle_search_mode()
                await app.action_toggle_search_case()
                await pilot.pause()
                status = str(app.query_one("#search-status", Static).render())
                assert "regex" in status
                assert "raw" in status
                assert "match case" in status

    @pytest.mark.asyncio
    async def test_case_sensitive_scan_excludes_a_differently_cased_hit(
        self, tmp_path: Path
    ) -> None:
        projects = tmp_path / "projects"
        _write_transcript(projects / "-fake-repo", "sess-a", "the NeEdLe is here")

        app = SessionApp()
        with (
            _patch_git_info(),
            patch(
                "fujimoto.claude.log_parser.get_claude_projects_dir",
                return_value=projects,
            ),
        ):
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                app.query_one("#search-input", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._search_hits) == 1

                await app.action_toggle_search_case()
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._search_hits == []


def _write_log(path: Path, entries: list[dict]) -> Path:
    """Write a minimal Claude JSONL log and return its path."""
    import json

    lines = []
    for entry in entries:
        entry.setdefault("timestamp", "2026-03-09T12:00:00.000Z")
        lines.append(json.dumps(entry))
    path.write_text("\n".join(lines))
    return path


def _log_session(
    log: Path, cwd: Path, session_id: str = "abc12345", minute: int = 0
) -> ClaudeSession:
    return ClaudeSession(
        jsonl_path=log,
        session_id=session_id,
        state=SessionState.IDLE,
        last_entry_type=EntryType.ASSISTANT,
        stop_reason=StopReason.END_TURN,
        cwd=cwd,
        git_branch="worktree/20260309-test",
        last_activity=datetime(2026, 3, 9, 12, minute, 0, tzinfo=timezone.utc),
        title="A chat",
        first_prompt="Do the thing",
    )


class TestSessionLogViewer:
    """Reading a transcript back without starting Claude."""

    @staticmethod
    def _action_ids(app: SessionApp) -> list[str]:
        return [i.id for i in app.query_one("#session-actions", ListView).children]

    async def _open_actions(self, app: SessionApp, pilot, item_id: str) -> None:
        home_list = app.query_one("#home-list", ListView)
        for i, item in enumerate(home_list.children):
            if item.id == item_id:
                home_list.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    async def _select(self, app: SessionApp, pilot, list_id: str, item_id: str) -> None:
        lst = app.query_one(list_id, ListView)
        for i, item in enumerate(lst.children):
            if item.id == item_id:
                lst.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    @staticmethod
    def _body_texts(app: SessionApp) -> list[str]:
        """Prose bodies only — a collapsible's body is nested, not a child."""
        return [str(w.visual) for w in app.query("#log-messages > .log-body")]

    @staticmethod
    def _tool_body_texts(app: SessionApp) -> list[str]:
        return [str(w.visual) for w in app.query("Collapsible .log-body")]

    @pytest.mark.asyncio
    async def test_menu_item_sits_between_resume_and_terminal(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_fake_claude_session(wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                ids = self._action_ids(app)
                assert ids.index("sa-resume-picker") < ids.index("sa-viewlog")
                assert ids.index("sa-viewlog") < ids.index("sa-terminal")

    @pytest.mark.asyncio
    async def test_absent_without_previous_sessions(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                assert "sa-viewlog" not in self._action_ids(app)

    @pytest.mark.asyncio
    async def test_single_transcript_opens_directly(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "Do the thing [brackets]"}},
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "On it."}]},
                },
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert len(app.query("#log-panel")) == 1
                assert len(app.query("#log-picker")) == 0
                # Markup in message bodies is escaped, not interpreted.
                assert self._body_texts(app) == ["Do the thing [brackets]", "On it."]
                # Nothing was launched — this is a read-only view.
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_no_hint_row_under_the_transcript(self, tmp_path: Path) -> None:
        """A grey strip under a screenful of transcript reads as a footer.

        Everything it used to say — `/`, Escape — is in the app footer, and the
        fold markers give away that a tool row opens.
        """
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            }
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert len(app.query("#log-panel .hint")) == 0
                # The messages pane is the last thing in the panel, so it gets
                # the rest of the height instead of leaving a row for the hint.
                assert app.query_one("#log-panel").children[-1].id == "log-messages"

    @pytest.mark.asyncio
    async def test_escape_returns_home(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                await pilot.press("escape")
                await pilot.pause()
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_empty_transcript_says_so(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(tmp_path / "s.jsonl", [{"type": "file-history-snapshot"}])
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                rendered = " ".join(
                    str(w.visual) for w in app.query("#log-panel Static")
                )
                assert "no messages" in rendered

    @pytest.mark.asyncio
    async def test_unreadable_log_shows_error(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(tmp_path / "gone.jsonl", wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert len(app.query("#log-panel")) == 0
                assert "Error:" in " ".join(
                    str(w.visual) for w in app.query("#main > Static")
                )

    @pytest.mark.asyncio
    async def test_multiple_transcripts_show_picker(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        first = _write_log(
            tmp_path / "a.jsonl", [{"type": "user", "message": {"content": "first"}}]
        )
        second = _write_log(
            tmp_path / "b.jsonl", [{"type": "user", "message": {"content": "second"}}]
        )
        candidates = [
            _log_session(first, wt, "aaa11111", minute=1),
            _log_session(second, wt, "bbb22222", minute=0),
        ]
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: candidates,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert len(app.query("#log-picker")) == 1
                await self._select(app, pilot, "#log-picker", "lp-1")
                assert self._body_texts(app) == ["second"]

    @pytest.mark.asyncio
    async def test_picker_cancel_returns_to_actions(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "a.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        candidates = [
            _log_session(log, wt, "aaa11111", minute=1),
            _log_session(log, wt, "bbb22222", minute=0),
        ]
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: candidates,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                await self._select(app, pilot, "#log-picker", "lp-cancel")
                assert "sa-viewlog" in self._action_ids(app)

    @pytest.mark.asyncio
    async def test_claude_row_opens_its_own_transcript(self, tmp_path: Path) -> None:
        log = _write_log(
            tmp_path / "s.jsonl",
            [{"type": "user", "message": {"content": "from the claude row"}}],
        )
        cs = _log_session(log, tmp_path, "ccc33333")
        with _patch_git_info(claude_sessions_fn=lambda _p: [cs]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, f"cs-{cs.session_id}")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert self._body_texts(app) == ["from the claude row"]

    @pytest.mark.asyncio
    async def test_claude_row_without_matching_log_errors(self, tmp_path: Path) -> None:
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        cs = _log_session(log, tmp_path, "ccc33333")
        with _patch_git_info(claude_sessions_fn=lambda _p: [cs]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, f"cs-{cs.session_id}")
                # The row's transcript disappears between listing and viewing.
                with patch("fujimoto.cli.get_sessions_for_path", return_value=[]):
                    await self._select(app, pilot, "#session-actions", "sa-viewlog")
                assert "Session log not found" in " ".join(
                    str(w.visual) for w in app.query("#main > Static")
                )

    @pytest.mark.asyncio
    async def test_tool_calls_collapse_to_one_line(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "On it."},
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "grep -rn needle src/"},
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "content": "a.txt\nb.txt\nc.txt"}
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")

                collapsibles = list(app.query(Collapsible))
                # The result is folded into its call, so there is one row, not two.
                assert len(collapsibles) == 1
                # Folded away by default — the prose is what the viewer is for.
                assert collapsibles[0].collapsed is True
                assert collapsibles[0].title == "⚒ Bash  command: grep -rn needle src/"
                # Only the prose is rendered as an ordinary body row.
                assert self._body_texts(app) == ["On it."]
                # Opening the call shows its arguments and then its output.
                assert self._tool_body_texts(app) == [
                    "command: grep -rn needle src/",
                    "a.txt\nb.txt\nc.txt",
                ]

    @pytest.mark.asyncio
    async def test_expanded_tool_body_drops_the_repeated_name(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            }
                        ]
                    },
                }
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                await self._select(app, pilot, "#session-actions", "sa-viewlog")
                # Tab reaches the collapsible's title, Enter opens it — the
                # viewer stays usable without a mouse.
                await pilot.press("tab")
                await pilot.press("enter")
                await pilot.pause()
                assert app.query(Collapsible).first().collapsed is False
                # The title already says "Bash"; the body carries the arguments.
                assert self._tool_body_texts(app) == ["command: ls"]

    def test_result_summary_is_singular_for_one_line(self) -> None:
        msg = TranscriptMessage(
            "tool_result", "just one", datetime(2026, 3, 9, tzinfo=timezone.utc)
        )
        assert _tool_summary(msg).startswith("↳ Result (1 line)")

    def test_tool_summary_without_arguments_is_just_the_name(self) -> None:
        msg = TranscriptMessage(
            "tool_use", "Read", datetime(2026, 3, 9, tzinfo=timezone.utc)
        )
        assert _tool_summary(msg) == "⚒ Read"

    def test_claude_label_is_purple(self) -> None:
        # The role label's colour is a deliberate choice, not a theme default.
        assert ".log-assistant {\n    color: #a78bfa;\n}" in CSS

    @staticmethod
    def _tool_run(count: int, names: list[str] | None = None) -> list[dict]:
        """A run of `count` tool calls, each followed by its result."""
        names = names or ["Bash"]
        entries: list[dict] = []
        for i in range(count):
            entries.append(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": names[i % len(names)],
                                "input": {"command": f"step {i}"},
                            }
                        ]
                    },
                }
            )
            entries.append(
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "content": f"out {i}"}]
                    },
                }
            )
        return entries

    async def _open_log(self, app: SessionApp, pilot) -> None:
        await self._open_actions(app, pilot, "wt-20260309-test")
        await self._select(app, pilot, "#session-actions", "sa-viewlog")

    @pytest.mark.asyncio
    async def test_a_run_of_calls_folds_into_one_row(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [{"type": "user", "message": {"content": "go"}}]
            + self._tool_run(10, ["Bash", "Read", "Edit"])
            + [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Done."}]},
                }
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(app, pilot)

                # Twenty tool messages, but only one row at the top level.
                runs = list(app.query(".log-tool-run"))
                assert len(runs) == 1
                run = runs[0]
                assert isinstance(run, Collapsible)
                assert run.collapsed is True
                assert run.title == "⚒ 10 tool calls  Bash, Read, Edit"
                # The prose either side is untouched.
                assert self._body_texts(app) == ["go", "Done."]

                # Opening the run reveals the calls, each still folded.
                run.collapsed = False
                await pilot.pause()
                nested = list(run.query(".log-tool"))
                # Ten calls, not ten calls plus ten results.
                assert len(nested) == 10
                assert all(c.collapsed for c in nested)

    @pytest.mark.asyncio
    async def test_a_lone_call_is_not_wrapped(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(tmp_path / "s.jsonl", self._tool_run(1))
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(app, pilot)
                # Wrapping a single row in another would only add a keystroke.
                assert len(app.query(".log-tool-run")) == 0
                assert len(app.query(".log-tool")) == 1

    @pytest.mark.asyncio
    async def test_runs_are_split_by_the_prose_between_them(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            self._tool_run(2)
            + [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Halfway."}]},
                }
            ]
            + self._tool_run(3),
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(app, pilot)
                runs = list(app.query(".log-tool-run"))
                assert [r.title for r in runs] == [
                    "⚒ 2 tool calls  Bash",
                    "⚒ 3 tool calls  Bash",
                ]

    def test_run_title_caps_the_tool_names_it_lists(self) -> None:
        ts = datetime(2026, 3, 9, tzinfo=timezone.utc)
        run = [
            TranscriptMessage("tool_use", name, ts)
            for name in ("Bash", "Read", "Edit", "Grep", "Write", "Glob")
        ]
        assert _tool_run_title(run) == "⚒ 6 tool calls  Bash, Read, Edit, Grep, +2 more"

    @pytest.mark.asyncio
    async def test_parallel_calls_pair_with_their_own_results(
        self, tmp_path: Path
    ) -> None:
        # Parallel calls arrive as several tool_use blocks followed by several
        # results, so position alone would pair each call with the wrong reply.
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Read",
                                "input": {"path": "a.py"},
                            },
                            {
                                "type": "tool_use",
                                "id": "t2",
                                "name": "Grep",
                                "input": {"pattern": "needle"},
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t2",
                                "content": "grep output",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "t1",
                                "content": "read output",
                            },
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(app, pilot)
                calls = list(app.query(".log-tool-run")[0].query(".log-tool"))
                assert [c.title for c in calls] == [
                    "⚒ Read  path: a.py",
                    "⚒ Grep  pattern: needle",
                ]
                # Results are matched by tool_use_id, not by arrival order.
                assert [str(w.visual) for w in calls[0].query(".log-body")] == [
                    "path: a.py",
                    "read output",
                ]
                assert [str(w.visual) for w in calls[1].query(".log-body")] == [
                    "pattern: needle",
                    "grep output",
                ]

    @pytest.mark.asyncio
    async def test_an_unclaimed_result_still_gets_a_row(self, tmp_path: Path) -> None:
        # A transcript can open mid-flight, with a reply whose call was never
        # recorded. Dropping it would silently lose transcript content.
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "content": "orphaned output"}
                        ]
                    },
                }
            ],
        )
        with _patch_git_info(
            sessions=["test-proj/20260309-test"],
            worktrees=[wt],
            claude_sessions_fn=lambda _p: [_log_session(log, wt)],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(app, pilot)
                rows = list(app.query(".log-tool"))
                assert len(rows) == 1
                assert str(rows[0].title).startswith("↳ Result (1 line)")
                assert self._tool_body_texts(app) == ["orphaned output"]

    def test_results_pair_positionally_when_a_log_has_no_ids(self) -> None:
        ts = datetime(2026, 3, 9, tzinfo=timezone.utc)
        run = [
            TranscriptMessage("tool_use", "Bash\ncommand: one", ts),
            TranscriptMessage("tool_result", "first out", ts),
            TranscriptMessage("tool_use", "Bash\ncommand: two", ts),
            TranscriptMessage("tool_result", "second out", ts),
        ]
        pairs = _pair_results(run)
        assert [(call.text.splitlines()[1], result.text) for call, result in pairs] == [
            ("command: one", "first out"),
            ("command: two", "second out"),
        ]

    def test_a_call_with_no_result_pairs_with_none(self) -> None:
        ts = datetime(2026, 3, 9, tzinfo=timezone.utc)
        run = [TranscriptMessage("tool_use", "Bash\ncommand: hung", ts, "t1")]
        assert _pair_results(run) == [(run[0], None)]


class TestSessionLogSearch:
    """`/` inside the session log viewer: highlight, count, n/N navigation."""

    async def _open_log(self, pilot, app: SessionApp, log: Path, wt: Path) -> None:
        await app._show_session_log(_log_session(log, wt))
        await pilot.pause()

    @staticmethod
    def _status(app: SessionApp) -> str:
        return str(app.query_one("#log-search-status", Static).render())

    @staticmethod
    def _match_texts(app: SessionApp) -> list[str]:
        return [str(w.visual) for w in app._log_matches]

    @pytest.mark.asyncio
    async def test_slash_arms_the_box_and_matches_are_tagged(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "find the needle"}},
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "no hay here"}]},
                },
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "needle again"}]},
                },
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                assert app.query_one("#log-search", Input).display is False

                await pilot.press("slash")
                await pilot.pause()
                assert app._log_searching is True
                assert app.query_one("#log-search", Input).display is True
                assert app.focused is app.query_one("#log-search", Input)

                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert self._match_texts(app) == ["find the needle", "needle again"]
                assert "1 of 2 matching messages" in self._status(app)

    @pytest.mark.asyncio
    async def test_n_and_shift_n_walk_the_matches_and_wrap(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "needle one"}},
                {"type": "user", "message": {"content": "needle two"}},
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                # A fresh search lands on the first match.
                assert app._log_match_index == 0
                assert app._log_matches[0].has_class("log-match-current")

                # The Input holds focus, so drive the actions directly — a
                # plain `n` would be typed into the query box.
                await app.action_log_next_match()
                assert app._log_match_index == 1
                assert not app._log_matches[0].has_class("log-match-current")
                assert "2 of 2" in self._status(app)

                await app.action_log_next_match()
                assert app._log_match_index == 0
                await app.action_log_prev_match()
                assert app._log_match_index == 1

    @pytest.mark.asyncio
    async def test_enter_hands_focus_to_the_messages_so_n_works(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "needle one"}},
                {"type": "user", "message": {"content": "needle two"}},
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                assert app.focused is app.query_one("#log-messages")
                await pilot.press("n")
                await pilot.pause()
                assert app._log_match_index == 1

    @pytest.mark.asyncio
    async def test_a_match_inside_a_tool_call_opens_the_fold(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Bash",
                                "input": {"command": "grep needle ."},
                            }
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                assert app.query_one(Collapsible).collapsed is True

                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                # A match nothing can scroll to is worse than no match.
                assert app.query_one(Collapsible).collapsed is False
                assert len(app._log_matches) == 1

    @pytest.mark.asyncio
    async def test_no_matches_says_so(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hay"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._log_matches == []
                assert "no matches" in self._status(app)

    @pytest.mark.asyncio
    async def test_ctrl_r_switches_to_regex_and_a_bad_one_is_reported(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "a1b2"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "a.b"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                # Literal by default, so the dot doesn't match "1".
                assert app._log_matches == []
                assert "literal" in self._status(app)

                await app.action_toggle_search_regex()
                await pilot.pause()
                assert app._log_regex is True
                assert "regex" in self._status(app)
                assert len(app._log_matches) == 1

                app.query_one("#log-search", Input).value = "(unclosed"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._log_matches == []
                assert "regex" in self._status(app)
                assert app._log_error is not None

    @pytest.mark.asyncio
    async def test_ctrl_i_switches_to_case_sensitive(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "Needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._log_matches) == 1

                await app.action_toggle_search_case()
                await pilot.pause()
                assert app._log_case_sensitive is True
                assert "match case" in self._status(app)
                assert app._log_matches == []

    @pytest.mark.asyncio
    async def test_escape_drops_the_search_before_leaving_the_view(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._log_matches) == 1

                # First escape (from the query box) only clears the search.
                app.query_one("#log-search", Input).focus()
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                assert app._on_log is True
                assert app._log_query == ""
                assert app._log_matches == []
                assert app.query_one("#log-search", Input).display is False

                # The next one leaves the viewer.
                await pilot.press("escape")
                await pilot.pause()
                assert len(app.query("#home-list")) == 1

    @pytest.mark.asyncio
    async def test_escape_from_the_messages_pane_also_drops_the_search_first(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                app.query_one("#log-messages").focus()
                await pilot.press("escape")
                await pilot.pause()
                assert app._on_log is True
                assert app._log_query == ""

    @pytest.mark.asyncio
    async def test_typing_restarts_the_debounce_rather_than_stacking_renders(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                box = app.query_one("#log-search", Input)
                box.value = "nee"
                await pilot.pause()
                first = app._log_debounce
                assert first is not None
                box.value = "needle"
                await pilot.pause()
                assert app._log_debounce is not first
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._log_debounce is None
                assert len(app._log_matches) == 1

    @pytest.mark.asyncio
    async def test_typing_past_a_re_render_appends_rather_than_replacing(
        self, tmp_path: Path
    ) -> None:
        """A re-render refocuses the box; focus must not select what's in it.

        Textual selects an Input's whole value on focus by default, so without
        `select_on_focus=False` the first keystroke after a debounced re-render
        wiped everything typed before it.
        """
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                await pilot.pause()
                await pilot.press("n", "e", "e")
                # Let the debounce fire, which remounts and refocuses the box.
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                box = app.query_one("#log-search", Input)
                assert box.selection.is_empty
                assert app.focused is box

                await pilot.press("d", "l", "e")
                assert box.value == "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._log_matches) == 1

    @pytest.mark.asyncio
    async def test_a_query_updates_bodies_in_place_without_remounting(
        self, tmp_path: Path
    ) -> None:
        """The panel must survive a query change — rebuilding it is the bug.

        A full rebuild costs about half a second on a real transcript and takes
        the query box down with it, so the box loses focus mid-keystroke.
        """
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "needle one"}},
                {"type": "user", "message": {"content": "only hay"}},
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                await pilot.pause()
                panel = app.query_one("#log-panel")
                box = app.query_one("#log-search", Input)
                bodies = list(app._log_bodies)

                box.value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                # Same widgets throughout — only their content changed.
                assert app.query_one("#log-panel") is panel
                assert app.query_one("#log-search", Input) is box
                assert app._log_bodies == bodies
                assert app.focused is box
                assert app._log_matches == [bodies[0].widget]

                # And a narrowed query re-highlights the same widgets again.
                box.value = "hay"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.query_one("#log-panel") is panel
                assert app._log_matches == [bodies[1].widget]
                assert not bodies[0].widget.has_class("log-match")

    @pytest.mark.asyncio
    async def test_a_stale_scan_is_dropped(self, tmp_path: Path) -> None:
        """A scan can land after the query moved on; the token is what catches it."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._log_matches) == 1

                stale = app._log_search_token - 1
                app._apply_log_search(stale, [()] * len(app._log_bodies))
                assert len(app._log_matches) == 1

    @pytest.mark.asyncio
    async def test_a_run_of_tool_calls_folds_back_up_when_the_query_changes(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Bash",
                                "input": {"command": "grep needle ."},
                            },
                            {
                                "type": "tool_use",
                                "id": "t2",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            },
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                run = app.query_one(".log-tool-run", Collapsible)
                assert run.collapsed is True

                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                # The run and the matching call both open; the other stays shut.
                assert run.collapsed is False
                calls = list(app.query(".log-tool-run .log-tool").results(Collapsible))
                assert [c.collapsed for c in calls] == [False, True]

                app.query_one("#log-search", Input).value = "nothing here"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert run.collapsed is True
                assert all(c.collapsed for c in calls)

    @pytest.mark.asyncio
    async def test_slash_off_the_viewer_is_inert(self) -> None:
        """`check_action` hides it, but the action must still be safe to call."""
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await app.action_log_search()
                await pilot.pause()
                assert app._log_searching is False

    @pytest.mark.asyncio
    async def test_escape_mid_keystroke_cancels_the_pending_scan(
        self, tmp_path: Path
    ) -> None:
        """Clearing before the debounce fires must not leave it armed."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "need"
                await pilot.pause()
                assert app._log_debounce is not None

                await app._clear_log_search()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app._log_debounce is None
                assert app._log_query == ""
                assert app._log_matches == []

    @pytest.mark.asyncio
    async def test_a_new_transcript_starts_unsearched(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                await app.action_toggle_search_regex()
                await pilot.pause()

                await self._open_log(pilot, app, log, wt)
                assert app._log_query == ""
                assert app._log_searching is False
                # The regex/case choices persist, as they do in `s`.
                assert app._log_regex is True

    @pytest.mark.asyncio
    async def test_leaving_the_viewer_drops_the_match_list(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_log(pilot, app, log, wt)
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                await app._show_home()
                await pilot.pause()
                assert app._on_log is False
                assert app._log_matches == []
                # `n` off the viewer is inert, not a crash.
                await app.action_log_next_match()


class TestContextAwareBindings:
    """The footer only advertises keys that do something in the current view."""

    @staticmethod
    def _footer_labels(app: SessionApp) -> set[str]:
        """Descriptions of the bindings the footer is actually showing."""
        return {
            binding.description
            for _, binding, _, _ in app.screen.active_bindings.values()
            if binding.show
        }

    @pytest.mark.asyncio
    async def test_slash_still_opens_the_right_search_in_each_view(
        self, tmp_path: Path
    ) -> None:
        """Two bindings share `/`; the disabled one must fall through."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.press("slash")
                await pilot.pause()
                assert app._searching is True
                assert app.focused is app.query_one("#home-search", Input)

                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                await pilot.press("slash")
                await pilot.pause()
                assert app._log_searching is True
                assert app.focused is app.query_one("#log-search", Input)

    @pytest.mark.asyncio
    async def test_home_offers_filter_and_transcript_search_but_not_n(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                assert app.check_action("search", ()) is True
                assert app.check_action("session_search", ()) is True
                # False, not None: Textual greys a None binding out but hides a
                # False one, and hiding is the point.
                assert app.check_action("log_search", ()) is False
                assert app.check_action("log_next_match", ()) is False
                assert app.check_action("toggle_search_regex", ()) is False
                await pilot.pause()
                assert self._footer_labels(app) == {
                    "Quit",
                    "Back",
                    "Filter",
                    "Search transcripts",
                    "Refresh",
                    "Prompts",
                    "Messages",
                    "Launch with options",
                }

    @pytest.mark.asyncio
    async def test_log_viewer_offers_slash_and_match_keys_but_not_s(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "needle"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert app.check_action("search", ()) is False
                assert app.check_action("log_search", ()) is True
                assert app.check_action("session_search", ()) is False
                assert app.check_action("toggle_search_regex", ()) is True
                assert app.check_action("toggle_search_mode", ()) is False
                # Nothing to step through until a query matches something.
                assert app.check_action("log_next_match", ()) is False
                # `/` reads as Search here, not Filter — same key, two bindings.
                labels = self._footer_labels(app)
                assert "Search" in labels
                assert "Filter" not in labels
                assert "Search transcripts" not in labels
                # Regex and case apply here; raw-vs-text does not.
                assert {"Regex", "Match case"} <= labels
                assert "Raw/text" not in labels
                # `r` only rebuilds the home list, so it has nothing to offer.
                assert app.check_action("refresh", ()) is False
                assert "Refresh" not in labels

                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.check_action("log_next_match", ()) is True
                assert app.check_action("log_prev_match", ()) is True
                # Not in the footer while the query box holds focus: a plain
                # letter would be typed into it, so Textual withholds it.
                await pilot.press("enter")
                await pilot.pause()
                assert {"Next match", "Previous match"} <= self._footer_labels(app)

    @pytest.mark.asyncio
    async def test_transcript_search_offers_all_three_mode_toggles(self) -> None:
        app = SessionApp()
        with _patch_git_info():
            async with app.run_test() as pilot:
                await pilot.press("s")
                await pilot.pause()
                assert app.check_action("toggle_search_mode", ()) is True
                assert app.check_action("toggle_search_case", ()) is True
                assert app.check_action("session_search", ()) is False
                assert app.check_action("quit", ()) is True
                # The chords are the only way to discover these modes, and the
                # query box has focus here — a chord still reaches the footer
                # from there, which is why they aren't plain letters.
                assert app.focused is app.query_one("#search-input", Input)
                assert {"Regex", "Raw/text", "Match case"} <= self._footer_labels(app)


class TestHighlight:
    """Marking up transcript text for the log viewer's `/` search."""

    @staticmethod
    def _spans(text: str, query: str, **kwargs):
        from fujimoto.claude.search import compile_matcher

        return _match_spans(text, compile_matcher(query, **kwargs))

    def test_no_matcher_means_no_spans_and_untouched_text(self) -> None:
        assert _match_spans("plain [text]", None) == ()
        assert str(_highlight("plain [text]", ())) == "plain [text]"

    def test_matches_are_located_and_styled(self) -> None:
        text = "a needle in a needle"
        spans = self._spans(text, "needle")
        assert spans == ((2, 8), (14, 20))
        content = _highlight(text, spans)
        # Spans are styled; the text itself is untouched.
        assert str(content) == text
        assert [span.style for span in content.spans] == [LOG_MATCH_STYLE] * 2

    def test_brackets_are_not_parsed_as_markup(self) -> None:
        text = '{"a": [needle'
        assert str(_highlight(text, self._spans(text, "needle"))) == text

    def test_zero_width_matches_are_dropped(self) -> None:
        # `x*` matches empty at every position. There is nothing to highlight
        # and nothing to scroll to, so counting them would only inflate the
        # tally the status line reports.
        assert self._spans("abc", "x*", regex=True) == ()

    def test_case_insensitivity_is_the_matcher_s_business(self) -> None:
        assert self._spans("Needle", "needle") == ((0, 6),)
        assert self._spans("Needle", "needle", case_sensitive=True) == ()


class TestTranscriptMarkupSafety:
    """Transcript text is arbitrary bytes; nothing built from it may be markup.

    A real `Bash` call whose command contained `[ "$(gh run list --workflow=…`
    crashed the viewer with `MarkupError: Expected markup value` — the `[` in a
    shell test opened a console tag Textual then failed to close.
    """

    @pytest.mark.asyncio
    async def test_a_bracket_in_a_tool_title_does_not_crash_the_viewer(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        command = 'until [ "$(gh run list --workflow=post-deploy.yml)" ]; do :; done'
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Bash",
                                "input": {"command": command},
                            }
                        ]
                    },
                },
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                title = app.query_one(Collapsible).title
                # The bracket survives verbatim rather than opening a tag.
                assert 'until [ "$(gh run list' in str(title)

    @pytest.mark.asyncio
    async def test_a_bracket_in_the_header_does_not_crash_the_viewer(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        cs = replace(_log_session(log, wt), title="fix [DA-494] uniqueness")
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(cs)
                await pilot.pause()
                header = str(app.query_one("#log-panel .form-label", Label).visual)
                assert header == "fix [DA-494] uniqueness"

    @pytest.mark.asyncio
    async def test_a_bracket_in_a_picker_row_does_not_crash(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        sessions = [
            replace(
                _log_session(log, wt, "aaa11111", minute=1),
                title="fix [DA-494]",
                first_prompt='run until [ "$(gh run list)" ]',
            ),
            _log_session(log, wt, "bbb22222", minute=0),
        ]
        session = SessionInfo(
            name="20260309-test",
            session_type="worktree",
            project="test-proj",
            path=wt,
            tmux_session="test-proj/20260309-test",
            is_active=False,
            branch="worktree/20260309-test",
        )
        with _patch_git_info(worktrees=[wt], claude_sessions_fn=lambda _p: sessions):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_log_picker(session)
                await pilot.pause()
                # Children compose on mount, so the picker has to be on screen.
                rendered = " ".join(
                    str(label.visual) for label in app.query("#log-picker Label")
                )
                assert "fix [DA-494]" in rendered
                assert 'until [ "$(gh run list)" ]' in rendered


class TestRawTranscriptFallback:
    """A log the parser can't structure is still readable, not an error screen."""

    @staticmethod
    def _rows(app: SessionApp) -> list[str]:
        return [str(w.visual) for w in app.query("#log-messages .log-body")]

    @pytest.mark.asyncio
    async def test_a_parser_crash_falls_back_to_the_raw_log(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [{"type": "user", "message": {"content": "the needle"}}],
        )
        with (
            _patch_git_info(worktrees=[wt]),
            patch(
                "fujimoto.cli.read_transcript",
                side_effect=AttributeError("'list' object has no attribute 'get'"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert len(app.query("#log-panel")) == 1
                warning = str(app.query_one("#log-raw-warning", Static).visual)
                assert "showing the raw log" in warning
                # The exception is named, so the shape can be chased down.
                assert "AttributeError" in warning
                assert '"content": "the needle"' in self._rows(app)[0]

    @pytest.mark.asyncio
    async def test_the_raw_view_is_still_searchable(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "the needle"}},
                {"type": "user", "message": {"content": "only hay"}},
            ],
        )
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.read_transcript", side_effect=TypeError("boom")),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(app._log_matches) == 1
                assert app._log_match_index == 0

    @pytest.mark.asyncio
    async def test_a_render_crash_falls_back_to_the_raw_log(
        self, tmp_path: Path
    ) -> None:
        """Parsing is only half the risk — a widget can reject the text too."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [{"type": "user", "message": {"content": "the needle"}}],
        )
        with (
            _patch_git_info(worktrees=[wt]),
            patch(
                "fujimoto.cli._render_transcript",
                side_effect=MarkupError("Expected markup value"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert len(app.query("#log-panel")) == 1
                warning = str(app.query_one("#log-raw-warning", Static).visual)
                assert "MarkupError" in warning
                assert '"content": "the needle"' in self._rows(app)[0]

    @pytest.mark.asyncio
    async def test_a_raw_render_crash_is_an_error_screen(self, tmp_path: Path) -> None:
        """Nothing simpler left to draw once the raw view itself fails."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.read_transcript", side_effect=TypeError("boom")),
            patch("fujimoto.cli._log_body", side_effect=ValueError("nope")),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert len(app.query("#log-panel")) == 0
                assert "Could not display this log" in " ".join(
                    str(w.visual) for w in app.query("#main > Static")
                )

    @pytest.mark.asyncio
    async def test_an_unreadable_file_is_still_an_error(self, tmp_path: Path) -> None:
        """There is nothing to fall back *to* when the file can't be read."""
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.read_transcript", side_effect=TypeError("boom")),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(tmp_path / "gone.jsonl", wt))
                await pilot.pause()
                assert len(app.query("#log-panel")) == 0
                assert "Error:" in " ".join(
                    str(w.visual) for w in app.query("#main > Static")
                )

    @pytest.mark.asyncio
    async def test_a_healthy_log_shows_no_warning(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert app._log_parse_error is None
                assert len(app.query("#log-raw-warning")) == 0

    @pytest.mark.asyncio
    async def test_opening_a_good_log_next_clears_the_fallback(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                with patch(
                    "fujimoto.cli.read_transcript", side_effect=TypeError("boom")
                ):
                    await app._show_session_log(_log_session(log, wt))
                    await pilot.pause()
                    assert app._log_parse_error is not None

                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                assert app._log_parse_error is None
                assert app._log_raw_lines == []
                assert len(app.query("#log-raw-warning")) == 0


class TestLogViewerDebugInventory:
    """What --debug records about reading and searching one transcript."""

    @pytest.fixture(autouse=True)
    def _debug_on(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.enable(redact=False, log_dir=tmp_path / "logs")
        yield
        debug.disable()

    def _log_text(self, tmp_path: Path, subdir: str = "logs") -> str:
        # Newest wins, for the reason `TestDebugHomeInventory` says: a test that
        # re-enables the logger leaves the fixture's file alongside its own.
        logs = sorted(
            (tmp_path / subdir).glob("*.log"), key=lambda p: p.stat().st_mtime
        )
        return logs[-1].read_text()

    @pytest.mark.asyncio
    async def test_opening_and_searching_a_transcript_is_logged(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [
                {"type": "user", "message": {"content": "the needle"}},
                {"type": "user", "message": {"content": "only hay"}},
            ],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "needle"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
        text = self._log_text(tmp_path)
        assert "tui.log_view" in text
        assert "messages=2" in text
        assert "raw=no" in text
        assert "log_search.start query=needle chars=6" in text
        assert "log_search.done" in text
        # One body matched out of two, and only that one was repainted.
        assert "matching_bodies=1" in text
        assert "repainted=1" in text

    @pytest.mark.asyncio
    async def test_the_query_is_redacted(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.disable()
        # Its own directory, so the fixture's unredacted log cannot be the one
        # this test reads back.
        debug.enable(redact=True, log_dir=tmp_path / "redacted")
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl",
            [{"type": "user", "message": {"content": "my-secret-term"}}],
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                await pilot.press("slash")
                app.query_one("#log-search", Input).value = "my-secret-term"
                await pilot.pause(app.SEARCH_DEBOUNCE * 2)
                await app.workers.wait_for_complete()
                await pilot.pause()
        text = self._log_text(tmp_path, "redacted")
        assert "log_search.start" in text
        assert "chars=14" in text
        assert "my-secret-term" not in text

    @pytest.mark.asyncio
    async def test_a_stale_scan_says_why_it_was_dropped(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
                app._apply_log_search(app._log_search_token - 1, [()])
        text = self._log_text(tmp_path)
        assert "log_search.dropped" in text

    @pytest.mark.asyncio
    async def test_the_raw_fallback_reports_the_shape_that_defeated_it(
        self, tmp_path: Path
    ) -> None:
        """The traceback is the report — an unknown entry shape is a bug."""
        wt = tmp_path / "20260309-test"
        log = _write_log(
            tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "hi"}}]
        )
        with (
            _patch_git_info(worktrees=[wt]),
            patch(
                "fujimoto.cli.read_transcript",
                side_effect=AttributeError("'list' object has no attribute 'get'"),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_session_log(_log_session(log, wt))
                await pilot.pause()
        text = self._log_text(tmp_path)
        assert "claude.transcript_unparsed" in text
        assert "AttributeError" in text
        assert "Traceback" in text
        assert "tui.log_raw_fallback" in text
        assert "claude.read_raw" in text
        assert "raw=yes" in text


class TestSessionOrdering:
    """Every home-screen group reads newest-first, by real creation order."""

    def test_natural_key_compares_numbers_numerically(self) -> None:
        from fujimoto.cli import _natural_key

        assert _natural_key("direct-2") < _natural_key("direct-10")
        assert _natural_key("20260308-a") < _natural_key("20260309-a")

    def test_parse_created_tolerates_a_missing_or_junk_stamp(self) -> None:
        from fujimoto.cli import _parse_created

        assert _parse_created("") == 0.0
        assert _parse_created("not-a-date") == 0.0
        assert _parse_created("2026-09-22T10:00:00+00:00") > 0.0

    def test_creation_time_of_a_missing_directory_is_zero(self, tmp_path: Path) -> None:
        from fujimoto.cli import _creation_time

        assert _creation_time(tmp_path / "gone") == 0.0
        assert _creation_time(tmp_path) > 0.0

    @staticmethod
    def _row_ids(app: SessionApp) -> list[str]:
        return [
            item.id
            for item in app.query_one("#home-list").children
            if item.id and (item.id.startswith("wt-") or item.id.startswith("ds-"))
        ]

    @pytest.mark.asyncio
    async def test_stopped_sessions_ordered_by_created_stamp(
        self, tmp_path: Path
    ) -> None:
        """Two sessions made the same day still have a defined order."""
        records = {
            "test-proj/wt-early": _record(
                tmp_path, name="wt-early", created="2026-09-22T09:00:00+00:00"
            ),
            "test-proj/wt-late": _record(
                tmp_path, name="wt-late", created="2026-09-22T17:00:00+00:00"
            ),
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == ["wt-wt-late", "wt-wt-early"]

    @pytest.mark.asyncio
    async def test_parked_sessions_ordered_among_themselves(
        self, tmp_path: Path
    ) -> None:
        records = {
            "test-proj/wt-a": _record(
                tmp_path,
                name="wt-a",
                stop_kind=StopKind.PARKED,
                created="2026-09-22T09:00:00+00:00",
            ),
            "test-proj/wt-b": _record(
                tmp_path,
                name="wt-b",
                stop_kind=StopKind.PARKED,
                created="2026-09-22T18:00:00+00:00",
            ),
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == ["wt-wt-b", "wt-wt-a"]

    @pytest.mark.asyncio
    async def test_recovered_sessions_ordered_among_themselves(
        self, tmp_path: Path
    ) -> None:
        """The recovered section is a group like any other, so it sorts too."""
        records = {
            "test-proj/wt-a": _record(
                tmp_path,
                name="wt-a",
                stop_kind=StopKind.RECOVERED,
                created="2026-09-22T09:00:00+00:00",
            ),
            "test-proj/wt-b": _record(
                tmp_path,
                name="wt-b",
                stop_kind=StopKind.RECOVERED,
                created="2026-09-22T18:00:00+00:00",
            ),
        }
        with _patch_git_info(open_sessions=records):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == ["wt-wt-b", "wt-wt-a"]

    @pytest.mark.asyncio
    async def test_inactive_worktrees_fall_back_to_directory_creation_time(
        self, tmp_path: Path
    ) -> None:
        """No record means no stamp — the directory's own age decides."""
        wt1 = tmp_path / "20260922-first"
        wt2 = tmp_path / "20260922-second"
        times = {"20260922-first": 100.0, "20260922-second": 200.0}
        with (
            _patch_git_info(worktrees=[wt1, wt2]),
            patch(
                "fujimoto.cli._creation_time",
                side_effect=lambda p: times.get(p.name, 0.0),
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == [
                    "wt-20260922-second",
                    "wt-20260922-first",
                ]

    @pytest.mark.asyncio
    async def test_direct_sessions_ordered_numerically_without_records(self) -> None:
        with _patch_git_info(
            sessions=["test-proj/direct-2", "test-proj/direct-10"],
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == [
                    "ds-test-proj--direct-10",
                    "ds-test-proj--direct-2",
                ]

    @pytest.mark.asyncio
    async def test_running_direct_and_worktree_rows_interleave(
        self, tmp_path: Path
    ) -> None:
        """A running row's position is its creation order, not its kind."""
        wt = tmp_path / "20260922-work"
        record = session_state.SessionRecord(
            cwd=str(tmp_path),
            project="test-proj",
            session_type="direct",
            created="2026-09-22T12:00:00+00:00",
        )
        with (
            _patch_git_info(
                sessions=["test-proj/20260922-work", "test-proj/direct-1"],
                worktrees=[wt],
                open_sessions={"test-proj/direct-1": record},
            ),
            patch("fujimoto.cli._creation_time", side_effect=lambda p: 0.0),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                # The direct session has a stamp; the worktree has none, so it
                # sorts below rather than being grouped ahead of it.
                assert self._row_ids(app) == [
                    "ds-test-proj--direct-1",
                    "wt-20260922-work",
                ]

    @pytest.mark.asyncio
    async def test_legacy_direct_record_falls_back_to_last_seen(self) -> None:
        """A record from before `created` must not sink below stamped rows.

        A direct session has no directory age to borrow, so without this every
        pre-upgrade one would sort to the bottom of the running group until it
        was next relaunched.
        """
        old = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            last_seen="2026-09-22T18:00:00+00:00",
        )
        new = session_state.SessionRecord(
            cwd="/fake/repo",
            project="test-proj",
            session_type="direct",
            created="2026-09-22T09:00:00+00:00",
        )
        with _patch_git_info(
            sessions=["test-proj/direct-1", "test-proj/direct-2"],
            open_sessions={
                "test-proj/direct-1": old,
                "test-proj/direct-2": new,
            },
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == [
                    "ds-test-proj--direct-1",
                    "ds-test-proj--direct-2",
                ]

    @pytest.mark.asyncio
    async def test_a_record_stamp_beats_the_directory_time(
        self, tmp_path: Path
    ) -> None:
        records = {
            "test-proj/wt-a": _record(
                tmp_path, name="wt-a", created="2026-09-22T18:00:00+00:00"
            ),
            "test-proj/wt-b": _record(tmp_path, name="wt-b"),
        }
        with (
            _patch_git_info(open_sessions=records),
            patch(
                "fujimoto.cli._creation_time",
                side_effect=lambda p: 200.0 if p.name == "wt-b" else 100.0,
            ),
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert self._row_ids(app) == ["wt-wt-a", "wt-wt-b"]


class TestLaunchOptions:
    """Shift+Enter / `o` asks for claude launch options before launching."""

    async def _open_actions(self, app: SessionApp, pilot, item_id: str) -> None:
        home_list = app.query_one("#home-list", ListView)
        for i, item in enumerate(home_list.children):
            if item.id == item_id:
                home_list.index = i
                break
        await pilot.press("enter")
        await pilot.pause()

    @staticmethod
    def _select(app: SessionApp, item_id: str) -> None:
        actions = app.query_one("#session-actions", ListView)
        actions.index = [i.id for i in actions.children].index(item_id)

    @pytest.mark.asyncio
    async def test_enter_launches_without_asking(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.claude_args is None
                assert not isinstance(app.screen, LaunchOptionsDialog)

    @pytest.mark.asyncio
    async def test_shift_enter_prefills_saved_options(self, tmp_path: Path) -> None:
        root = tmp_path / "wts"
        wt = root / "20260309-test"
        with _patch_git_info(worktrees=[wt], worktree_root=root):
            store_session_meta(wt, "main")
            write_claude_args(wt, ["--plugin-dir", "my plugins"])
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("shift+enter")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                box = app.screen.query_one("#lo-input", Input)
                assert box.value == "--plugin-dir 'my plugins'"
                assert app._launch_target is None
                box.value = "--model opus"
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.claude_args == ("--model", "opus")

    @pytest.mark.asyncio
    async def test_o_is_the_fallback_key(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("o")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.claude_args == ()

    @pytest.mark.asyncio
    async def test_dialog_links_to_cli_flags_docs(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("o")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                with patch.object(app, "open_url") as open_url:
                    # "See the " is 8 cells; the link text starts after it.
                    await pilot.click("#lo-docs", offset=(10, 0))
                    await pilot.pause()
                open_url.assert_called_once_with(CLAUDE_CLI_FLAGS_URL)
                assert isinstance(app.screen, LaunchOptionsDialog)

    @pytest.mark.asyncio
    async def test_escape_cancels_the_launch(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("shift+enter")
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                assert not isinstance(app.screen, LaunchOptionsDialog)
                assert app._launch_target is None
                assert app._launch_options_armed is False
                # A later plain Enter launches without asking again.
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is not None
                assert app._launch_target.claude_args is None

    @pytest.mark.asyncio
    async def test_unparseable_options_stay_in_the_dialog(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-launch")
                await pilot.press("shift+enter")
                await pilot.pause()
                app.screen.query_one("#lo-input", Input).value = "--x 'unclosed"
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                error = str(app.screen.query_one("#lo-error", Static).render())
                assert "Can't parse" in error
                assert app._launch_target is None

    @pytest.mark.asyncio
    async def test_running_session_connects_without_asking(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(sessions=["test-proj/20260309-test"], worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                self._select(app, "sa-connect")
                await pilot.press("shift+enter")
                await pilot.pause()
                assert not isinstance(app.screen, LaunchOptionsDialog)
                assert app._launch_target is not None
                assert app._launch_target.claude_args is None

    @pytest.mark.asyncio
    async def test_arming_survives_steps_and_resets_at_home(
        self, tmp_path: Path
    ) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                home_list = app.query_one("#home-list", ListView)
                home_list.index = [i.id for i in home_list.children].index(
                    "wt-20260309-test"
                )
                await pilot.press("shift+enter")
                await pilot.pause()
                assert app.query_one("#session-actions", ListView)
                assert app._launch_options_armed is True
                await pilot.press("escape")
                await pilot.pause()
                assert app._launch_options_armed is False

    @pytest.mark.asyncio
    async def test_binding_shown_only_on_launch_widgets(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert app.check_action("launch_with_options", ()) is True
                await pilot.press("slash")
                await pilot.pause()
                assert app.check_action("launch_with_options", ()) is False
                # Inert where it isn't offered.
                await app.action_launch_with_options()
                assert app._launch_options_armed is False

    @pytest.mark.asyncio
    async def test_shift_enter_submits_an_input(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await app._show_direct_title_form()
                await pilot.pause()
                await pilot.press("shift+enter")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)

    @pytest.mark.asyncio
    async def test_fork_prefills_parent_options(self, tmp_path: Path) -> None:
        parent = tmp_path / "parent"
        child = tmp_path / "child"
        for d in (parent, child):
            d.mkdir()
            store_session_meta(d, "main")
        write_claude_args(parent, ["--plugin-dir", "./p"])
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                app._launch_options_armed = True
                app._launch(
                    LaunchTarget(
                        "test-proj",
                        child,
                        None,
                        "worktree",
                        forked_from_session_id="abc",
                        forked_from_worktree=parent,
                    )
                )
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                box = app.screen.query_one("#lo-input", Input)
                assert box.value == "--plugin-dir ./p"


class TestLaunchClaudeArgs:
    """`main()`'s half: resolve the options for a launch, saving new choices."""

    def test_explicit_choice_is_saved_and_used(self, tmp_path: Path) -> None:
        store_session_meta(tmp_path, "main")
        target = LaunchTarget(
            "p", tmp_path, None, "worktree", claude_args=("--model", "opus")
        )
        assert _launch_claude_args(target, "p/x") == ("--model", "opus")
        assert read_claude_args(tmp_path) == ["--model", "opus"]

    def test_saved_options_replay(self, tmp_path: Path) -> None:
        store_session_meta(tmp_path, "main")
        write_claude_args(tmp_path, ["--a"])
        target = LaunchTarget("p", tmp_path, None, "worktree")
        assert _launch_claude_args(target, "p/x") == ("--a",)

    def test_fork_keeps_inherited_options(self, tmp_path: Path) -> None:
        parent, child = tmp_path / "parent", tmp_path / "child"
        for d in (parent, child):
            d.mkdir()
            store_session_meta(d, "main")
        write_claude_args(parent, ["--a"])
        target = LaunchTarget(
            "p",
            child,
            None,
            "worktree",
            forked_from_session_id="abc",
            forked_from_worktree=parent,
        )
        assert _launch_claude_args(target, "p/child") == ("--a",)
        assert read_claude_args(child) == ["--a"]

    def test_main_passes_options_to_tmux(self) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget("proj", Path("/tmp/test"), None, "adhoc")
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli._session_branch", return_value=""),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli._launch_claude_args", return_value=("--x",)),
        ):
            main()
        assert mock_launch.call_args.kwargs["extra_args"] == ("--x",)


class TestTerminateKeepsLaunchOptions:
    @pytest.mark.asyncio
    async def test_direct_session_options_move_to_its_conversation(
        self, tmp_path: Path
    ) -> None:
        session_state.mark_open(
            "test-proj/direct-1",
            cwd=tmp_path,
            project="test-proj",
            session_type="direct",
            claude_session_id="conv-1",
        )
        session_state.set_claude_args("test-proj/direct-1", ["--a"])
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session = SessionInfo(
                    name="direct-1",
                    session_type="direct",
                    project="test-proj",
                    path=tmp_path,
                    tmux_session="test-proj/direct-1",
                    is_active=False,
                    branch="",
                    stop_kind=StopKind.STOPPED,
                )
                await app._end_session(session, terminate=True)
        assert launch_options.saved_args(tmp_path, None, "conv-1") == ("--a",)

    @pytest.mark.asyncio
    async def test_nothing_to_keep(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session = SessionInfo(
                    name="direct-1",
                    session_type="direct",
                    project="test-proj",
                    path=tmp_path,
                    tmux_session="test-proj/direct-1",
                    is_active=False,
                    branch="",
                    claude_session_id="conv-1",
                )
                app._keep_launch_options(session)
        assert launch_options.saved_args(tmp_path, None, "conv-1") is None


class TestLaunchOptionsMenu:
    """The session menu edits saved launch options without launching."""

    async def _open_actions(self, app: SessionApp, pilot, item_id: str) -> None:
        home_list = app.query_one("#home-list", ListView)
        home_list.index = [i.id for i in home_list.children].index(item_id)
        await pilot.press("enter")
        await pilot.pause()

    @staticmethod
    def _ids(app: SessionApp) -> list[str]:
        return [i.id for i in app.query_one("#session-actions", ListView).children]

    @staticmethod
    def _label(app: SessionApp) -> str:
        item = app.query_one("#sa-options", ListItem)
        return str(item.query_one(Label).render())

    @pytest.mark.asyncio
    async def test_edit_saves_without_launching(self, tmp_path: Path) -> None:
        root = tmp_path / "wts"
        wt = root / "20260309-test"
        with _patch_git_info(worktrees=[wt], worktree_root=root):
            store_session_meta(wt, "main")
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                assert "sa-options" in self._ids(app)
                assert "(none)" in self._label(app)
                actions = app.query_one("#session-actions", ListView)
                actions.index = self._ids(app).index("sa-options")
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                app.screen.query_one("#lo-input", Input).value = "--plugin-dir ./p"
                await pilot.press("enter")
                await pilot.pause()
                assert app._launch_target is None
                assert read_claude_args(wt) == ["--plugin-dir", "./p"]
                # Back on the menu, on the same item, showing the new value.
                actions = app.query_one("#session-actions", ListView)
                assert actions.highlighted_child.id == "sa-options"
                assert "--plugin-dir ./p" in self._label(app)
                assert "saved for this session" in self._label(app)

    @pytest.mark.asyncio
    async def test_cancel_changes_nothing(self, tmp_path: Path) -> None:
        root = tmp_path / "wts"
        wt = root / "20260309-test"
        with _patch_git_info(worktrees=[wt], worktree_root=root):
            store_session_meta(wt, "main")
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                app._launch_options_armed = True
                app._edit_launch_options(app._selected_session)
                await pilot.pause()
                assert app._launch_options_armed is False
                await pilot.press("escape")
                await pilot.pause()
                assert not isinstance(app.screen, LaunchOptionsDialog)
                assert read_claude_args(wt) is None

    @pytest.mark.asyncio
    async def test_running_session_is_told_when_it_applies(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "wts"
        wt = root / "20260309-test"
        with _patch_git_info(
            sessions=["test-proj/20260309-test"], worktrees=[wt], worktree_root=root
        ):
            store_session_meta(wt, "main")
            app = SessionApp()
            async with app.run_test() as pilot:
                await self._open_actions(app, pilot, "wt-20260309-test")
                with patch.object(app, "notify") as mock_notify:
                    app._edit_launch_options(app._selected_session)
                    await pilot.pause()
                    await pilot.press("enter")
                    await pilot.pause()
                assert "next time" in mock_notify.call_args.args[0]

    def test_where_it_is_offered(self, tmp_path: Path) -> None:
        def info(session_type: str, **kw) -> SessionInfo:
            return SessionInfo(
                name="x",
                session_type=session_type,
                project="p",
                path=tmp_path,
                tmux_session="p/x",
                is_active=kw.get("is_active", False),
                branch="",
                stop_kind=kw.get("stop_kind"),
            )

        can = SessionApp._can_edit_launch_options
        assert can(info("worktree"))
        assert can(info("claude"))
        assert can(info("direct", is_active=True))
        assert can(info("direct", stop_kind=StopKind.STOPPED))
        assert not can(info("direct"))

    @pytest.mark.asyncio
    async def test_claude_row_saves_by_conversation(self, tmp_path: Path) -> None:
        with _patch_git_info():
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session = SessionInfo(
                    name="conv",
                    session_type="claude",
                    project="test-proj",
                    path=tmp_path,
                    tmux_session="test-proj/direct-1",
                    is_active=False,
                    branch="",
                    claude_session_id="conv-1",
                )
                await app._show_session_actions(session)
                await pilot.pause()
                app._edit_launch_options(session)
                await pilot.pause()
                app.screen.query_one("#lo-input", Input).value = "--a"
                await pilot.press("enter")
                await pilot.pause()
        assert launch_options.saved_args(tmp_path, None, "conv-1") == ("--a",)

    def test_long_options_are_clipped_in_the_label(self, tmp_path: Path) -> None:
        store_session_meta(tmp_path, "main")
        write_claude_args(tmp_path, ["--plugin-dir", "x" * 80])
        app = SessionApp()
        session = SessionInfo(
            name="x",
            session_type="worktree",
            project="p",
            path=tmp_path,
            tmux_session="p/x",
            is_active=False,
            branch="",
        )
        label = app._launch_options_label(session).plain
        assert "…" in label
        assert len(label) < 110


class TestQueryCommands:
    """`fujimoto search` / `fujimoto log`: read-only, no TUI, no tmux needed."""

    @pytest.fixture(autouse=True)
    def _claude_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.delenv("NO_COLOR", raising=False)
        log = tmp_path / "claude" / "projects" / "-w" / "sess-1.jsonl"
        log.parent.mkdir(parents=True)
        entry = {
            "type": "user",
            "cwd": str(tmp_path / "w"),
            "timestamp": "2026-10-20T10:00:00Z",
            "message": {"content": "find the needle"},
        }
        log.write_text(json.dumps(entry) + "\n")
        with (
            patch("fujimoto.session_query.list_session_paths", return_value={}),
            patch("fujimoto.session_query.live.list_live_sessions", return_value=[]),
        ):
            yield log

    def _main(
        self, monkeypatch: pytest.MonkeyPatch, *argv: str
    ) -> tuple[int, str, str]:
        import contextlib
        import io

        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (
            patch("fujimoto.cli._check_prerequisites") as prereqs,
            patch("fujimoto.cli.SessionApp") as app,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        prereqs.assert_not_called()
        app.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_search_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(monkeypatch, "search", "needle", "--all-projects")
        assert code == 0
        assert "session:  sess-1" in out
        assert "\033[" not in out  # not a terminal: no colour

    def test_search_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(
            monkeypatch, "search", "NEE+DLE", "--all-projects", "-e", "--json"
        )
        assert code == 0
        data = json.loads(out)
        assert data["regex"] is True
        assert [h["session_id"] for h in data["hits"]] == ["sess-1"]

    def test_search_flags_reach_the_query(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, out, _ = self._main(
            monkeypatch,
            "search",
            "Needle",
            "--all-projects",
            "-s",
            "--raw",
            "-n",
            "0",
            "--json",
        )
        data = json.loads(out)
        assert (data["case_sensitive"], data["mode"], data["hits"]) == (True, "raw", [])

    def test_search_outside_a_repo_searches_all_projects(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        code, out, _ = self._main(monkeypatch, "search", "needle")
        assert code == 0
        assert "session:  sess-1" in out
        assert "all projects (not in a repo)" in out

    def test_search_scope_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        code, _, err = self._main(
            monkeypatch, "search", "needle", "--project", str(tmp_path)
        )
        assert code == 1
        assert "is not inside a git repository" in err

    def test_list_text(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        code, out, _ = self._main(monkeypatch, "list")
        assert code == 0
        assert "sess-1" in out
        assert "    find the needle" in out
        assert "1 session · all projects (not in a repo)" in out

    def test_list_json_and_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
        code, out, _ = self._main(
            monkeypatch, "list", "--all-projects", "-n", "0", "--json"
        )
        assert code == 0
        data = json.loads(out)
        assert data["scope"]["outside_repo"] is False
        assert [s["session_id"] for s in data["sessions"]] == ["sess-1"]
        assert data["sessions"][0]["this_session"] is True
        code, out, _ = self._main(
            monkeypatch, "list", "--all-projects", "--running", "--json"
        )
        assert json.loads(out)["sessions"] == []

    def test_list_named_session_with_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, out, _ = self._main(
            monkeypatch,
            "list",
            "sess",
            "--json",
            "--fields",
            "session_id,active.status",
        )
        assert code == 0
        data = json.loads(out)
        assert data["refs"] == ["sess"]
        assert data["sessions"] == [
            {"session_id": "sess-1", "active": {"status": None}}
        ]
        code, out, _ = self._main(
            monkeypatch, "list", "sess", "--json", "--fields", "title"
        )
        assert json.loads(out)["sessions"] == [{"session_id": "sess-1", "title": None}]

    def test_list_filters_reach_the_query(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, out, _ = self._main(
            monkeypatch,
            "list",
            "--all-projects",
            "--waiting",
            "--state",
            "working,waiting_for_user",
            "--json",
        )
        assert code == 0
        data = json.loads(out)
        assert data["waiting_only"] is True
        assert data["states"] == ["working", "waiting_for_user"]
        assert data["sessions"] == []  # nothing is running

    def test_list_filter_and_field_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, _, err = self._main(monkeypatch, "list", "--state", "sleepy")
        assert code == 2
        assert "choose from: working" in err
        code, _, err = self._main(monkeypatch, "list", "--fields", "session_id")
        assert code == 1
        assert "--fields needs --json" in err
        code, _, err = self._main(monkeypatch, "list", "--json", "--fields", "bogus")
        assert code == 1
        assert "unknown field 'bogus'" in err
        code, _, err = self._main(monkeypatch, "list", "no-such-session")
        assert code == 1
        assert "no session log found" in err

    def test_list_errors(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        code, _, err = self._main(monkeypatch, "list", "--project", str(tmp_path))
        assert code == 1
        assert "is not inside a git repository" in err
        code, _, _ = self._main(monkeypatch, "list", "--project", "p", "--all-projects")
        assert code == 2

    def test_project_and_all_projects_are_exclusive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, _, _ = self._main(
            monkeypatch, "search", "x", "--project", "p", "--all-projects"
        )
        assert code == 2

    def test_negative_limit_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, _, err = self._main(monkeypatch, "search", "x", "-n", "-1")
        assert code == 2
        assert "must be 0 or more" in err

    def test_log_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(monkeypatch, "log", "sess")
        assert code == 0
        assert out.startswith("# session sess-1 · parsed · 1 message")
        assert "find the needle" in out

    def test_log_full_and_index(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with patch(
            "fujimoto.cli.session_query.load_log",
            side_effect=session_query.QueryError("stop"),
        ) as load:
            self._main(monkeypatch, "log", "sess-1", "--full")
            assert load.call_args.kwargs["full"] is True
            self._main(monkeypatch, "log", "sess-1", "--index", "3")
            assert load.call_args.kwargs["index"] == 3
        code, out, _ = self._main(monkeypatch, "log", "sess-1", "--index", "0")
        assert code == 0
        assert "find the needle" in out
        code, _, err = self._main(monkeypatch, "log", "sess-1", "--index", "99")
        assert code == 1
        assert "no message #99" in err

    def test_log_json_with_filters(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(
            monkeypatch, "log", "sess-1", "--json", "--tail", "1", "--roles", "user"
        )
        assert code == 0
        assert [m["text"] for m in json.loads(out)["messages"]] == ["find the needle"]

    def test_log_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(
            monkeypatch,
            "log",
            "sess-1",
            "--summary",
            "--json",
            "--fields",
            "summary.links",
        )
        assert code == 0
        assert json.loads(out) == {"session_id": "sess-1", "summary": {"links": []}}
        code, _, err = self._main(monkeypatch, "log", "sess-1", "--fields", "cursor")
        assert code == 1
        assert "--fields needs --json" in err
        code, _, err = self._main(
            monkeypatch, "log", "sess-1", "--json", "--fields", "this_session"
        )
        assert code == 1
        assert "unknown field 'this_session'" in err

    def test_log_unknown_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, _, err = self._main(monkeypatch, "log", "sess-1", "--roles", "user,bot")
        assert code == 1
        assert "unknown role(s) bot" in err

    def test_log_unknown_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, _, err = self._main(monkeypatch, "log", "nope")
        assert code == 1
        assert "no session log found for 'nope'" in err

    def test_search_skips_the_calling_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
        code, out, _ = self._main(monkeypatch, "search", "needle", "--all-projects")
        assert code == 0
        assert "skipped the calling session" in out
        code, out, _ = self._main(
            monkeypatch, "search", "needle", "--all-projects", "--include-self"
        )
        assert "session:  sess-1" in out

    def test_search_sort(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(
            monkeypatch,
            "search",
            "needle",
            "--all-projects",
            "--sort",
            "relevance",
            "--json",
        )
        assert code == 0
        assert json.loads(out)["sort"] == "relevance"
        code, _, _ = self._main(monkeypatch, "search", "x", "--sort", "best")
        assert code == 2

    def test_log_grep_and_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, out, _ = self._main(
            monkeypatch, "log", "sess-1", "--grep", "NEE+DLE", "-e", "-C", "1"
        )
        assert code == 0
        assert "1 match for --grep" in out
        code, out, _ = self._main(monkeypatch, "log", "sess-1", "--summary")
        assert code == 0
        assert "## first prompt · #0 · " in out
        code, out, _ = self._main(monkeypatch, "log", "sess-1", "--head", "1", "-s")
        assert code == 0

    def test_log_exclusive_views(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code, _, _ = self._main(monkeypatch, "log", "s", "--summary", "--grep", "x")
        assert code == 2
        code, _, _ = self._main(monkeypatch, "log", "s", "--head", "1", "--tail", "1")
        assert code == 2

    def test_search_with_debug_log(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from fujimoto import debug

        monkeypatch.setenv(debug.LOG_DIR_ENV, str(tmp_path / "logs"))
        try:
            code, _, err = self._main(
                monkeypatch, "--debug", "search", "needle", "--all-projects"
            )
        finally:
            debug.disable()
        assert code == 0
        assert "debug log written to" in err


class TestChatCommand:
    """`fujimoto chat`: a titled chat in project-root, a worktree or temp."""

    @pytest.fixture(autouse=True)
    def _env(self, tmp_path: Path):
        self.root = tmp_path / "proj"
        self.root.mkdir()
        self.wts = [
            tmp_path / "wt" / n
            for n in ("20261101-alpha", "20261102-beta", "20261103-betamax")
        ]
        for wt in self.wts:
            wt.mkdir(parents=True)
        scope = session_query.Scope(
            all_projects=False,
            project="proj",
            root=self.root,
            worktrees=tuple(self.wts),
        )
        with (
            patch(
                "fujimoto.cli.session_query.resolve_scope", return_value=scope
            ) as self.scope,
            patch("fujimoto.cli.list_all_sessions", return_value=["proj/chat-1"]),
            patch("fujimoto.cli._session_branch", return_value=""),
            patch("fujimoto.cli.get_main_worktree_root", return_value=self.root),
            patch("fujimoto.cli.launch_claude_in_tmux") as self.launch,
            patch(
                "fujimoto.launch_options.get_main_worktree_root",
                side_effect=GitError("not a repo"),
            ),
        ):
            yield

    def _main(self, monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        code = 0
        try:
            main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        out, err = capsys.readouterr()
        return code, out, err

    def test_detached_untitled_chat_in_project_root(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch,
            capsys,
            "chat",
            "--detach",
            "--prompt",
            "hi",
            "--parent",
            "boss",
        )
        assert code == 0
        result = json.loads(out)
        assert result["tmux_session"] == "proj/chat-2"
        assert result["location"] == "project-root"
        assert result["working_dir"] == str(self.root)
        assert result["peer_name"] == "proj-chat-2"
        assert result["stop_command"] == "fujimoto stop proj/chat-2"
        kwargs = self.launch.call_args.kwargs
        assert kwargs["session_id"] == result["claude_session_id"]
        assert kwargs["prompt"] == "hi"
        assert kwargs["attach"] is False
        assert kwargs["extra_args"][-2:] == ("--name", "proj-chat-2")
        assert "chat session" in kwargs["system_prompt"]
        assert "peer address is 'boss'" in kwargs["system_prompt"]
        record = session_state.load_state()["proj/chat-2"]
        assert record.session_type == "chat"
        assert record.parent_session == "boss"
        assert record.claude_session_id == result["claude_session_id"]

    def test_titled_chat_in_a_worktree(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch, capsys, "chat", "Auth question", "--in", "alpha", "--detach"
        )
        assert code == 0
        result = json.loads(out)
        assert result["tmux_session"] == "proj/auth-question"
        assert result["location"] == "20261101-alpha"
        assert result["working_dir"] == str(self.wts[0])

    def test_exact_worktree_name_beats_partial(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch, capsys, "chat", "--in", "20261102-beta", "--detach"
        )
        assert code == 0
        assert json.loads(out)["location"] == "20261102-beta"

    def test_ambiguous_worktree(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(
            monkeypatch, capsys, "chat", "--in", "beta", "--detach"
        )
        assert code == 1
        assert "matches several worktrees" in err
        self.launch.assert_not_called()

    def test_unknown_worktree(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(
            monkeypatch, capsys, "chat", "--in", "zzz", "--detach"
        )
        assert code == 1
        assert "no worktree matches 'zzz'" in err

    def test_in_scratch(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.trust.is_trusted", return_value=True):
            code, out, err = self._main(
                monkeypatch, capsys, "chat", "ask", "--in-scratch", "--detach"
            )
        assert code == 0
        result = json.loads(out)
        assert result["location"] == "scratch"
        assert result["needs_trust"] is False
        scratch = Path(result["working_dir"])
        assert scratch.parts[-2:] == ("chats", "proj")
        # The chat's own sub-directory exists and the prompt points at it.
        assert (scratch / "ask").is_dir()
        prompt = self.launch.call_args.kwargs["system_prompt"]
        assert f"put them in {scratch / 'ask'}" in prompt
        assert "trust" not in err

    def test_untrusted_scratch_dir_is_reported(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.trust.is_trusted", return_value=False):
            code, out, err = self._main(
                monkeypatch, capsys, "chat", "--in-scratch", "--detach"
            )
        assert code == 0
        assert json.loads(out)["needs_trust"] is True
        assert "trust prompt" in err
        assert "tmux attach-session -t proj/chat-2" in err

    def test_unknown_trust_is_not_reported(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.trust.is_trusted", return_value=None):
            code, out, _ = self._main(
                monkeypatch, capsys, "chat", "--in-scratch", "--detach"
            )
        assert json.loads(out)["needs_trust"] is False

    def test_root_chat_never_checks_trust(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.trust.is_trusted") as is_trusted:
            self._main(monkeypatch, capsys, "chat", "--detach")
        is_trusted.assert_not_called()

    def test_in_and_in_scratch_are_exclusive(self, monkeypatch, capsys) -> None:
        for flag in ("--in-scratch", "--in-temp"):
            code, _, _ = self._main(
                monkeypatch, capsys, "chat", "--in", "alpha", flag, "--detach"
            )
            assert code == 2

    def test_in_temp_still_works_but_is_not_advertised(
        self, monkeypatch, capsys
    ) -> None:
        """`--in-temp` was the flag's first name; agents may still use it."""
        with patch("fujimoto.cli.trust.is_trusted", return_value=True):
            code, out, _ = self._main(
                monkeypatch, capsys, "chat", "--in-temp", "--detach"
            )
        assert code == 0
        assert json.loads(out)["location"] == "scratch"
        code, out, _ = self._main(monkeypatch, capsys, "chat", "--help")
        assert "--in-scratch" in out
        assert "--in-temp" not in out

    def test_name_from_launch_options_is_kept(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch, capsys, "chat", "--detach", "--", "--name", "asker"
        )
        assert code == 0
        assert json.loads(out)["peer_name"] == "asker"
        assert self.launch.call_args.kwargs["extra_args"] == ("--name", "asker")

    def test_unknown_project(self, monkeypatch, capsys) -> None:
        self.scope.side_effect = session_query.QueryError("unknown project 'x'")
        code, _, err = self._main(
            monkeypatch, capsys, "chat", "--project", "x", "--detach"
        )
        assert code == 1
        assert "unknown project" in err

    def test_resume_of_a_closed_chat_keeps_its_name(self, monkeypatch, capsys) -> None:
        from fujimoto import chats
        from fujimoto.cli import _resume_cli_target

        chats.record_open(
            "proj/ask", project="proj", cwd=self.root, claude_session_id="c1"
        )
        chats.mark_closed("proj/ask", "proj", None)
        session = _make_claude_session("c1", cwd=self.root)
        location = session_query.Location("proj", self.root, None)
        with patch("fujimoto.cli.launch_options.resolve") as resolve:
            resolve.return_value.args = ()
            target, peer = _resume_cli_target(
                session, location, fork=False, claude_args=None, parent=None
            )
        assert (target.tmux_name, target.session_type) == ("proj/ask", "chat")
        assert peer == "proj-ask"

    def test_tui_chat_launch_gets_its_peer_name(self) -> None:
        from fujimoto.cli import _start_launch

        target = LaunchTarget("proj", self.root, "proj/ask", "chat", session_id="u1")
        _start_launch(target, attach=False)
        assert self.launch.call_args.kwargs["extra_args"][-2:] == ("--name", "proj-ask")

    def test_chat_name_in_options_is_not_doubled(self) -> None:
        from fujimoto.cli import _start_launch

        target = LaunchTarget(
            "proj", self.root, "proj/ask", "chat", claude_args=("--name", "mine")
        )
        _start_launch(target, attach=False)
        assert self.launch.call_args.kwargs["extra_args"] == ("--name", "mine")

    def test_attached_chat_returns_a_target(self) -> None:
        args = SimpleNamespace(
            project=None,
            in_scratch=False,
            in_worktree=None,
            title="q",
            prompt=None,
            parent=None,
            detach=False,
        )
        target = _prepare_chat(args, None)
        assert target is not None
        assert target.tmux_name == "proj/q"
        assert target.session_type == "chat"
        self.launch.assert_not_called()

    def test_attached_chat_goes_through_the_launch_loop(
        self, monkeypatch, capsys
    ) -> None:
        idle = SessionApp.__new__(SessionApp)
        idle._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", return_value=idle),
            patch.object(idle, "run"),
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
        ):
            code, _, _ = self._main(monkeypatch, capsys, "chat", "q")
        assert code == 0
        assert self.launch.call_args.args[2] == "proj/q"
        assert self.launch.call_args.kwargs["attach"] is True


class TestResumeCommand:
    """`fujimoto resume` / `fujimoto stop`."""

    @pytest.fixture(autouse=True)
    def _env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from fujimoto.claude.live import LiveSession

        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        self.cwd = tmp_path / "wt" / "20261020-x"
        self.cwd.mkdir(parents=True)
        log = tmp_path / "claude" / "projects" / "-wt" / "sess-1234abcd.jsonl"
        log.parent.mkdir(parents=True)
        entry = {
            "type": "user",
            "cwd": str(self.cwd),
            "gitBranch": "worktree/20261020-x",
            "timestamp": "2026-10-20T10:00:00Z",
            "message": {"content": "hello"},
        }
        log.write_text(json.dumps(entry) + "\n")
        self.live: list[LiveSession] = []
        self.registered: LiveSession | None = None
        self.location = session_query.Location("proj", tmp_path / "proj", self.cwd)
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.list_all_sessions", return_value=[]),
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._session_branch", return_value="worktree/20261020-x"),
            patch("fujimoto.cli.launch_claude_in_tmux") as self.launch,
            patch("fujimoto.session_query.list_session_paths", return_value={}),
            patch(
                "fujimoto.session_query.live.list_live_sessions",
                side_effect=lambda: self.live,
            ),
            patch(
                "fujimoto.cli.session_query.wait_for_registration",
                side_effect=lambda name, timeout: self.registered,
            ) as self.wait,
            patch.object(
                session_query.Locator, "locate", side_effect=lambda cwd: self.location
            ),
        ):
            yield

    def _main(self, monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        code = 0
        try:
            main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        out, err = capsys.readouterr()
        return code, out, err

    def _live(self, session_id: str = "sess-1234abcd", **extra):
        from fujimoto.claude.live import LiveSession

        fields: dict = {
            "pid": 77,
            "cwd": self.cwd,
            "peer_name": "peer-x",
            "status": "idle",
            "tmux_session": "proj/20261020-x",
            **extra,
        }
        return LiveSession(session_id=session_id, **fields)

    def test_detach_starts_with_auto_name(self, monkeypatch, capsys) -> None:
        self.registered = self._live(peer_name="20261020-x-sess-123")
        code, out, _ = self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--detach", "--wait", "2"
        )
        assert code == 0
        kwargs = self.launch.call_args.kwargs
        assert kwargs["resume_session_id"] == "sess-1234abcd"
        assert kwargs["fork_session"] is False
        assert kwargs["attach"] is False
        assert kwargs["extra_args"][-2:] == ("--name", "20261020-x-sess-123")
        assert self.launch.call_args.args[2] == "proj/20261020-x"
        self.wait.assert_called_once_with("proj/20261020-x", timeout=2.0)
        result = json.loads(out)
        assert result["session_started"] is True
        assert result["registered"] is True
        assert result["peer_name"] == "20261020-x-sess-123"
        assert result["claude_session_id"] == "sess-1234abcd"
        assert result["stop_command"] == "fujimoto stop proj/20261020-x"
        assert (
            launch_options.saved_args(self.cwd, "proj/20261020-x", "sess-1234abcd")
            is None
        )  # the auto name is not saved

    def test_explicit_name_and_args_are_saved(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch,
            capsys,
            "resume",
            "sess-1234",
            "--detach",
            "--",
            "--name",
            "mine",
        )
        assert code == 0
        kwargs = self.launch.call_args.kwargs
        assert kwargs["extra_args"] == ("--name", "mine")
        result = json.loads(out)
        assert result["peer_name"] == "mine"
        assert result["registered"] is False

    def test_fork_records_the_new_id(self, monkeypatch, capsys) -> None:
        self.registered = self._live("new-id", tmux_session="proj/20261020-x")
        code, out, _ = self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--detach", "--fork"
        )
        assert code == 0
        assert self.launch.call_args.kwargs["fork_session"] is True
        result = json.loads(out)
        assert result["forked"] is True
        assert result["claude_session_id"] == "new-id"
        assert result["resumed_session_id"] == "sess-1234abcd"
        record = session_state.load_state()["proj/20261020-x"]
        assert record.claude_session_id == "new-id"

    def test_fork_peer_name_is_unique(self, monkeypatch, capsys) -> None:
        self._main(monkeypatch, capsys, "resume", "sess-1234", "--detach", "--fork")
        name = self.launch.call_args.kwargs["extra_args"][-1]
        assert name.startswith("20261020-x-fork-")

    def test_occupied_worktree_name_falls_back_to_root_session(
        self, monkeypatch, capsys
    ) -> None:
        with patch("fujimoto.cli.list_all_sessions", return_value=["proj/20261020-x"]):
            self._main(monkeypatch, capsys, "resume", "sess-1234", "--detach", "--fork")
        assert self.launch.call_args.args[2] == "proj/session-1"

    def test_root_session_gets_a_root_session_name(self, monkeypatch, capsys) -> None:
        self.location = session_query.Location("proj", self.cwd, None)
        self._main(monkeypatch, capsys, "resume", "sess-1234", "--detach")
        assert self.launch.call_args.args[2] == "proj/session-1"
        assert self.launch.call_args.kwargs["extra_args"][-1] == "proj-sess-123"

    def test_outside_a_repo_is_adhoc(self, monkeypatch, capsys) -> None:
        self.location = session_query.Location(None, None, None)
        self._main(monkeypatch, capsys, "resume", "sess-1234", "--detach")
        assert self.launch.call_args.args[2] == "adhoc-1"

    def test_parent_is_passed_to_the_system_prompt(self, monkeypatch, capsys) -> None:
        self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--detach", "--parent", "boss"
        )
        assert "boss" in self.launch.call_args.kwargs["system_prompt"]

    def test_prompt_is_sent(self, monkeypatch, capsys) -> None:
        self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--detach", "--prompt", "hi"
        )
        assert self.launch.call_args.kwargs["prompt"] == "hi"

    def test_running_session_is_reported_not_restarted(
        self, monkeypatch, capsys
    ) -> None:
        self.live = [self._live()]
        self.registered = self._live()
        code, out, _ = self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--detach"
        )
        assert code == 0
        self.launch.assert_not_called()
        result = json.loads(out)
        assert result["session_started"] is False
        assert result["peer_name"] == "peer-x"

    def test_running_session_with_prompt_is_an_error(self, monkeypatch, capsys) -> None:
        self.live = [self._live()]
        code, _, err = self._main(
            monkeypatch, capsys, "resume", "sess-1234", "--prompt", "hi"
        )
        assert code == 1
        assert "send it a message instead (peer peer-x)" in err

    def test_running_outside_tmux_is_an_error(self, monkeypatch, capsys) -> None:
        self.live = [self._live(tmux_session=None)]
        code, _, err = self._main(monkeypatch, capsys, "resume", "sess-1234")
        assert code == 1
        assert "outside tmux (pid 77" in err

    def test_running_session_attaches(self, monkeypatch, capsys) -> None:
        self.live = [self._live()]
        session_state.mark_open(
            "proj/20261020-x", cwd=self.cwd, project="proj", session_type="worktree"
        )
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        with (
            patch("fujimoto.cli.SessionApp", side_effect=[app]),
            patch.object(app, "run"),
            patch("fujimoto.cli.take_pending_action", return_value=None),
        ):
            code, _, _ = self._main(monkeypatch, capsys, "resume", "sess-1234")
        assert code == 0
        assert self.launch.call_args.args[2] == "proj/20261020-x"
        assert self.launch.call_args.kwargs["attach"] is True
        assert session_state.load_state()["proj/20261020-x"].session_type == "worktree"

    def test_running_without_a_record_infers_the_type(
        self, monkeypatch, capsys
    ) -> None:
        self.live = [self._live()]
        self.location = session_query.Location("proj", self.cwd, None)
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        with (
            patch("fujimoto.cli.SessionApp", side_effect=[app]),
            patch.object(app, "run"),
            patch("fujimoto.cli.take_pending_action", return_value=None),
        ):
            self._main(monkeypatch, capsys, "resume", "sess-1234")
        assert session_state.load_state()["proj/20261020-x"].session_type == "direct"

    def test_attached_resume_runs_the_launch_loop(self, monkeypatch, capsys) -> None:
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        with (
            patch("fujimoto.cli.SessionApp", side_effect=[app]),
            patch.object(app, "run"),
            patch("fujimoto.cli.take_pending_action", return_value=None),
        ):
            code, _, _ = self._main(monkeypatch, capsys, "resume", "sess-1234")
        assert code == 0
        assert self.launch.call_args.kwargs["attach"] is True
        self.wait.assert_not_called()

    def test_deleted_directory_is_refused(self, monkeypatch, capsys) -> None:
        self.cwd.rmdir()
        code, _, err = self._main(monkeypatch, capsys, "resume", "sess-1234")
        assert code == 1
        assert "no longer exists (branch worktree/20261020-x)" in err
        self.launch.assert_not_called()

    def test_unknown_session(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(monkeypatch, capsys, "resume", "nope")
        assert code == 1
        assert "no session log found" in err

    def test_config_abort(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli._apply_worktree_config", return_value=False):
            code, _, err = self._main(
                monkeypatch, capsys, "resume", "sess-1234", "--detach"
            )
        assert code == 1
        assert "setup failed" in err

    def test_claude_args_rejected_elsewhere(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(monkeypatch, capsys, "log", "x", "--", "--model")
        assert code == 2
        assert "only accepted by 'new', 'resume', 'chat' and 'config set'" in err

    def test_resume_of_a_stopped_chat_keeps_its_name(self, monkeypatch, capsys) -> None:
        session_state.mark_open(
            "proj/ask",
            cwd=self.cwd,
            project="proj",
            session_type="chat",
            claude_session_id="sess-1234abcd",
        )
        session_state.mark_stopped("proj/ask")
        code, _, _ = self._main(
            monkeypatch, capsys, "resume", "sess-1234abcd", "--detach"
        )
        assert code == 0
        assert self.launch.call_args.args[2] == "proj/ask"
        assert "chat session" in self.launch.call_args.kwargs["system_prompt"]
        # Same address as when it was started, not a new `<dir>-<id>` one.
        assert self.launch.call_args.kwargs["extra_args"][-2:] == ("--name", "proj-ask")

    # -- stop --

    def test_stop_by_tmux_name(self, monkeypatch, capsys) -> None:
        session_state.mark_open(
            "proj/20261020-x",
            cwd=self.cwd,
            project="proj",
            session_type="worktree",
            claude_session_id="sess-1234abcd",
        )
        with (
            patch(
                "fujimoto.session_query.list_session_paths",
                return_value={"proj/20261020-x": self.cwd},
            ),
            patch("fujimoto.cli.kill_session") as kill,
        ):
            code, out, _ = self._main(
                monkeypatch, capsys, "stop", "proj/20261020-x", "--json"
            )
        assert code == 0
        kill.assert_called_once_with("proj/20261020-x")
        assert json.loads(out) == {
            "tmux_session": "proj/20261020-x",
            "claude_session_id": "sess-1234abcd",
            "stopped": True,
            "stop_kind": "stopped",
        }
        record = session_state.load_state()["proj/20261020-x"]
        assert record.stop_kind is StopKind.STOPPED

    @pytest.mark.parametrize("as_json", [False, True])
    def test_stop_park(self, monkeypatch, capsys, as_json: bool) -> None:
        session_state.mark_open(
            "proj/20261020-x",
            cwd=self.cwd,
            project="proj",
            session_type="worktree",
            claude_session_id="sess-1234abcd",
        )
        self.live = [self._live()]
        flags = ["--park", "--json"] if as_json else ["--park"]
        with patch("fujimoto.cli.kill_session") as kill:
            code, out, _ = self._main(monkeypatch, capsys, "stop", "sess-1234", *flags)
        assert code == 0
        kill.assert_called_once_with("proj/20261020-x")
        if as_json:
            result = json.loads(out)
            assert result["stopped"] is True
            assert result["stop_kind"] == "parked"
        else:
            assert out.strip() == "Parked proj/20261020-x (sess-1234abcd)"
        record = session_state.load_state()["proj/20261020-x"]
        assert record.stop_kind is StopKind.PARKED

    def test_stop_by_session_id(self, monkeypatch, capsys) -> None:
        self.live = [self._live()]
        with patch("fujimoto.cli.kill_session") as kill:
            code, out, _ = self._main(monkeypatch, capsys, "stop", "sess-1234")
        assert code == 0
        kill.assert_called_once_with("proj/20261020-x")
        assert out.strip() == "Stopped proj/20261020-x (sess-1234abcd)"

    def test_stop_without_a_session_id(self, monkeypatch, capsys) -> None:
        with (
            patch(
                "fujimoto.session_query.list_session_paths",
                return_value={"adhoc-1": self.cwd},
            ),
            patch("fujimoto.cli.kill_session"),
        ):
            _, out, _ = self._main(monkeypatch, capsys, "stop", "adhoc-1")
        assert out.strip() == "Stopped adhoc-1"

    def test_stop_not_running(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(monkeypatch, capsys, "stop", "sess-1234")
        assert code == 1
        assert "is not running" in err

    def test_stop_outside_tmux(self, monkeypatch, capsys) -> None:
        self.live = [self._live(tmux_session=None)]
        code, _, err = self._main(monkeypatch, capsys, "stop", "sess-1234")
        assert code == 1
        assert "running outside tmux" in err

    def test_stop_already_gone_is_fine(self, monkeypatch, capsys) -> None:
        self.live = [self._live()]
        with (
            patch("fujimoto.cli.kill_session", side_effect=TmuxError("gone")),
            patch("fujimoto.cli.session_exists", return_value=False),
        ):
            code, _, _ = self._main(monkeypatch, capsys, "stop", "sess-1234")
        assert code == 0

    def test_stop_failure(self, monkeypatch, capsys) -> None:
        self.live = [self._live()]
        with (
            patch("fujimoto.cli.kill_session", side_effect=TmuxError("boom")),
            patch("fujimoto.cli.session_exists", return_value=True),
        ):
            code, _, err = self._main(monkeypatch, capsys, "stop", "sess-1234")
        assert code == 1
        assert "could not stop proj/20261020-x: boom" in err


class TestHelpCommand:
    def test_prints_the_main_help(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "help"])
        with patch("fujimoto.cli._check_prerequisites") as prereqs:
            main()
        prereqs.assert_not_called()
        out = capsys.readouterr().out
        assert "usage: fujimoto" in out
        assert "positional arguments" in out

    def test_main_help_names_the_agent_guide(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "help"])
        with patch("fujimoto.cli._check_prerequisites"):
            main()
        out = capsys.readouterr().out
        assert "fujimoto agent-instructions" in out

    def test_epilog_names_the_agent_guide(self) -> None:
        """`fujimoto --help` tells an agent where its guide lives."""
        from fujimoto.cli import _build_parser

        assert "fujimoto agent-instructions" in _build_parser().format_help()

    def test_prints_one_command(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "help", "new"])
        with patch("fujimoto.cli._check_prerequisites"):
            main()
        out = capsys.readouterr().out
        assert "usage: fujimoto new" in out
        assert "--base" in out

    def test_unknown_command(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "help", "nosuch"])
        with patch("fujimoto.cli._check_prerequisites"):
            with pytest.raises(SystemExit) as excinfo:
                main()
        assert excinfo.value.code == 2
        out, err = capsys.readouterr()
        assert "unknown command 'nosuch'" in err
        assert out == ""


class TestAgentInstructions:
    def test_prints_the_bundled_guide(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "agent-instructions"])
        with patch("fujimoto.cli._check_prerequisites") as prereqs:
            main()
        prereqs.assert_not_called()
        out = capsys.readouterr().out
        assert out == session_query.agent_instructions()
        assert out.startswith("# fujimoto: session tools for agents")

    def test_every_example_parses(self) -> None:
        """The guide's commands must stay valid as the CLI changes."""
        import shlex

        from fujimoto.cli import _build_parser, _split_claude_args

        text = session_query.agent_instructions().replace("\\\n", " ")
        commands = [
            line.split("#")[0].strip()
            for line in text.splitlines()
            if line.startswith("fujimoto ")
        ]
        assert len(commands) >= 12
        parser = _build_parser()
        for command in commands:
            argv = shlex.split(
                command.replace("<your peer name>", "me")
                .replace("<tmux session or session id>", "proj/x")
                .replace("...", "")
            )[1:]
            argv, _ = _split_claude_args(argv)
            parser.parse_args(argv)  # SystemExit on an invalid example

    def test_names_every_command(self) -> None:
        text = session_query.agent_instructions()
        for command in ("search", "log", "resume", "stop", "new", "config"):
            assert f"fujimoto {command} " in text

    def test_stays_generic(self) -> None:
        """Ticket keys in the shipped guide are the synthetic placeholder only."""
        import re

        keys = set(
            re.findall(r"\b[A-Z][A-Z0-9]+-\d+\b", session_query.agent_instructions())
        )
        assert keys == {"ABC-123"}


def _write_global_config(text: str) -> None:
    from fujimoto.global_config import global_config_path

    path = global_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class TestDefaultModel:
    """The global/project `model` reaches every launch and the TUI shows it."""

    def test_start_launch_appends_model(self) -> None:
        _write_global_config("model: opus\n")
        target = LaunchTarget("proj", Path("/tmp/test"), None, "worktree", None)
        with (
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._build_system_prompt", return_value="sp"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli.set_terminal_title"),
            patch("fujimoto.cli.session_state.mark_open"),
            patch("fujimoto.cli._session_branch", return_value="b"),
            patch(
                "fujimoto.launch_options.get_main_worktree_root",
                side_effect=GitError("no repo"),
            ),
        ):
            from fujimoto.cli import _start_launch

            _start_launch(target)
        assert mock_launch.call_args.kwargs["extra_args"] == ("--model", "opus")

    def test_explicit_model_is_kept_and_saved_without_default(
        self, tmp_path: Path
    ) -> None:
        _write_global_config("model: opus\n")
        wt = tmp_path / "wt"
        wt.mkdir()
        store_session_meta(wt, "main")
        target = LaunchTarget(
            "proj", wt, None, "worktree", None, claude_args=("--verbose",)
        )
        with (
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._build_system_prompt", return_value="sp"),
            patch("fujimoto.cli.set_terminal_title"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli.session_state.mark_open"),
            patch("fujimoto.cli._session_branch", return_value="b"),
            patch(
                "fujimoto.launch_options.get_main_worktree_root",
                side_effect=GitError("no repo"),
            ),
        ):
            from fujimoto.cli import _start_launch

            _start_launch(target)
        assert mock_launch.call_args.kwargs["extra_args"] == (
            "--verbose",
            "--model",
            "opus",
        )
        # The default model is not stored as one of the session's options.
        assert read_claude_args(wt) == ["--verbose"]

    @pytest.mark.asyncio
    async def test_dialog_hint_names_default_model(self, tmp_path: Path) -> None:
        _write_global_config("model: opus\n")
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await TestLaunchOptions()._open_actions(app, pilot, "wt-20260309-test")
                TestLaunchOptions._select(app, "sa-launch")
                await pilot.press("o")
                await pilot.pause()
                assert isinstance(app.screen, LaunchOptionsDialog)
                hint = str(app.screen.query_one("#lo-model", Static).render())
                assert "Default model: opus (global config)" in hint
                # Not pre-filled, so it can't be saved by accident.
                assert "--model" not in app.screen.query_one("#lo-input", Input).value

    @pytest.mark.asyncio
    async def test_dialog_hint_without_default_model(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260309-test"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await TestLaunchOptions()._open_actions(app, pilot, "wt-20260309-test")
                TestLaunchOptions._select(app, "sa-launch")
                await pilot.press("o")
                await pilot.pause()
                hint = str(app.screen.query_one("#lo-model", Static).render())
                assert "No default model set" in hint

    @pytest.mark.asyncio
    async def test_menu_label_shows_default_model(self, tmp_path: Path) -> None:
        _write_global_config("model: opus\n")
        root = tmp_path / "wts"
        wt = root / "20260309-test"
        with _patch_git_info(worktrees=[wt], worktree_root=root):
            store_session_meta(wt, "main")
            app = SessionApp()
            async with app.run_test() as pilot:
                menu = TestLaunchOptionsMenu()
                await menu._open_actions(app, pilot, "wt-20260309-test")
                assert "model opus (global config)" in menu._label(app)
                write_claude_args(wt, ["--model", "haiku"])
                await app._show_session_actions(app._selected_session)
                await pilot.pause()
                assert "model opus" not in menu._label(app)

    @pytest.mark.asyncio
    async def test_invalid_global_config_shows_dialog(self) -> None:
        from fujimoto.cli import ConfigErrorDialog

        _write_global_config("modle: opus\n")
        with _patch_git_info():
            with patch("fujimoto.cli.load_project_config"):
                app = SessionApp()
                async with app.run_test() as pilot:
                    await pilot.pause()
                    assert isinstance(app.screen, ConfigErrorDialog)
                    message = str(app.screen.query_one("#ce-message", Static).render())
                    assert "config.yaml" in message

    @pytest.mark.asyncio
    async def test_pr_session_uses_default_model(self, tmp_path: Path) -> None:
        _write_global_config("model: opus\n")
        wt = tmp_path / "20260309-test"
        with (
            _patch_git_info(worktrees=[wt]),
            patch("fujimoto.cli.push_branch"),
            patch("fujimoto.cli.create_session_with_command") as mock_pr_session,
        ):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                session = SimpleNamespace(branch="b", project="proj", name="n", path=wt)
                await app._do_push_and_pr(session)  # type: ignore[arg-type]
        command = mock_pr_session.call_args.args[2]
        assert command.startswith("claude -p --model opus --allowedTools")


class TestUpdateNotice:
    """New sessions are asked to offer a newer fujimoto; resumes are not."""

    def _run(self, target: LaunchTarget) -> MagicMock:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = target
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
            patch("fujimoto.cli._apply_worktree_config", return_value=True),
            patch("fujimoto.cli._build_system_prompt", return_value="test"),
            patch("fujimoto.cli._session_terminal_title", return_value="t"),
            patch("fujimoto.cli.get_version", return_value="1.0.0"),
            patch(
                "fujimoto.version_check.detect_install",
                return_value=version_check.InstallInfo(
                    version_check.InstallMethod.UV_TOOL, "uv tool upgrade fujimoto"
                ),
            ),
        ):
            main()
        return mock_launch

    def test_new_session_is_told(self) -> None:
        version_check.save_state(version_check.CheckState(latest_version="1.1.0"))
        launch = self._run(
            LaunchTarget("proj", Path("/tmp/test"), None, "worktree", None)
        )
        prompt = launch.call_args.kwargs["system_prompt"]
        assert prompt.startswith("test fujimoto 1.1.0 is available")
        assert "`uv tool upgrade fujimoto`" in prompt
        assert prompt.endswith(FUJIMOTO_CLI_PROMPT)

    def test_nothing_newer_adds_nothing(self) -> None:
        version_check.save_state(version_check.CheckState(latest_version="1.0.0"))
        launch = self._run(
            LaunchTarget("proj", Path("/tmp/test"), None, "worktree", None)
        )
        assert launch.call_args.kwargs["system_prompt"] == (
            f"test {FUJIMOTO_CLI_PROMPT}"
        )

    def test_agent_dismissed_version_adds_nothing(self) -> None:
        version_check.save_state(
            version_check.CheckState(
                latest_version="1.1.0", agent_dismissed_version="1.1.0"
            )
        )
        launch = self._run(
            LaunchTarget("proj", Path("/tmp/test"), None, "worktree", None)
        )
        assert "available" not in launch.call_args.kwargs["system_prompt"]

    def test_resume_is_not_told(self) -> None:
        version_check.save_state(version_check.CheckState(latest_version="1.1.0"))
        launch = self._run(
            LaunchTarget("proj", Path("/tmp/repo"), "proj/d-1", "direct", "sid")
        )
        assert launch.call_args.kwargs["system_prompt"] == FUJIMOTO_CLI_PROMPT


class TestUpdateCommand:
    @pytest.fixture(autouse=True)
    def _pinned(self) -> Iterator[None]:
        with (
            patch("fujimoto.cli.get_version", return_value="1.0.0"),
            patch(
                "fujimoto.version_check.detect_install",
                return_value=version_check.InstallInfo(
                    version_check.InstallMethod.PIPX, "pipx upgrade fujimoto"
                ),
            ),
        ):
            yield

    def _main(self, monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        with patch("fujimoto.cli._check_prerequisites") as prereqs:
            main()
        prereqs.assert_not_called()

    def test_check_is_the_default(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch(
            "fujimoto.version_check.fetch_latest_from_pypi", return_value="1.1.0"
        ):
            self._main(monkeypatch, "update")
        assert capsys.readouterr().out == (
            "current 1.0.0, latest 1.1.0 (installed with pipx)\n"
            "Upgrade: pipx upgrade fujimoto\n"
        )
        assert version_check.load_state().latest_version == "1.1.0"

    def test_check_json(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch(
            "fujimoto.version_check.fetch_latest_from_pypi", return_value="1.0.0"
        ):
            self._main(monkeypatch, "update", "check", "--json")
        data = json.loads(capsys.readouterr().out)
        assert data["update_available"] is False
        assert data["install_method"] == "pipx"
        assert data["upgrade_command"] == "pipx upgrade fujimoto"

    def test_check_offline_and_unknown(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("fujimoto.version_check.fetch_latest_from_pypi", return_value=None):
            self._main(monkeypatch, "update", "check")
        assert capsys.readouterr().out == (
            "current 1.0.0, latest unknown (installed with pipx)\n"
        )

    def test_check_editable_points_at_checkout(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        editable = version_check.InstallInfo(
            version_check.InstallMethod.EDITABLE, None, "/src/fujimoto"
        )
        with (
            patch("fujimoto.version_check.detect_install", return_value=editable),
            patch(
                "fujimoto.version_check.fetch_latest_from_pypi", return_value="2.0.0"
            ),
        ):
            self._main(monkeypatch, "update", "check")
        assert "Runs from /src/fujimoto" in capsys.readouterr().out

    def test_dismiss_defaults_to_latest_known(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        version_check.save_state(version_check.CheckState(latest_version="1.1.0"))
        self._main(monkeypatch, "update", "dismiss")
        assert capsys.readouterr().out == "Dismissed 1.1.0 for new sessions.\n"
        state = version_check.load_state()
        assert state.agent_dismissed_version == "1.1.0"
        assert state.dismissed_version is None  # the banner keeps its own

    def test_dismiss_named_version_json(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._main(monkeypatch, "update", "dismiss", "1.2.0", "--json")
        assert json.loads(capsys.readouterr().out) == {"dismissed_version": "1.2.0"}

    def test_dismiss_without_known_version_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            self._main(monkeypatch, "update", "dismiss")
        assert exc.value.code == 1
        assert "no newer version known" in capsys.readouterr().err

    def test_dismiss_write_failure_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.version_check.agent_dismiss", side_effect=OSError("ro fs")),
            pytest.raises(SystemExit) as exc,
        ):
            self._main(monkeypatch, "update", "dismiss", "1.2.0")
        assert exc.value.code == 1
        assert "could not save the dismissal: ro fs" in capsys.readouterr().err


class TestRestartCommand:
    def _main(self, monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "restart", *argv])
        with patch("fujimoto.cli._check_prerequisites") as prereqs:
            main()
        prereqs.assert_not_called()

    def test_outside_a_session_explains_itself(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.current_session", return_value=None),
            pytest.raises(SystemExit) as exc,
        ):
            self._main(monkeypatch)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Run it inside a fujimoto session" in err
        assert "--all" in err

    def test_inside_a_session_restarts_its_loop(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.current_session", return_value="p/s1"),
            patch("fujimoto.cli.loop_client", return_value="/dev/t1"),
            patch("fujimoto.cli.request_restart") as req,
        ):
            self._main(monkeypatch)
        req.assert_called_once_with("p/s1", "/dev/t1")
        assert capsys.readouterr().out == "Restarting fujimoto for p/s1.\n"

    def test_no_loop_attached_fails_without_detaching(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.current_session", return_value="p/s1"),
            patch("fujimoto.cli.loop_client", return_value=None),
            patch("fujimoto.cli.request_restart") as req,
            pytest.raises(SystemExit) as exc,
        ):
            self._main(monkeypatch)
        assert exc.value.code == 1
        req.assert_not_called()
        assert "no fujimoto is attached to p/s1" in capsys.readouterr().err

    def test_all_restarts_attached_and_lists_skipped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        clients = {"p/a": "/dev/t1", "p/b": None, "p/c": "/dev/t3"}
        with (
            patch("fujimoto.cli.list_all_sessions", return_value=list(clients)),
            patch("fujimoto.cli.loop_client", side_effect=clients.get),
            patch("fujimoto.cli.request_restart") as req,
        ):
            self._main(monkeypatch, "--all")
        assert [c.args for c in req.call_args_list] == [
            ("p/a", "/dev/t1"),
            ("p/c", "/dev/t3"),
        ]
        assert capsys.readouterr().out == (
            "restarted: p/a, p/c\nskipped:   p/b (no fujimoto attached)\n"
        )

    def test_all_json_and_a_failed_request_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.list_all_sessions", return_value=["p/a"]),
            patch("fujimoto.cli.loop_client", return_value="/dev/t1"),
            patch(
                "fujimoto.cli.request_restart",
                side_effect=subprocess.CalledProcessError(1, "tmux"),
            ),
        ):
            self._main(monkeypatch, "--all", "--json")
        assert json.loads(capsys.readouterr().out) == {
            "restarted": [],
            "skipped": ["p/a"],
        }

    def test_all_with_nothing_running(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("fujimoto.cli.list_all_sessions", return_value=[]):
            self._main(monkeypatch, "--all")
        assert capsys.readouterr().out == "restarted: none\n"

    def test_key_binding_reports_in_the_status_line(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.loop_client", return_value=None),
            patch("fujimoto.cli.display_message") as shown,
        ):
            self._main(monkeypatch, "--session", "p/s1")
        assert "no fujimoto is attached to p/s1" in shown.call_args.args[1]
        out = capsys.readouterr()
        assert out.out == "" and out.err == ""  # run-shell would show these

    def test_key_binding_success_is_silent(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("fujimoto.cli.loop_client", return_value="/dev/t1"),
            patch("fujimoto.cli.request_restart") as req,
            patch("fujimoto.cli.display_message") as shown,
        ):
            self._main(monkeypatch, "--session", "p/s1")
        req.assert_called_once_with("p/s1", "/dev/t1")
        shown.assert_not_called()
        assert capsys.readouterr().out == ""


class TestRestartLoop:
    def test_reattach_target_from_record(self, tmp_path: Path) -> None:
        record = session_state.SessionRecord(
            cwd=str(tmp_path), project="p", session_type="direct"
        )
        with (
            patch(
                "fujimoto.cli.session_state.load_state", return_value={"p/s": record}
            ),
            patch("fujimoto.cli.session_exists", return_value=True),
        ):
            target = _reattach_target("p/s")
        assert target == LaunchTarget("p", tmp_path, "p/s", "direct")

    def test_reattach_target_missing(self) -> None:
        with patch("fujimoto.cli.session_state.load_state", return_value={}):
            assert _reattach_target("p/s") is None

    def test_restart_execs_with_attach_and_debug_flags(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        program = tmp_path / "fujimoto"
        program.write_text("")
        monkeypatch.setattr("sys.argv", [str(program), "--debug", "new", "x"])
        with patch("fujimoto.cli.os.execv") as execv:
            _restart_fujimoto("p/s")
        execv.assert_called_once_with(
            str(program), [str(program), "--debug", "--attach", "p/s"]
        )

    def test_restart_falls_back_to_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto"])
        with (
            patch("fujimoto.config.shutil.which", return_value="/bin/fujimoto"),
            patch("fujimoto.cli.os.execv") as execv,
        ):
            _restart_fujimoto("p/s")
        execv.assert_called_once_with(
            "/bin/fujimoto", ["/bin/fujimoto", "--attach", "p/s"]
        )

    def test_restart_not_found_returns(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto"])
        with (
            patch("fujimoto.config.shutil.which", return_value=None),
            patch("fujimoto.cli.os.execv") as execv,
        ):
            _restart_fujimoto("p/s")
        execv.assert_not_called()
        assert "not found on PATH" in capsys.readouterr().err

    def test_restart_exec_failure_returns(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto"])
        with (
            patch("fujimoto.config.shutil.which", return_value="/bin/fujimoto"),
            patch("fujimoto.cli.os.execv", side_effect=OSError("nope")),
        ):
            _restart_fujimoto("p/s")
        assert "restart failed: nope" in capsys.readouterr().err

    def test_pending_restart_after_detach_execs(self) -> None:
        app1 = SessionApp.__new__(SessionApp)
        app1._launch_target = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct")
        app2 = SessionApp.__new__(SessionApp)
        app2._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli.SessionApp", side_effect=[app1, app2]),
            patch.object(app1, "run"),
            patch.object(app2, "run"),
            patch("fujimoto.cli._start_launch", return_value="p/s"),
            patch("fujimoto.cli.take_pending_action", return_value=PENDING_RESTART),
            patch("fujimoto.cli._restart_fujimoto") as restart,
        ):
            main()
        restart.assert_called_once_with("p/s")

    def test_attach_flag_reattaches_without_launch_setup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--attach", "p/s"])
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        target = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct")
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._reattach_target", return_value=target),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
            patch("fujimoto.cli._start_launch") as start,
            patch("fujimoto.cli.attach_session") as attach,
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli.set_terminal_title"),
        ):
            main()
        attach.assert_called_once_with("p/s")
        start.assert_not_called()

    def test_attach_flag_for_a_gone_session_opens_home(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--attach", "p/gone"])
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._reattach_target", return_value=None),
            patch("fujimoto.cli._relaunch_target", return_value=None),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run") as run,
            patch("fujimoto.cli.attach_session") as attach,
        ):
            main()
        run.assert_called_once()
        attach.assert_not_called()


class TestAttachTarget:
    """`--attach NAME`: reattach, relaunch a recovered session, or home."""

    def _record(self, cwd: Path, **kw: object) -> session_state.SessionRecord:
        fields: dict[str, object] = {
            "cwd": str(cwd),
            "project": "p",
            "session_type": "direct",
            "claude_session_id": "conv-1",
        }
        fields.update(kw)
        return session_state.SessionRecord(**fields)  # type: ignore[arg-type]

    def _target(
        self,
        record: session_state.SessionRecord | None,
        *,
        running: bool = False,
        live_ids: tuple[str, ...] = (),
        latest: tuple[str, ...] = (),
    ) -> tuple[LaunchTarget | None, bool]:
        state = {"p/s": record} if record is not None else {}
        sessions = [MagicMock(session_id=sid) for sid in latest]
        lives = [MagicMock(session_id=sid) for sid in live_ids]
        with (
            patch("fujimoto.cli.session_state.load_state", return_value=state),
            patch("fujimoto.cli.session_exists", return_value=running),
            patch("fujimoto.cli.get_sessions_for_path", return_value=sessions),
            patch("fujimoto.cli.live.list_live_sessions", return_value=lives),
        ):
            return _attach_target("p/s")

    def test_running_session_is_reattached(self, tmp_path: Path) -> None:
        target, reattach = self._target(self._record(tmp_path), running=True)
        assert target == LaunchTarget("p", tmp_path, "p/s", "direct")
        assert reattach is True

    def test_recovered_session_is_relaunched_on_its_conversation(
        self, tmp_path: Path
    ) -> None:
        target, reattach = self._target(self._record(tmp_path))
        assert target == LaunchTarget("p", tmp_path, "p/s", "direct", "conv-1")
        assert reattach is False

    @pytest.mark.parametrize(
        "kind", [session_state.StopKind.STOPPED, session_state.StopKind.PARKED]
    )
    def test_deliberately_stopped_session_is_left_alone(
        self, tmp_path: Path, kind: session_state.StopKind
    ) -> None:
        assert self._target(self._record(tmp_path, stop_kind=kind)) == (None, False)

    def test_no_record_opens_home(self) -> None:
        assert self._target(None) == (None, False)

    def test_deleted_directory_opens_home(self, tmp_path: Path) -> None:
        record = self._record(tmp_path / "gone")
        assert self._target(record) == (None, False)

    def test_worktree_without_an_id_uses_its_newest_transcript(
        self, tmp_path: Path
    ) -> None:
        record = self._record(tmp_path, session_type="worktree", claude_session_id=None)
        target, _ = self._target(record, latest=("newest", "older"))
        assert target is not None
        assert target.resume_session_id == "newest"

    def test_shared_directory_without_an_id_is_not_guessed(
        self, tmp_path: Path
    ) -> None:
        record = self._record(tmp_path, claude_session_id=None)
        assert self._target(record, latest=("someone-else",)) == (None, False)

    def test_conversation_running_elsewhere_is_not_started_twice(
        self, tmp_path: Path
    ) -> None:
        assert self._target(self._record(tmp_path), live_ids=("conv-1",)) == (
            None,
            False,
        )

    def test_relaunch_goes_through_the_launch_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--attach", "p/s"])
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        target = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct", "conv-1")
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._reattach_target", return_value=None),
            patch("fujimoto.cli._relaunch_target", return_value=target),
            patch("fujimoto.cli._confirm_relaunch", return_value=True),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
            patch("fujimoto.cli._start_launch", return_value="p/s") as start,
            patch("fujimoto.cli.attach_session") as attach,
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli.set_terminal_title"),
        ):
            main()
        start.assert_called_once_with(target)
        attach.assert_not_called()

    def test_declined_relaunch_opens_home(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--attach", "p/s"])
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        target = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct", "conv-1")
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._reattach_target", return_value=None),
            patch("fujimoto.cli._relaunch_target", return_value=target),
            patch("fujimoto.cli._confirm_relaunch", return_value=False),
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run") as run,
            patch("fujimoto.cli._start_launch") as start,
        ):
            main()
        start.assert_not_called()
        run.assert_called_once()

    def test_running_session_is_reattached_without_asking(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.argv", ["fujimoto", "--attach", "p/s"])
        app = SessionApp.__new__(SessionApp)
        app._launch_target = None
        target = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct")
        with (
            patch("fujimoto.cli._check_prerequisites", return_value=[]),
            patch("fujimoto.cli._reattach_target", return_value=target),
            patch("fujimoto.cli._confirm_relaunch") as confirm,
            patch("fujimoto.cli.SessionApp", return_value=app),
            patch.object(app, "run"),
            patch("fujimoto.cli.attach_session"),
            patch("fujimoto.cli.take_pending_action", return_value=None),
            patch("fujimoto.cli.set_terminal_title"),
        ):
            main()
        confirm.assert_not_called()


class TestConfirmRelaunch:
    TARGET = LaunchTarget("p", Path("/tmp/r"), "p/s", "direct", "0f76b65d-xyz")

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [("", True), ("y", True), ("YES", True), ("n", False), ("no", False)],
    )
    def test_answer(
        self,
        answer: str,
        expected: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with (
            patch("fujimoto.cli.sys.stdin") as stdin,
            patch("builtins.input", return_value=answer) as ask,
        ):
            stdin.isatty.return_value = True
            assert _confirm_relaunch(self.TARGET) is expected
        assert "p/s isn't running" in capsys.readouterr().out
        assert "(0f76b65d)" in ask.call_args.args[0]

    def test_end_of_input_means_no(self) -> None:
        with (
            patch("fujimoto.cli.sys.stdin") as stdin,
            patch("builtins.input", side_effect=EOFError),
        ):
            stdin.isatty.return_value = True
            assert _confirm_relaunch(self.TARGET) is False

    def test_no_terminal_starts_nothing(self) -> None:
        with (
            patch("fujimoto.cli.sys.stdin") as stdin,
            patch("builtins.input") as ask,
        ):
            stdin.isatty.return_value = False
            assert _confirm_relaunch(self.TARGET) is False
        ask.assert_not_called()


class TestLoadPageStep:
    def _write_config(self, text: str) -> None:
        path = global_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_unset_uses_half_a_page(self) -> None:
        PagingListView.page_step = PageStep("rows", 9)
        SessionApp()._load_page_step()
        assert PagingListView.page_step == PageStep("percent", 50)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("page_step: 25%\n", PageStep("percent", 25)),
            ("page_step: 6\n", PageStep("rows", 6)),
        ],
    )
    def test_reads_the_global_config(self, text: str, expected: PageStep) -> None:
        self._write_config(text)
        SessionApp()._load_page_step()
        assert PagingListView.page_step == expected

    def test_invalid_config_falls_back_to_default(self) -> None:
        self._write_config("page_step: 0%\n")
        SessionApp()._load_page_step()
        assert PagingListView.page_step == PageStep("percent", 50)

    @pytest.mark.asyncio
    async def test_refresh_rereads_the_config(self, tmp_path: Path) -> None:
        wt = tmp_path / "20260308-feature"
        with _patch_git_info(worktrees=[wt]):
            app = SessionApp()
            async with app.run_test() as pilot:
                await pilot.pause()
                assert PagingListView.page_step == PageStep("percent", 50)
                self._write_config("page_step: 4\n")
                await pilot.press("r")
                await pilot.pause()
                assert PagingListView.page_step == PageStep("rows", 4)

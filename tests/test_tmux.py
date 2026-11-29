from __future__ import annotations

import shlex
import subprocess

from pathlib import Path
from unittest.mock import ANY, MagicMock, call, patch

import pytest

from fujimoto import tmux
from fujimoto.tmux import (
    LOOP_PID_OPTION,
    LOOP_REGISTRY_PREFIX,
    PENDING_ACTION_OPTION,
    PENDING_RESTART,
    current_session,
    loop_client,
    request_restart,
    TmuxError,
    _configure_session,
    _ensure_extended_keys,
    _ensure_focus_events,
    _meta_key_label,
    attach_session,
    build_claude_command,
    create_session,
    create_session_with_command,
    display_message,
    get_session_path,
    install_tmux,
    is_tmux_installed,
    kill_session,
    launch_claude_in_tmux,
    list_project_sessions,
    rename_session,
    session_exists,
    session_name,
    set_terminal_title,
    take_pending_action,
)


class TestSessionName:
    def test_format(self) -> None:
        assert session_name("my-project", "20260309-fix") == "my-project/20260309-fix"

    def test_with_special_chars(self) -> None:
        assert session_name("proj", "a-b-c") == "proj/a-b-c"


class TestIsTmuxInstalled:
    def test_true_when_found_and_runnable(self) -> None:
        with (
            patch("fujimoto.tmux.shutil.which", return_value="/usr/bin/tmux"),
            patch(
                "fujimoto.tmux.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="tmux 3.4\n", stderr=""),
            ),
        ):
            assert is_tmux_installed() is True

    def test_false_when_found_but_crashes_on_start(self) -> None:
        # Broken Windows MSYS tmux: rc=0xC0000139 (STATUS_ENTRYPOINT_NOT_FOUND).
        with (
            patch("fujimoto.tmux.shutil.which", return_value="C:/git/usr/bin/tmux"),
            patch(
                "fujimoto.tmux.subprocess.run",
                return_value=MagicMock(returncode=3221225785, stdout="", stderr=""),
            ),
        ):
            assert is_tmux_installed() is False

    def test_false_when_missing(self) -> None:
        with patch("fujimoto.tmux.shutil.which", return_value=None):
            assert is_tmux_installed() is False


class TestInstallTmux:
    def test_raises_when_brew_missing(self) -> None:
        with (
            patch("fujimoto.tmux.sys.platform", "darwin"),
            patch("fujimoto.tmux.shutil.which", return_value=None),
        ):
            with pytest.raises(TmuxError, match="brew is not installed"):
                install_tmux()

    def test_raises_on_brew_failure(self) -> None:
        def which_side_effect(cmd: str) -> str | None:
            if cmd == "brew":
                return "/opt/homebrew/bin/brew"
            return None

        with (
            patch("fujimoto.tmux.sys.platform", "darwin"),
            patch("fujimoto.tmux.shutil.which", side_effect=which_side_effect),
            patch(
                "fujimoto.tmux.subprocess.run",
                return_value=MagicMock(returncode=1),
            ),
        ):
            with pytest.raises(TmuxError, match="Failed to install"):
                install_tmux()

    def test_raises_when_not_on_path_after_install(self) -> None:
        call_count = 0

        def which_side_effect(cmd: str) -> str | None:
            nonlocal call_count
            if cmd == "brew":
                return "/opt/homebrew/bin/brew"
            call_count += 1
            if call_count <= 1:
                return None  # Before install
            return None  # Still not found after install

        with (
            patch("fujimoto.tmux.sys.platform", "darwin"),
            patch("fujimoto.tmux.shutil.which", side_effect=which_side_effect),
            patch(
                "fujimoto.tmux.subprocess.run",
                return_value=MagicMock(returncode=0),
            ),
        ):
            with pytest.raises(TmuxError, match="not found on PATH"):
                install_tmux()

    def test_linux_raises_with_apt_hint(self) -> None:
        def which_side_effect(cmd: str) -> str | None:
            return "/usr/bin/apt-get" if cmd == "apt-get" else None

        with (
            patch("fujimoto.tmux.sys.platform", "linux"),
            patch("fujimoto.tmux.shutil.which", side_effect=which_side_effect),
        ):
            with pytest.raises(TmuxError, match="apt-get install"):
                install_tmux()

    def test_linux_raises_with_pacman_hint(self) -> None:
        def which_side_effect(cmd: str) -> str | None:
            return "/usr/bin/pacman" if cmd == "pacman" else None

        with (
            patch("fujimoto.tmux.sys.platform", "linux"),
            patch("fujimoto.tmux.shutil.which", side_effect=which_side_effect),
        ):
            with pytest.raises(TmuxError, match="pacman -S"):
                install_tmux()

    def test_linux_raises_with_generic_hint_when_no_pkg_manager(self) -> None:
        with (
            patch("fujimoto.tmux.sys.platform", "linux"),
            patch("fujimoto.tmux.shutil.which", return_value=None),
        ):
            with pytest.raises(TmuxError, match="package manager"):
                install_tmux()


class TestListProjectSessions:
    def test_filters_by_project(self) -> None:
        mock_result = MagicMock(
            returncode=0,
            stdout="my-proj/20260309-fix\nother/thing\nmy-proj/20260308-test\n",
        )
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            result = list_project_sessions("my-proj")
            assert result == ["my-proj/20260309-fix", "my-proj/20260308-test"]

    def test_returns_empty_on_failure(self) -> None:
        mock_result = MagicMock(returncode=1)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            assert list_project_sessions("proj") == []

    def test_returns_empty_when_no_matches(self) -> None:
        mock_result = MagicMock(returncode=0, stdout="other/session\n")
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            assert list_project_sessions("my-proj") == []


class TestSessionExists:
    def test_returns_true_on_success(self) -> None:
        mock_result = MagicMock(returncode=0)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            assert session_exists("my-proj/test") is True

    def test_returns_false_on_failure(self) -> None:
        mock_result = MagicMock(returncode=1)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            assert session_exists("my-proj/test") is False


class TestKillSession:
    def test_kills_session(self) -> None:
        mock_result = MagicMock(returncode=0)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            kill_session("my-proj/test")

    def test_raises_on_failure(self) -> None:
        mock_result = MagicMock(returncode=1)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            with pytest.raises(TmuxError, match="Failed to kill"):
                kill_session("my-proj/test")


class TestRenameSession:
    def test_renames_session(self) -> None:
        mock_result = MagicMock(returncode=0)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=mock_result
        ) as mock_run:
            rename_session("proj/old-name", "proj/new-name")
            mock_run.assert_called_once_with(
                ["tmux", "rename-session", "-t", "proj/old-name", "proj/new-name"],
                capture_output=True,
            )

    def test_raises_on_failure(self) -> None:
        mock_result = MagicMock(returncode=1)
        with patch("fujimoto.tmux.subprocess.run", return_value=mock_result):
            with pytest.raises(TmuxError, match="Failed to rename"):
                rename_session("proj/old", "proj/new")


class TestCreateSession:
    def test_creates_session_and_configures(self, tmp_path: Path) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            create_session("proj/test", tmp_path)

            calls = mock_run.call_args_list
            # After clearing cmux's pane identity: new-session running claude
            assert calls[1] == call(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    "proj/test",
                    "-c",
                    str(tmp_path),
                    "claude",
                ],
                check=True,
                env=ANY,
            )

    def test_creates_session_with_system_prompt(self, tmp_path: Path) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            create_session("proj/test", tmp_path, system_prompt="You are in a worktree")

            calls = mock_run.call_args_list
            assert calls[1] == call(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    "proj/test",
                    "-c",
                    str(tmp_path),
                    "claude --append-system-prompt 'You are in a worktree'",
                ],
                check=True,
                env=ANY,
            )


class TestCreateSessionFork:
    def test_passes_fork_flags_to_tmux(self, tmp_path: Path) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            create_session(
                "proj/fork",
                tmp_path,
                system_prompt="you are a fork",
                resume_session_id="abc",
                fork_session=True,
            )
            assert mock_run.call_args_list[1] == call(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    "proj/fork",
                    "-c",
                    str(tmp_path),
                    "claude --resume abc --fork-session "
                    "--append-system-prompt 'you are a fork'",
                ],
                check=True,
                env=ANY,
            )


class TestBuildClaudeCommand:
    """The flags compose; they used to be mutually exclusive."""

    def test_plain(self) -> None:
        assert build_claude_command() == "claude"

    def test_system_prompt_only(self) -> None:
        assert (
            build_claude_command(system_prompt="hello")
            == "claude --append-system-prompt 'hello'"
        )

    def test_resume_only(self) -> None:
        assert build_claude_command(resume_session_id="abc") == "claude --resume abc"

    def test_extra_args_come_first_and_are_quoted(self) -> None:
        assert (
            build_claude_command(
                resume_session_id="abc",
                extra_args=("--plugin-dir", "my plugins", "$HOME"),
            )
            == "claude --plugin-dir 'my plugins' '$HOME' --resume abc"
        )

    def test_resume_ignores_fork_flag_without_id(self) -> None:
        assert build_claude_command(fork_session=True) == "claude"

    def test_fork(self) -> None:
        assert (
            build_claude_command(resume_session_id="abc", fork_session=True)
            == "claude --resume abc --fork-session"
        )

    def test_fork_with_system_prompt(self) -> None:
        assert build_claude_command(
            system_prompt="you are a fork",
            resume_session_id="abc",
            fork_session=True,
        ) == (
            "claude --resume abc --fork-session --append-system-prompt 'you are a fork'"
        )

    def test_resume_with_system_prompt(self) -> None:
        # A plain resume never sets a prompt today, but the composition must
        # still be correct rather than silently dropping one.
        assert (
            build_claude_command(system_prompt="hi", resume_session_id="abc")
            == "claude --resume abc --append-system-prompt 'hi'"
        )

    def test_escapes_single_quotes(self) -> None:
        assert (
            build_claude_command(system_prompt="it's fine")
            == "claude --append-system-prompt 'it'\\''s fine'"
        )

    def test_command_prefix_omitted_is_plain_claude(self) -> None:
        assert (
            build_claude_command(resume_session_id="abc", command_prefix=())
            == "claude --resume abc"
        )

    def test_command_prefix_wraps_claude(self) -> None:
        # The ollama wrapper ends in `--`; everything after is claude's.
        assert (
            build_claude_command(
                prompt="hi",
                resume_session_id="abc",
                extra_args=("--verbose",),
                command_prefix=("ollama", "launch", "claude", "--model", "x:8b", "--"),
            )
            == "ollama launch claude --model x:8b -- hi --verbose --resume abc"
        )

    def test_command_prefix_parts_are_quoted(self) -> None:
        assert build_claude_command(command_prefix=("my ollama",)) == "'my ollama'"


class TestTakePendingAction:
    """`Ctrl-A f` records intent as a session option, then detaches."""

    def test_returns_and_clears_action(self) -> None:
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="fork\n"),
                MagicMock(returncode=0),
            ]
            assert take_pending_action("proj/wt") == "fork"
            assert mock_run.call_args_list[0].args[0] == [
                "tmux",
                "show-options",
                "-t",
                "proj/wt",
                "-v",
                "@fujimoto_pending_action",
            ]
            # Must be cleared, or every later detach would re-trigger the fork.
            assert mock_run.call_args_list[1].args[0] == [
                "tmux",
                "set-option",
                "-t",
                "proj/wt",
                "-u",
                "@fujimoto_pending_action",
            ]

    def test_unset_option_is_not_pending(self) -> None:
        # Reading an unset option exits non-zero; so does a dead session.
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="invalid option: @fujimoto_pending_action"
            )
            assert take_pending_action("proj/wt") is None
            assert mock_run.call_count == 1  # nothing to clear

    def test_blank_value_is_not_pending(self) -> None:
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="  \n")
            assert take_pending_action("proj/wt") is None


class TestConfigureSession:
    def test_installs_fujimoto_key_table_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FUJIMOTO_META_KEY", raising=False)
        monkeypatch.delenv("FUJIMOTO_TMUX_PREFIX", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            _configure_session("proj/test")

            cmds = [c.args[0] for c in mock_run.call_args_list]
            # Status hint mentions fujimoto chord with new default ^A
            status_cmd = next(
                c
                for c in cmds
                if c[:3] == ["tmux", "set-option", "-t"] and c[4] == "status-right"
            )
            assert "Fujimoto: ^A t/T/w/v/f/s/d/r/x/[" in status_cmd[5]
            assert "^A t toggles" in status_cmd[5]
            assert "help: ^A ?" in status_cmd[5]
            # fujimoto-table bindings present (server-global, no -t)
            table_keys = [
                c[4] for c in cmds if c[:4] == ["tmux", "bind-key", "-T", "fujimoto"]
            ]
            assert set(table_keys) == {
                "t",
                "T",
                "v",
                "w",
                "f",
                "s",
                "d",
                "r",
                "x",
                "[",
                "?",
            }
            # The fork binding must prompt for both name and base branch, and
            # thread the client tty through so switch-client has a target.
            fork_cmd = next(
                c
                for c in cmds
                if c[:4] == ["tmux", "bind-key", "-T", "fujimoto"] and c[4] == "f"
            )
            # f flags the session and detaches so the TUI can take over.
            # `set-option` deliberately has no -t: a binding targets its own
            # session, and -t "#{session_name}" is not format-expanded.
            assert fork_cmd[5:] == [
                "set-option",
                "@fujimoto_pending_action",
                "fork",
                "\\;",
                "detach-client",
            ]
            # Root C-a switches to fujimoto table (server-global, no -t)
            assert any(
                c[:5] == ["tmux", "bind-key", "-n", "C-a", "switch-client"]
                for c in cmds
            )

    def test_default_prefix_is_c_b(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FUJIMOTO_META_KEY", raising=False)
        monkeypatch.delenv("FUJIMOTO_TMUX_PREFIX", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            _configure_session("proj/test")
            cmds = [c.args[0] for c in mock_run.call_args_list]
            # prefix is set to C-b
            assert any(
                c[:3] == ["tmux", "set-option", "-t"]
                and c[4] == "prefix"
                and c[5] == "C-b"
                for c in cmds
            )
            # send-prefix bound to C-b
            assert any(
                c[:5] == ["tmux", "bind-key", "-t", "proj/test", "C-b"]
                and c[5] == "send-prefix"
                for c in cmds
            )
            # default prefix matches DEFAULT_PREFIX_KEY -> no unbind C-b
            assert not any(
                c[:3] == ["tmux", "unbind-key", "-t"] and c[4] == "C-b" for c in cmds
            )

    def test_custom_prefix_unbinds_default_c_b(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FUJIMOTO_META_KEY", "C-f")
        monkeypatch.setenv("FUJIMOTO_TMUX_PREFIX", "C-a")
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            _configure_session("proj/test")
            cmds = [c.args[0] for c in mock_run.call_args_list]
            # prefix set to C-a
            assert any(
                c[:3] == ["tmux", "set-option", "-t"]
                and c[4] == "prefix"
                and c[5] == "C-a"
                for c in cmds
            )
            # Old C-b prefix unbound
            assert any(
                c[:3] == ["tmux", "unbind-key", "-t"] and c[4] == "C-b" for c in cmds
            )
            # send-prefix bound on C-a
            assert any(
                c[:5] == ["tmux", "bind-key", "-t", "proj/test", "C-a"]
                and c[5] == "send-prefix"
                for c in cmds
            )

    def test_collision_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FUJIMOTO_META_KEY", "C-a")
        monkeypatch.setenv("FUJIMOTO_TMUX_PREFIX", "C-a")
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ):
            with pytest.raises(TmuxError, match="both set to 'C-a'"):
                _configure_session("proj/test")

    def test_disabled_when_meta_key_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FUJIMOTO_META_KEY", "")
        monkeypatch.delenv("FUJIMOTO_TMUX_PREFIX", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            _configure_session("proj/test")

            cmds = [c.args[0] for c in mock_run.call_args_list]
            assert not any(
                c[:4] == ["tmux", "bind-key", "-T", "fujimoto"] for c in cmds
            )
            assert not any(
                c[:2] == ["tmux", "bind-key"] and "switch-client" in c for c in cmds
            )
            # Status hint omits the chord prefix and uses configured prefix label
            status_cmd = next(
                c
                for c in cmds
                if c[:3] == ["tmux", "set-option", "-t"] and c[4] == "status-right"
            )
            assert "Fujimoto" not in status_cmd[5]
            assert "^B D" in status_cmd[5]

    def test_custom_meta_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FUJIMOTO_META_KEY", "M-f")
        monkeypatch.delenv("FUJIMOTO_TMUX_PREFIX", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            _configure_session("proj/test")

            cmds = [c.args[0] for c in mock_run.call_args_list]
            assert any(
                c[:5] == ["tmux", "bind-key", "-n", "M-f", "switch-client"]
                for c in cmds
            )


class TestMetaKeyLabel:
    def test_ctrl_key(self) -> None:
        assert _meta_key_label("C-f") == "^F"

    def test_other_key(self) -> None:
        assert _meta_key_label("M-f") == "M-f"


class TestGetSessionPath:
    def test_returns_path_on_success(self) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run",
            return_value=MagicMock(returncode=0, stdout="/tmp/abc\n"),
        ):
            assert get_session_path("proj/test") == Path("/tmp/abc")

    def test_returns_none_on_failure(self) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run",
            return_value=MagicMock(returncode=1, stdout=""),
        ):
            assert get_session_path("proj/test") is None


class TestDisplayMessage:
    def test_invokes_tmux_display_message(self) -> None:
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            display_message("proj/test", "hello")
            mock_run.assert_called_once_with(
                ["tmux", "display-message", "-t", "proj/test", "hello"],
                capture_output=True,
            )


class TestCreateSessionWithCommand:
    def test_creates_session_with_custom_command(self, tmp_path: Path) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            create_session_with_command("proj/pr-test", tmp_path, "echo hello")

            calls = mock_run.call_args_list
            assert calls[1] == call(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    "proj/pr-test",
                    "-c",
                    str(tmp_path),
                    "echo hello",
                ],
                check=True,
                env=ANY,
            )


def _proc(stdout: str = "", rc: int = 0) -> MagicMock:
    return MagicMock(returncode=rc, stdout=stdout)


class TestAttachSession:
    def _attach(self, legacy_mark: str) -> list[list[str]]:
        def run(cmd: list[str], **kw: object) -> MagicMock:
            if cmd[1] == "show-options":
                return _proc(legacy_mark)
            return _proc()

        with (
            patch("fujimoto.tmux.os.getpid", return_value=4242),
            patch("fujimoto.tmux._refresh_session_config"),
            patch("fujimoto.tmux.subprocess.run", side_effect=run) as mock_run,
        ):
            attach_session("proj/test")
        return [c.args[0] for c in mock_run.call_args_list]

    def test_registers_attaches_and_unregisters(self) -> None:
        cmds = self._attach("4242\n")
        key = f"{LOOP_REGISTRY_PREFIX}4242"
        base = ["tmux", "set-option", "-t", "proj/test"]
        assert cmds[0] == [*base, key, "4242"]
        assert cmds[1] == [*base, LOOP_PID_OPTION, "4242"]
        assert cmds[2] == ["tmux", "attach-session", "-t", "proj/test"]
        assert [*base, "-u", key] in cmds[3:]
        assert cmds[-1] == [*base, "-u", LOOP_PID_OPTION]

    def test_leaves_another_loops_legacy_mark(self) -> None:
        cmds = self._attach("9999\n")  # a second loop attached meanwhile
        unset = [c for c in cmds if "-u" in c]
        assert unset == [
            [
                "tmux",
                "set-option",
                "-t",
                "proj/test",
                "-u",
                f"{LOOP_REGISTRY_PREFIX}4242",
            ]
        ]


class TestAttachSessionCmuxBinding:
    def _attach(self, bound: bool) -> tuple[MagicMock, MagicMock, list[str]]:
        order: list[str] = []

        def run(cmd: list[str], **kw: object) -> MagicMock:
            order.append(cmd[1])
            return _proc()

        with (
            patch("fujimoto.tmux._refresh_session_config"),
            patch("fujimoto.tmux.subprocess.run", side_effect=run),
            patch(
                "fujimoto.tmux.cmux.set_resume_binding",
                side_effect=lambda n: order.append("bind") or bound,
            ) as set_binding,
            patch(
                "fujimoto.tmux.cmux.clear_resume_binding",
                side_effect=lambda n: order.append("unbind"),
            ) as clear_binding,
        ):
            attach_session("proj/test")
        return set_binding, clear_binding, order

    def test_binds_the_pane_while_attached(self) -> None:
        set_binding, clear_binding, order = self._attach(bound=True)
        set_binding.assert_called_once_with("proj/test")
        clear_binding.assert_called_once_with("proj/test")
        assert order.index("bind") < order.index("attach-session")
        assert order.index("unbind") > order.index("attach-session")

    def test_clears_nothing_it_did_not_set(self) -> None:
        _, clear_binding, _ = self._attach(bound=False)
        clear_binding.assert_not_called()


class TestCmuxSurfaceScope:
    def test_new_server_never_sees_the_pane_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CMUX_SURFACE_ID", "SURFACE-1")
        monkeypatch.setenv("CMUX_PANEL_ID", "PANEL-1")
        monkeypatch.setenv("CMUX_WORKSPACE_ID", "WS-1")
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            create_session("proj/test", tmp_path)
        new_session = next(
            c for c in mock_run.call_args_list if c.args[0][1] == "new-session"
        )
        env = new_session.kwargs["env"]
        assert "CMUX_SURFACE_ID" not in env
        assert "CMUX_PANEL_ID" not in env
        assert env["CMUX_WORKSPACE_ID"] == "WS-1"  # workspace scope is fine

    @pytest.mark.parametrize("command", [None, "echo hi"])
    def test_running_server_is_cleaned_first(
        self, tmp_path: Path, command: str | None
    ) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            if command is None:
                create_session("proj/test", tmp_path)
            else:
                create_session_with_command("proj/test", tmp_path, command)
        assert mock_run.call_args_list[0].args[0] == [
            "tmux",
            "set-environment",
            "-gu",
            "CMUX_SURFACE_ID",
            ";",
            "set-environment",
            "-gu",
            "CMUX_PANEL_ID",
            ";",
            "set-environment",
            "-gu",
            "CMUX_HISTORY_FILE",
        ]
        assert mock_run.call_args_list[1].args[0][1] == "new-session"

    def test_no_server_is_not_an_error(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.enable(redact=False, log_dir=tmp_path)
        try:
            with patch(
                "fujimoto.tmux.subprocess.run",
                return_value=MagicMock(returncode=1, stderr="no server running"),
            ):
                tmux._forget_surface_scope()  # no raise
        finally:
            debug.disable()
        assert (
            "tmux.forget_surface_scope rc=1" in next(tmp_path.glob("*.log")).read_text()
        )


class TestRefreshSessionConfig:
    def test_reapplies_config_so_new_bindings_reach_running_sessions(self) -> None:
        with patch("fujimoto.tmux._configure_session") as configure:
            tmux._refresh_session_config("p/s")
        configure.assert_called_once_with("p/s")

    @pytest.mark.parametrize(
        "error",
        [TmuxError("clash"), subprocess.CalledProcessError(1, "tmux"), OSError()],
    )
    def test_failure_does_not_stop_the_attach(self, error: Exception) -> None:
        with patch("fujimoto.tmux._configure_session", side_effect=error):
            tmux._refresh_session_config("p/s")  # no raise


def _options(*pids: int, legacy: int | None = None) -> str:
    lines = [f"{LOOP_REGISTRY_PREFIX}{pid} {pid}" for pid in pids]
    if legacy is not None:
        lines.append(f"{LOOP_PID_OPTION} {legacy}")
    return "\n".join(["@other_option x", *lines]) + "\n"


class TestLoopClient:
    def _run(
        self, options: str | None, clients: str, ps: str
    ) -> tuple[str | None, list[list[str]]]:
        def run(cmd: list[str], **kw: object) -> MagicMock:
            if cmd[:2] == ["tmux", "show-options"]:
                return _proc(options or "", 0 if options is not None else 1)
            if cmd[:2] == ["tmux", "list-clients"]:
                return _proc(clients)
            if cmd[0] == "ps":
                return _proc(ps)
            if cmd[:2] == ["tmux", "set-option"]:
                return _proc()
            raise AssertionError(cmd)

        with patch("fujimoto.tmux.subprocess.run", side_effect=run) as mock_run:
            tty = loop_client("p/s")
        return tty, [c.args[0] for c in mock_run.call_args_list]

    def test_client_whose_parent_is_a_registered_loop(self) -> None:
        tty, _ = self._run(
            _options(100),
            "201 /dev/ttys001\n202 /dev/ttys002\n",
            " 201  50\n 202 100\n 100 1\n",
        )
        assert tty == "/dev/ttys002"

    def test_legacy_mark_from_an_older_loop(self) -> None:
        tty, _ = self._run(_options(legacy=100), "202 /dev/t2\n", " 202 100\n")
        assert tty == "/dev/t2"

    def test_dead_loop_holding_the_legacy_mark(self) -> None:
        """A second window's loop took the mark and was killed with its window."""
        tty, cmds = self._run(
            _options(100, 300, legacy=300),
            "202 /dev/ttys002\n",
            " 202 100\n 100 1\n",  # 300 is no longer running
        )
        assert tty == "/dev/ttys002"
        assert [
            "tmux",
            "set-option",
            "-t",
            "p/s",
            "-u",
            f"{LOOP_REGISTRY_PREFIX}300",
        ] in cmds

    def test_unmarked_session(self) -> None:
        tty, cmds = self._run(None, "", "")
        assert tty is None
        assert len(cmds) == 1  # no client lookup needed

    def test_stale_mark_with_only_a_plain_attach(self) -> None:
        tty, _ = self._run(_options(legacy=100), "201 /dev/ttys001\n", " 201 50\n")
        assert tty is None

    def test_no_clients(self) -> None:
        tty, _ = self._run(_options(legacy=100), "", "")
        assert tty is None

    def test_ignores_garbage(self) -> None:
        options = f"{LOOP_REGISTRY_PREFIX}abc 1\n{LOOP_PID_OPTION} abc\n"
        assert self._run(options, "", "")[0] is None

    def test_quoted_values_and_malformed_lines(self) -> None:
        tty, _ = self._run(
            f'{LOOP_PID_OPTION} "100"\n', "junk\n201 /dev/t1\n", "oops\n201 100\n"
        )
        assert tty == "/dev/t1"


class TestRequestRestart:
    def test_flags_then_detaches_the_client(self) -> None:
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            request_restart("p/s", "/dev/ttys002")
        assert [c.args[0] for c in mock_run.call_args_list] == [
            ["tmux", "set-option", "-t", "p/s", PENDING_ACTION_OPTION, PENDING_RESTART],
            ["tmux", "detach-client", "-t", "/dev/ttys002"],
        ]


class TestCurrentSession:
    def test_outside_tmux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
        assert current_session() is None

    def test_inside_tmux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TMUX", "/tmp/sock,1,0")
        monkeypatch.setenv("TMUX_PANE", "%3")
        with patch("fujimoto.tmux.subprocess.run", return_value=_proc("p/s\n")) as r:
            assert current_session() == "p/s"
        assert r.call_args.args[0][-3:] == ["-t", "%3", "#{session_name}"]

    def test_pane_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TMUX", "/tmp/sock,1,0")
        monkeypatch.setenv("TMUX_PANE", "%3")
        with patch("fujimoto.tmux.subprocess.run", return_value=_proc("", 1)):
            assert current_session() is None


class TestBuildClaudeCommandSessionAndPrompt:
    def test_session_id(self) -> None:
        assert build_claude_command(session_id="abc") == "claude --session-id abc"

    def test_prompt_is_quoted_and_precedes_launch_options(self) -> None:
        cmd = build_claude_command(
            prompt="fix the 'tests'",
            extra_args=("--allowedTools", "Bash", "Read"),
            session_id="abc",
        )
        assert cmd == (
            "claude 'fix the '\"'\"'tests'\"'\"'' --allowedTools Bash Read "
            "--session-id abc"
        )
        assert shlex.split(cmd)[1] == "fix the 'tests'"

    def test_empty_prompt_is_omitted(self) -> None:
        assert build_claude_command(prompt="") == "claude"


class TestLaunchClaudeInTmux:
    def test_attaches_when_session_exists(self, tmp_path: Path) -> None:
        with (
            patch("fujimoto.tmux.session_exists", return_value=True),
            patch("fujimoto.tmux.attach_session") as mock_attach,
        ):
            launch_claude_in_tmux("proj", tmp_path / "20260309-test")
            mock_attach.assert_called_once_with("proj/20260309-test")

    def test_creates_and_attaches_when_no_session(self, tmp_path: Path) -> None:
        with (
            patch("fujimoto.tmux.session_exists", return_value=False),
            patch("fujimoto.tmux.create_session") as mock_create,
            patch("fujimoto.tmux.attach_session") as mock_attach,
        ):
            wt_path = tmp_path / "20260309-test"
            launch_claude_in_tmux("proj", wt_path)
            mock_create.assert_called_once_with(
                "proj/20260309-test",
                wt_path,
                system_prompt=None,
                resume_session_id=None,
                fork_session=False,
                extra_args=(),
                session_id=None,
                prompt=None,
                command_prefix=(),
            )
            mock_attach.assert_called_once_with("proj/20260309-test")

    def test_detached_launch_creates_without_attaching(self, tmp_path: Path) -> None:
        with (
            patch("fujimoto.tmux.session_exists", return_value=False),
            patch("fujimoto.tmux.create_session") as mock_create,
            patch("fujimoto.tmux.attach_session") as mock_attach,
        ):
            launch_claude_in_tmux(
                "proj", tmp_path / "wt", session_id="sid", prompt="go", attach=False
            )
            assert mock_create.call_args.kwargs["session_id"] == "sid"
            assert mock_create.call_args.kwargs["prompt"] == "go"
            mock_attach.assert_not_called()

    def test_uses_explicit_tmux_name(self, tmp_path: Path) -> None:
        with (
            patch("fujimoto.tmux.session_exists", return_value=True),
            patch("fujimoto.tmux.attach_session") as mock_attach,
        ):
            launch_claude_in_tmux("proj", tmp_path, "proj/direct-1")
            mock_attach.assert_called_once_with("proj/direct-1")


class TestEnsureExtendedKeys:
    def test_sets_global_extended_keys_and_appends_extkeys(self) -> None:
        def run_side_effect(args: list[str], **kwargs: object) -> MagicMock:
            if args[:3] == ["tmux", "show-options", "-s"]:
                return MagicMock(returncode=0, stdout="")
            return MagicMock(returncode=0)

        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=run_side_effect
        ) as mock_run:
            _ensure_extended_keys()

            calls = mock_run.call_args_list
            assert (
                call(
                    ["tmux", "set-option", "-g", "extended-keys", "always"],
                    check=True,
                )
                in calls
            )
            assert (
                call(
                    [
                        "tmux",
                        "set-option",
                        "-s",
                        "-a",
                        "terminal-features",
                        "xterm*:extkeys",
                    ],
                    check=True,
                )
                in calls
            )

    def test_skips_append_when_extkeys_already_present(self) -> None:
        def run_side_effect(args: list[str], **kwargs: object) -> MagicMock:
            if args[:3] == ["tmux", "show-options", "-s"]:
                return MagicMock(
                    returncode=0,
                    stdout="terminal-features[0] xterm*:extkeys\n",
                )
            return MagicMock(returncode=0)

        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=run_side_effect
        ) as mock_run:
            _ensure_extended_keys()

            # Should NOT have the append call
            for c in mock_run.call_args_list:
                if c[0][0][:4] == ["tmux", "set-option", "-s", "-a"]:
                    pytest.fail("Should not append extkeys when already present")


class TestEnsureFocusEvents:
    @staticmethod
    def _run(current: str, returncode: int = 0):
        def side_effect(args: list[str], **kwargs: object) -> MagicMock:
            if args[:2] == ["tmux", "show-options"]:
                return MagicMock(returncode=returncode, stdout=current)
            return MagicMock(returncode=0)

        return side_effect

    def test_turns_on_server_focus_events_when_off(self) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=self._run("off\n")
        ) as mock_run:
            _ensure_focus_events()

        assert (
            call(
                ["tmux", "set-option", "-s", "focus-events", "on"],
                capture_output=True,
                text=True,
            )
            in mock_run.call_args_list
        )

    def test_skips_set_when_already_on(self) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=self._run("on\n")
        ) as mock_run:
            _ensure_focus_events()

        assert all(c[0][0][1] != "set-option" for c in mock_run.call_args_list)

    def test_sets_when_option_cannot_be_read(self) -> None:
        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=self._run("", returncode=1)
        ) as mock_run:
            _ensure_focus_events()

        assert (
            call(
                ["tmux", "set-option", "-s", "focus-events", "on"],
                capture_output=True,
                text=True,
            )
            in mock_run.call_args_list
        )

    def test_logs_previous_value(self, tmp_path: Path) -> None:
        from fujimoto import debug

        debug.enable(redact=False, log_dir=tmp_path)
        try:
            with patch("fujimoto.tmux.subprocess.run", side_effect=self._run("off")):
                _ensure_focus_events()
        finally:
            debug.disable()

        log = next(tmp_path.glob("*.log")).read_text()
        assert "tmux.focus_events" in log
        assert "previous=off" in log
        assert "changed=True" in log

    def test_failed_set_is_logged_not_raised(self, tmp_path: Path) -> None:
        from fujimoto import debug

        def side_effect(args: list[str], **kwargs: object) -> MagicMock:
            if args[:2] == ["tmux", "show-options"]:
                return MagicMock(returncode=0, stdout="off")
            if args[:2] == ["tmux", "set-option"]:
                return MagicMock(returncode=1, stderr="invalid option")
            return MagicMock(returncode=0)

        debug.enable(redact=False, log_dir=tmp_path)
        try:
            with patch("fujimoto.tmux.subprocess.run", side_effect=side_effect):
                _ensure_focus_events()
        finally:
            debug.disable()

        log = next(tmp_path.glob("*.log")).read_text()
        assert "changed=False" in log
        assert "error=1" in log
        assert "invalid option" in log

    @pytest.mark.parametrize("command", [None, "echo hi"])
    def test_create_session_survives_failed_set(
        self, tmp_path: Path, command: str | None
    ) -> None:
        def side_effect(args: list[str], **kwargs: object) -> MagicMock:
            if args[:3] == ["tmux", "set-option", "-s"] and "focus-events" in args:
                return MagicMock(returncode=1, stderr="invalid option")
            if args[:2] == ["tmux", "show-options"]:
                return MagicMock(returncode=0, stdout="")
            return MagicMock(returncode=0)

        with (
            patch("fujimoto.tmux.subprocess.run", side_effect=side_effect),
            patch("fujimoto.tmux._configure_session") as mock_configure,
            patch("fujimoto.tmux._ensure_extended_keys") as mock_extkeys,
            patch("fujimoto.tmux._apply_quick_terminal_setting") as mock_quick,
        ):
            if command is None:
                create_session("proj/test", tmp_path)
            else:
                create_session_with_command("proj/test", tmp_path, command)

        mock_configure.assert_called_once_with("proj/test")
        mock_extkeys.assert_called_once()
        mock_quick.assert_called_once()

    @pytest.mark.parametrize("command", [None, "echo hi"])
    def test_create_session_sets_it_before_anything_else(
        self, tmp_path: Path, command: str | None
    ) -> None:
        # Claude Code probes focus-events once at startup, so the option has to
        # be set straight after new-session rather than after the slower
        # per-session configuration.
        with patch(
            "fujimoto.tmux.subprocess.run", side_effect=self._run("off")
        ) as mock_run:
            if command is None:
                create_session("proj/test", tmp_path)
            else:
                create_session_with_command("proj/test", tmp_path, command)

        calls = [c[0][0] for c in mock_run.call_args_list]
        assert calls[0][1] == "set-environment"  # _forget_surface_scope
        assert calls[1][1] == "new-session"
        assert calls[2] == ["tmux", "show-options", "-sv", "focus-events"]
        assert calls[3] == ["tmux", "set-option", "-s", "focus-events", "on"]


class TestSetTerminalTitle:
    def test_writes_osc_sequence(self) -> None:
        with patch("fujimoto.tmux.sys.__stdout__") as mock_stdout:
            set_terminal_title("hello")
            mock_stdout.write.assert_called_once_with("\033]0;hello\007")
            mock_stdout.flush.assert_called_once()

    def test_handles_oserror_gracefully(self) -> None:
        with patch("fujimoto.tmux.sys.__stdout__") as mock_stdout:
            mock_stdout.write.side_effect = OSError("broken pipe")
            # Should not raise
            set_terminal_title("hello")

    def test_empty_title(self) -> None:
        with patch("fujimoto.tmux.sys.__stdout__") as mock_stdout:
            set_terminal_title("")
            mock_stdout.write.assert_called_once_with("\033]0;\007")

    def test_falls_back_to_stdout_when_original_missing(self) -> None:
        with (
            patch("fujimoto.tmux.sys.__stdout__", None),
            patch("fujimoto.tmux.sys.stdout") as mock_stdout,
        ):
            set_terminal_title("hello")
            mock_stdout.write.assert_called_once_with("\033]0;hello\007")


class TestQuickTerminalBinding:
    def test_quick_terminal_key_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.tmux import quick_terminal_key

        monkeypatch.delenv("FUJIMOTO_QUICK_TERMINAL_KEY", raising=False)
        assert quick_terminal_key() == "C-`"

    def test_quick_terminal_key_env_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.tmux import quick_terminal_key

        monkeypatch.setenv("FUJIMOTO_QUICK_TERMINAL_KEY", "C-Space")
        assert quick_terminal_key() == "C-Space"

    def test_quick_terminal_key_empty_disables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.tmux import quick_terminal_key

        monkeypatch.setenv("FUJIMOTO_QUICK_TERMINAL_KEY", "")
        assert quick_terminal_key() == ""

    def test_enable_runs_bind_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.tmux import enable_quick_terminal_binding

        monkeypatch.delenv("FUJIMOTO_QUICK_TERMINAL_KEY", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            enable_quick_terminal_binding()
            args = mock_run.call_args[0][0]
            assert args[:4] == ["tmux", "bind-key", "-n", "C-`"]
            assert "if-shell" in args
            assert any("split-window -v -l 30%" in a for a in args)
            assert any("select-pane -t :.+" in a for a in args)

    def test_enable_noop_when_key_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.tmux import enable_quick_terminal_binding

        monkeypatch.setenv("FUJIMOTO_QUICK_TERMINAL_KEY", "")
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            enable_quick_terminal_binding()
            mock_run.assert_not_called()

    def test_disable_runs_unbind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.tmux import disable_quick_terminal_binding

        monkeypatch.delenv("FUJIMOTO_QUICK_TERMINAL_KEY", raising=False)
        with patch(
            "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
        ) as mock_run:
            disable_quick_terminal_binding()
            mock_run.assert_called_once_with(
                ["tmux", "unbind-key", "-n", "C-`"], capture_output=True
            )

    def test_disable_noop_when_key_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fujimoto.tmux import disable_quick_terminal_binding

        monkeypatch.setenv("FUJIMOTO_QUICK_TERMINAL_KEY", "")
        with patch("fujimoto.tmux.subprocess.run") as mock_run:
            disable_quick_terminal_binding()
            mock_run.assert_not_called()

    def test_apply_quick_terminal_setting_when_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fujimoto.settings import Settings
        from fujimoto.tmux import _apply_quick_terminal_setting

        monkeypatch.delenv("FUJIMOTO_QUICK_TERMINAL_KEY", raising=False)
        with (
            patch(
                "fujimoto.settings.load_settings",
                return_value=Settings(quick_terminal_enabled=True),
            ),
            patch(
                "fujimoto.tmux.subprocess.run", return_value=MagicMock(returncode=0)
            ) as mock_run,
        ):
            _apply_quick_terminal_setting()
            assert mock_run.called

    def test_apply_quick_terminal_setting_when_disabled(self) -> None:
        from fujimoto.settings import Settings
        from fujimoto.tmux import _apply_quick_terminal_setting

        with (
            patch(
                "fujimoto.settings.load_settings",
                return_value=Settings(quick_terminal_enabled=False),
            ),
            patch("fujimoto.tmux.subprocess.run") as mock_run,
        ):
            _apply_quick_terminal_setting()
            mock_run.assert_not_called()


class TestStopAndTerminateBindings:
    def _table_cmds(self, mock_run) -> dict[str, list[str]]:
        cmds = [c.args[0] for c in mock_run.call_args_list]
        return {
            c[4]: c[5:] for c in cmds if c[:4] == ["tmux", "bind-key", "-T", "fujimoto"]
        }

    def test_stop_flags_the_session_and_detaches(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            tmux._configure_session("proj/test")
            table = self._table_cmds(mock_run)
        # Same shape as the fork binding: no -t on set-option, literal `\;`.
        assert table["s"] == [
            "set-option",
            "@fujimoto_pending_action",
            "stop",
            "\\;",
            "detach-client",
        ]

    def test_kill_branches_on_pane_count(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            tmux._configure_session("proj/test")
            table = self._table_cmds(mock_run)
        cmd = table["x"]
        assert cmd[:3] == ["if-shell", "-F", "#{==:#{window_panes},1}"]
        # One pane: killing it ends the session, so hand over to the TUI.
        assert cmd[3] == "set-option @fujimoto_pending_action close ; detach-client"
        # A split open: `x` keeps its original meaning.
        assert cmd[4] == 'confirm-before -p "kill pane #P? (y/n)" kill-pane'

    def test_cheatsheet_mentions_stop(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            tmux._configure_session("proj/test")
            table = self._table_cmds(mock_run)
        assert "s=stop" in table["?"][-1]
        assert "x=terminate" in table["?"][-1]

    def test_meta_key_is_publicly_readable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FUJIMOTO_META_KEY", "C-g")
        assert tmux.meta_key() == "C-g"


class TestListSessionPaths:
    def test_parses_names_and_paths(self) -> None:
        result = MagicMock(
            returncode=0, stdout="proj/a\t/repo/a\nadhoc-1\t/tmp/x\nbroken\n"
        )
        with patch("fujimoto.tmux.subprocess.run", return_value=result):
            assert tmux.list_session_paths() == {
                "proj/a": Path("/repo/a"),
                "adhoc-1": Path("/tmp/x"),
            }

    def test_no_server(self) -> None:
        result = MagicMock(returncode=1, stdout="")
        with patch("fujimoto.tmux.subprocess.run", return_value=result):
            assert tmux.list_session_paths() == {}

    def test_tmux_not_installed(self) -> None:
        with patch("fujimoto.tmux.subprocess.run", side_effect=FileNotFoundError):
            assert tmux.list_session_paths() == {}

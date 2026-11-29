"""Tests for fujimoto.terminal."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from fujimoto.terminal import (
    _applescript_quote,
    _format_args,
    _has_iterm,
    _open_iterm,
    _open_linux_terminal,
    _open_terminal_app,
    _open_windows_terminal,
    _shell_line,
    open_terminal,
)


class TestApplescriptQuote:
    def test_plain_string(self) -> None:
        assert _applescript_quote("/Users/foo/bar") == "/Users/foo/bar"

    def test_backslash(self) -> None:
        assert _applescript_quote("a\\b") == "a\\\\b"

    def test_double_quote(self) -> None:
        assert _applescript_quote('a"b') == 'a\\"b'

    def test_both(self) -> None:
        assert _applescript_quote('a\\"b') == 'a\\\\\\"b'


class TestHasIterm:
    @patch("fujimoto.terminal.Path.exists", return_value=True)
    def test_installed(self, _mock: object) -> None:
        assert _has_iterm() is True

    @patch("fujimoto.terminal.Path.exists", return_value=False)
    def test_not_installed(self, _mock: object) -> None:
        assert _has_iterm() is False


class TestOpenIterm:
    @patch("fujimoto.terminal.subprocess.run")
    def test_calls_osascript(self, mock_run: object) -> None:
        _open_iterm(Path("/tmp/test"))

        assert mock_run.call_count == 1  # type: ignore[union-attr]
        args = mock_run.call_args  # type: ignore[union-attr]
        assert args[0][0][0] == "osascript"
        assert args[0][0][1] == "-e"
        assert "/tmp/test" in args[0][0][2]
        assert args[1]["check"] is True


class TestOpenTerminalApp:
    @patch("fujimoto.terminal.subprocess.run")
    def test_calls_open(self, mock_run: object) -> None:
        _open_terminal_app(Path("/tmp/test"))

        mock_run.assert_called_once_with(  # type: ignore[union-attr]
            ["open", "-a", "Terminal", "/tmp/test"], check=True
        )


class TestFormatArgs:
    def test_substitutes_placeholder(self) -> None:
        assert _format_args(["--cwd", "{dir}"], Path("/tmp/x")) == ["--cwd", "/tmp/x"]

    def test_substitutes_inline(self) -> None:
        assert _format_args(["--working-directory={dir}"], Path("/tmp/x")) == [
            "--working-directory=/tmp/x"
        ]

    def test_appends_when_no_placeholder(self) -> None:
        assert _format_args(["-e", "bash"], Path("/tmp/x")) == ["-e", "bash", "/tmp/x"]


class TestShellLine:
    def test_quotes_the_directory(self) -> None:
        assert _shell_line(Path("/a b"), None) == "cd '/a b'"

    def test_appends_the_command(self) -> None:
        line = _shell_line(Path("/x"), ["/bin/fujimoto", "resume", "id"])
        assert line == "cd /x && /bin/fujimoto resume id"


class TestOpenWithCommand:
    @patch("fujimoto.terminal.subprocess.run")
    def test_iterm_writes_the_command(self, mock_run: object) -> None:
        _open_iterm(Path("/tmp/x"), ["fujimoto", "resume", "id"])
        script = mock_run.call_args[0][0][2]  # type: ignore[union-attr]
        assert 'write text "cd /tmp/x && fujimoto resume id"' in script

    @patch("fujimoto.terminal.subprocess.run")
    def test_terminal_app_uses_do_script(self, mock_run: object) -> None:
        _open_terminal_app(Path("/tmp/x"), ["fujimoto", "resume", "id"])
        cmd = mock_run.call_args[0][0]  # type: ignore[union-attr]
        assert cmd[0] == "osascript"
        assert 'do script "cd /tmp/x && fujimoto resume id"' in cmd[2]


def _set_terminal(config_root: Path, value: str) -> None:
    path = config_root / "fujimoto" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


class TestOpenTerminalMacOS:
    @patch("fujimoto.terminal.sys.platform", "darwin")
    @patch("fujimoto.terminal.subprocess.run")
    @patch("fujimoto.terminal._has_iterm", return_value=True)
    def test_defaults_to_terminal_app(self, _has: object, mock_run: object) -> None:
        open_terminal(Path("/tmp/test"))
        mock_run.assert_called_once_with(  # type: ignore[union-attr]
            ["open", "-a", "Terminal", "/tmp/test"], check=True
        )

    @patch("fujimoto.terminal.sys.platform", "darwin")
    @patch("fujimoto.terminal.subprocess.run")
    @patch("fujimoto.terminal._has_iterm", return_value=True)
    def test_uses_iterm_when_configured(
        self, _has: object, mock_run: object, _isolated_global_config: Path
    ) -> None:
        _set_terminal(_isolated_global_config, "terminal: iterm2\n")
        open_terminal(Path("/tmp/test"))
        args = mock_run.call_args  # type: ignore[union-attr]
        assert args[0][0][0] == "osascript"
        assert "iTerm" in args[0][0][2]

    @patch("fujimoto.terminal.sys.platform", "darwin")
    @patch("fujimoto.terminal._has_iterm", return_value=False)
    def test_configured_iterm_missing_raises(
        self, _has: object, _isolated_global_config: Path
    ) -> None:
        _set_terminal(_isolated_global_config, "terminal: iterm2\n")
        with pytest.raises(OSError, match="iTerm2 is not installed"):
            open_terminal(Path("/tmp/test"))

    @patch("fujimoto.terminal.sys.platform", "darwin")
    @patch("fujimoto.terminal.subprocess.run")
    def test_unreadable_config_falls_back_to_terminal_app(
        self, mock_run: object, _isolated_global_config: Path
    ) -> None:
        _set_terminal(_isolated_global_config, "terminal: kitty\n")
        open_terminal(Path("/tmp/test"))
        mock_run.assert_called_once_with(  # type: ignore[union-attr]
            ["open", "-a", "Terminal", "/tmp/test"], check=True
        )


class TestOpenLinuxTerminal:
    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which")
    def test_uses_first_found_terminal(
        self, mock_which: object, mock_popen: object
    ) -> None:
        # Only gnome-terminal is on PATH (after x-terminal-emulator misses)
        def which(cmd: str) -> str | None:
            return "/usr/bin/gnome-terminal" if cmd == "gnome-terminal" else None

        mock_which.side_effect = which  # type: ignore[union-attr]
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("FUJIMOTO_TERMINAL", None)
            _open_linux_terminal(Path("/tmp/x"))

        cmd = mock_popen.call_args[0][0]  # type: ignore[union-attr]
        assert cmd[0] == "gnome-terminal"
        assert "--working-directory=/tmp/x" in cmd

    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which", return_value="/usr/bin/alacritty")
    def test_uses_custom_env_var(self, _which: object, mock_popen: object) -> None:
        with patch.dict(
            "os.environ",
            {"FUJIMOTO_TERMINAL": "alacritty --working-directory {dir}"},
        ):
            _open_linux_terminal(Path("/tmp/x"))

        cmd = mock_popen.call_args[0][0]  # type: ignore[union-attr]
        assert cmd == ["alacritty", "--working-directory", "/tmp/x"]

    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which", return_value="/usr/bin/myterm")
    def test_env_var_appends_dir_without_placeholder(
        self, _which: object, mock_popen: object
    ) -> None:
        with patch.dict("os.environ", {"FUJIMOTO_TERMINAL": "myterm -e bash"}):
            _open_linux_terminal(Path("/tmp/x"))

        cmd = mock_popen.call_args[0][0]  # type: ignore[union-attr]
        assert cmd == ["myterm", "-e", "bash", "/tmp/x"]

    @patch("fujimoto.terminal.shutil.which", return_value=None)
    def test_env_var_missing_executable_raises(self, _which: object) -> None:
        with patch.dict("os.environ", {"FUJIMOTO_TERMINAL": "nope --foo"}):
            with pytest.raises(OSError, match="not on PATH"):
                _open_linux_terminal(Path("/tmp/x"))

    @patch("fujimoto.terminal.shutil.which", return_value=None)
    def test_no_terminal_found_raises(self, _which: object) -> None:
        import os

        os.environ.pop("FUJIMOTO_TERMINAL", None)
        with pytest.raises(OSError, match="No supported terminal"):
            _open_linux_terminal(Path("/tmp/x"))


class TestOpenWindowsTerminal:
    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which")
    def test_uses_windows_terminal_when_available(
        self, mock_which: object, mock_popen: object
    ) -> None:
        def which(cmd: str) -> str | None:
            return "C:\\Program Files\\wt.exe" if cmd.startswith("wt") else None

        mock_which.side_effect = which  # type: ignore[union-attr]
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("FUJIMOTO_TERMINAL", None)
            _open_windows_terminal(Path(r"C:\repo"))

        cmd = mock_popen.call_args[0][0]  # type: ignore[union-attr]
        assert cmd == ["C:\\Program Files\\wt.exe", "-d", r"C:\repo"]

    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which", return_value=None)
    def test_falls_back_to_start(self, _which: object, mock_popen: object) -> None:
        import os

        os.environ.pop("FUJIMOTO_TERMINAL", None)
        _open_windows_terminal(Path(r"C:\repo"))

        args, kwargs = mock_popen.call_args  # type: ignore[union-attr]
        assert args[0][0:3] == ["cmd", "/c", "start"]
        assert kwargs["cwd"] == r"C:\repo"

    @patch("fujimoto.terminal.subprocess.Popen")
    @patch("fujimoto.terminal.shutil.which", return_value=r"C:\bin\myterm.exe")
    def test_env_var_keeps_backslash_paths(
        self, _which: object, mock_popen: object
    ) -> None:
        # Windows tokenisation: quotes are stripped, backslashes survive.
        with patch.dict(
            "os.environ",
            {"FUJIMOTO_TERMINAL": '"C:\\my tools\\term.exe" --cwd {dir}'},
        ):
            _open_windows_terminal(Path(r"C:\repo"))

        cmd = mock_popen.call_args[0][0]  # type: ignore[union-attr]
        assert cmd == ["C:\\my tools\\term.exe", "--cwd", r"C:\repo"]


class TestOpenTerminalDispatch:
    @patch("fujimoto.terminal.sys.platform", "linux")
    @patch("fujimoto.terminal._open_linux_terminal")
    def test_linux_dispatches_to_linux_handler(self, mock_handler: object) -> None:
        open_terminal(Path("/tmp/x"))
        mock_handler.assert_called_once_with(Path("/tmp/x"))  # type: ignore[union-attr]

    @patch("fujimoto.terminal.sys.platform", "linux")
    def test_linux_rejects_a_command(self) -> None:
        with pytest.raises(OSError, match="macOS-only"):
            open_terminal(Path("/tmp/x"), ["fujimoto"])

    @patch("fujimoto.terminal.sys.platform", "win32")
    @patch("fujimoto.terminal._open_windows_terminal")
    def test_windows_dispatches_to_windows_handler(self, mock_handler: object) -> None:
        open_terminal(Path(r"C:\tmp\y"))
        mock_handler.assert_called_once_with(Path(r"C:\tmp\y"))  # type: ignore[union-attr]

    @patch("fujimoto.terminal.sys.platform", "win32")
    def test_windows_rejects_a_command(self) -> None:
        with pytest.raises(OSError, match="macOS-only"):
            open_terminal(Path(r"C:\tmp\y"), ["fujimoto"])

    @patch("fujimoto.terminal.sys.platform", "sunos")
    def test_unsupported_platform_raises(self) -> None:
        with pytest.raises(OSError, match="not supported on platform"):
            open_terminal(Path("/tmp/x"))

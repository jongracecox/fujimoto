"""Tests for session links: `fujimoto.links`, `fujimoto open` and `fujimoto link`."""

from __future__ import annotations

import json
import plistlib
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fujimoto import links
from fujimoto.cli import main

SID = "0b8e5a52-3c1d-4e7f-9a20-6d4c1b2e8f90"
SITE_PAGE = Path(__file__).parent.parent / "site" / "open" / "index.html"


class TestParseOpenTarget:
    def test_bare_uuid(self) -> None:
        assert links.parse_open_target(SID) == SID

    def test_session_url(self) -> None:
        assert links.parse_open_target(f"fujimoto://session/{SID}") == SID

    def test_trailing_slash_and_whitespace(self) -> None:
        assert links.parse_open_target(f" fujimoto://session/{SID}/\n") == SID

    @pytest.mark.parametrize(
        "text",
        [
            "0b8e5a52",  # a prefix could name another session later
            SID.upper(),
            f"fujimoto://session/{SID}?prompt=hi",
            f"fujimoto://session/{SID};rm -rf ~",
            f"fujimoto://send/{SID}",
            f"https://example.com/open/#{SID}",
            f"fujimoto://session/{SID}/extra",
            "",
        ],
    )
    def test_rejects_anything_else(self, text: str) -> None:
        with pytest.raises(links.LinkError):
            links.parse_open_target(text)


class TestSessionUrl:
    def test_points_at_the_redirect_page(self) -> None:
        assert links.session_url(SID) == f"{links.REDIRECT_BASE}#{SID}"
        assert links.REDIRECT_BASE.startswith("https://")

    def test_rejects_a_prefix(self) -> None:
        with pytest.raises(links.LinkError):
            links.session_url("0b8e5a52")


class TestMarkdownLink:
    def test_plain(self) -> None:
        assert (
            links.markdown_link("fix bug", "https://x/#1") == "[fix bug](https://x/#1)"
        )

    def test_escapes_brackets(self) -> None:
        assert links.markdown_link("a [b]", "u") == r"[a \[b\]](u)"


class TestRedirectPage:
    def test_page_uses_the_same_uuid_pattern(self) -> None:
        html = SITE_PAGE.read_text()
        match = re.search(r'var UUID_PATTERN = "([^"]+)";', html)
        assert match is not None
        assert match.group(1) == links.UUID_PATTERN

    def test_page_closes_after_hand_off_only_if_still_focused(self) -> None:
        """No prompt: close before the terminal (delayed by `open`) takes focus."""
        html = SITE_PAGE.read_text()
        script = html[html.index("<script>") :]
        check = script[script.index("var HANDOFF_CHECK_MS") :]
        assert "!document.hasFocus()" in check.split("window.close()")[0]
        ms = int(re.search(r"var HANDOFF_CHECK_MS = (\d+);", script).group(1))
        assert ms / 1000 < links.HANDOFF_DELAY_S

    def test_is_session_url(self) -> None:
        assert links.is_session_url(f"fujimoto://session/{SID}")
        assert not links.is_session_url(SID)

    def test_page_closes_when_the_user_comes_back(self) -> None:
        """Closing on blur dismissed Chrome's "open this app?" prompt."""
        html = SITE_PAGE.read_text()
        script = html[html.index("<script>") :]
        assert "window.close()" in script
        assert 'addEventListener("focus", cameBack)' in script
        blur = script[script.index('addEventListener("blur"') :].split("\n", 1)[0]
        assert "close" not in blur and "finish" not in blur
        assert 'getElementById("done")' in script

    def test_page_redirects_to_the_scheme(self) -> None:
        html = SITE_PAGE.read_text()
        assert '"fujimoto://session/" + id' in html
        assert '"fujimoto resume " + id' in html


class TestHandlerScript:
    def test_calls_open_with_the_quoted_url(self) -> None:
        script = links.handler_script("/Users/me/.local/bin/fujimoto")
        assert 'quoted form of "/Users/me/.local/bin/fujimoto" & " open "' in script
        assert "quoted form of theURL" in script
        assert "display notification errMsg" in script

    def test_escapes_the_executable_path(self) -> None:
        script = links.handler_script('/odd "dir"/fujimoto')
        assert r'"/odd \"dir\"/fujimoto"' in script


class TestInstallHandler:
    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr("fujimoto.links.sys.platform", "darwin")
        monkeypatch.setattr("fujimoto.links.Path.home", lambda: tmp_path)
        return tmp_path

    def _fake_run(self, calls: list[list[str]]):
        def run(cmd, **_kw):
            calls.append(cmd)
            if cmd[0] == "osacompile":
                app = Path(cmd[2])
                (app / "Contents").mkdir(parents=True)
                with (app / "Contents" / "Info.plist").open("wb") as f:
                    plistlib.dump({"CFBundleIdentifier": "x"}, f)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return run

    def test_builds_signs_and_registers(self, home: Path) -> None:
        calls: list[list[str]] = []
        with patch("fujimoto.links.subprocess.run", side_effect=self._fake_run(calls)):
            app = links.install_handler("/bin/fujimoto")
        assert app == home / "Applications" / links.APP_NAME
        tools = [Path(c[0]).name for c in calls]
        assert tools == ["osacompile", "codesign", "lsregister"]
        with (app / "Contents" / "Info.plist").open("rb") as f:
            plist = plistlib.load(f)
        assert plist["CFBundleIdentifier"] == links.BUNDLE_ID
        assert plist["CFBundleURLTypes"][0]["CFBundleURLSchemes"] == ["fujimoto"]
        assert plist["LSUIElement"] is True
        assert not (app.parent / ".fujimoto-link.applescript").exists()

    def test_reinstall_replaces_the_old_app(self, home: Path) -> None:
        old = home / "Applications" / links.APP_NAME
        (old / "stale").mkdir(parents=True)
        calls: list[list[str]] = []
        with patch("fujimoto.links.subprocess.run", side_effect=self._fake_run(calls)):
            links.install_handler("/bin/fujimoto")
        assert not (old / "stale").exists()
        assert calls[0][1] == "-u"  # the old app is unregistered first

    def test_tool_failure_is_reported(self, home: Path) -> None:
        failed = subprocess.CompletedProcess([], 1, "", "boom")
        with (
            patch("fujimoto.links.subprocess.run", return_value=failed),
            pytest.raises(links.LinkError, match="osacompile failed: boom"),
        ):
            links.install_handler("/bin/fujimoto")

    def test_macos_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fujimoto.links.sys.platform", "linux")
        with pytest.raises(links.LinkError, match="macOS-only"):
            links.install_handler("/bin/fujimoto")

    def test_uninstall(self, home: Path) -> None:
        app = home / "Applications" / links.APP_NAME
        app.mkdir(parents=True)
        with patch("fujimoto.links.subprocess.run") as run:
            assert links.uninstall_handler() == app
        assert not app.exists()
        assert run.call_args.args[0][1] == "-u"

    def test_uninstall_when_absent(self, home: Path) -> None:
        assert links.uninstall_handler() is None


class TestExecutable:
    def test_prefers_the_running_fujimoto(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = tmp_path / "fujimoto"
        exe.write_text("")
        monkeypatch.setattr("sys.argv", [str(exe)])
        assert links._executable() == str(exe)

    def test_falls_back_to_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["python"])
        with patch("fujimoto.links.shutil.which", return_value="/opt/fujimoto"):
            assert links._executable() == "/opt/fujimoto"

    def test_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["python"])
        with (
            patch("fujimoto.links.shutil.which", return_value=None),
            pytest.raises(links.LinkError),
        ):
            links._executable()


class TestCommands:
    @pytest.fixture(autouse=True)
    def _env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        self.cwd = tmp_path / "wt"
        self.cwd.mkdir()
        # The session's directory counts as a git checkout; the outside-a-repo
        # cases are in test_resume_checkout.py.
        monkeypatch.setattr("fujimoto.cli._session_checkout", lambda session: self.cwd)
        log = tmp_path / "claude" / "projects" / "-wt" / f"{SID}.jsonl"
        log.parent.mkdir(parents=True)
        entries = [
            {
                "type": "user",
                "cwd": str(self.cwd),
                "timestamp": "2026-11-30T10:00:00Z",
                "message": {"content": "hello"},
            },
            {"type": "custom-title", "customTitle": "fix [the] bug"},
        ]
        log.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    def _main(self, monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
        monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
        code = 0
        try:
            main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        out, err = capsys.readouterr()
        return code, out, err

    def test_open_runs_resume_in_a_new_window(self, monkeypatch, capsys) -> None:
        with (
            patch("fujimoto.cli.open_terminal") as term,
            patch("fujimoto.cli.time.sleep") as sleep,
        ):
            code, out, _ = self._main(
                monkeypatch, capsys, "open", f"fujimoto://session/{SID}"
            )
        assert code == 0
        directory, command = term.call_args.args
        assert directory == self.cwd
        assert command[1:] == ["resume", SID]
        assert SID in out
        # From the handler: wait so the link page can close its tab first.
        sleep.assert_called_once_with(links.HANDOFF_DELAY_S)

    def test_open_by_id_does_not_wait(self, monkeypatch, capsys) -> None:
        with (
            patch("fujimoto.cli.open_terminal"),
            patch("fujimoto.cli.time.sleep") as sleep,
        ):
            code, _, _ = self._main(monkeypatch, capsys, "open", SID)
        assert code == 0
        sleep.assert_not_called()

    def test_open_rejects_a_prefix(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.open_terminal") as term:
            code, _, err = self._main(monkeypatch, capsys, "open", SID[:8])
        assert code == 1
        assert "not a fujimoto session link" in err
        term.assert_not_called()

    def test_open_missing_session(self, monkeypatch, capsys) -> None:
        other = "11111111-2222-3333-4444-555555555555"
        with patch("fujimoto.cli.open_terminal") as term:
            code, _, err = self._main(monkeypatch, capsys, "open", other)
        assert code == 1
        assert f"no session {other}" in err
        term.assert_not_called()

    def test_open_deleted_directory(self, monkeypatch, capsys) -> None:
        self.cwd.rmdir()
        code, _, err = self._main(monkeypatch, capsys, "open", SID)
        assert code == 1
        assert "no longer exists" in err

    def test_open_terminal_failure(self, monkeypatch, capsys) -> None:
        with patch("fujimoto.cli.open_terminal", side_effect=OSError("no iTerm")):
            code, _, err = self._main(monkeypatch, capsys, "open", SID)
        assert code == 1
        assert "could not open a terminal: no iTerm" in err

    def test_link_url(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(monkeypatch, capsys, "link", "url", SID[:8])
        assert code == 0
        assert out.strip() == links.session_url(SID)

    def test_link_url_markdown_uses_the_title(self, monkeypatch, capsys) -> None:
        code, out, _ = self._main(
            monkeypatch, capsys, "link", "url", SID[:8], "--markdown"
        )
        assert code == 0
        assert out.strip() == rf"[fix \[the\] bug]({links.session_url(SID)})"

    def test_link_url_unknown(self, monkeypatch, capsys) -> None:
        code, _, err = self._main(monkeypatch, capsys, "link", "url", "nope")
        assert code == 1
        assert "no session log found" in err

    def test_link_install(self, tmp_path, monkeypatch, capsys) -> None:
        app = tmp_path / "Fujimoto Link.app"
        with patch("fujimoto.cli.links.install_handler", return_value=app):
            code, out, _ = self._main(monkeypatch, capsys, "link", "install")
        assert code == 0
        assert str(app) in out

    def test_link_install_failure(self, monkeypatch, capsys) -> None:
        with patch(
            "fujimoto.cli.links.install_handler",
            side_effect=links.LinkError("macOS-only"),
        ):
            code, _, err = self._main(monkeypatch, capsys, "link", "install")
        assert code == 1
        assert "macOS-only" in err

    @pytest.mark.parametrize(
        ("result", "expected"),
        [(Path("/A/Fujimoto Link.app"), "Removed /A"), (None, "No link handler")],
    )
    def test_link_uninstall(self, monkeypatch, capsys, result, expected) -> None:
        with patch("fujimoto.cli.links.uninstall_handler", return_value=result):
            code, out, _ = self._main(monkeypatch, capsys, "link", "uninstall")
        assert code == 0
        assert expected in out

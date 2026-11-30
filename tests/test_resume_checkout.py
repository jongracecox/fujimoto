"""`fujimoto resume SESSION` and `fujimoto open` from outside a git repo."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from fujimoto import session_query
from fujimoto.cli import main
from fujimoto.git import GitError

SID = "0b8e5a52-3c1d-4e7f-9a20-6d4c1b2e8f90"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A transcript whose directory is outside any repo (a scratch chat)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    project = tmp_path / "proj"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    log = tmp_path / "claude" / "projects" / "-scratch" / f"{SID}.jsonl"
    log.parent.mkdir(parents=True)
    entry = {
        "type": "user",
        "cwd": str(scratch),
        "timestamp": "2026-11-30T10:00:00Z",
        "message": {"content": "hello"},
    }
    log.write_text(json.dumps(entry) + "\n")
    monkeypatch.chdir(elsewhere)
    return {"scratch": scratch, "project": project, "elsewhere": elsewhere}


def _repos(*roots: Path):
    """`get_repo_root` that only succeeds inside `roots`."""

    def get_repo_root(cwd: Path | str | None = None) -> Path:
        here = Path(cwd if cwd is not None else os.getcwd()).resolve()
        for root in roots:
            if here == root.resolve() or root.resolve() in here.parents:
                return root
        raise GitError("not a git repository")

    return get_repo_root


def _locate(project_root: Path | None):
    location = session_query.Location(
        "proj" if project_root else None, project_root, None
    )
    return patch.object(session_query.Locator, "locate", return_value=location)


def _main(monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
    code = 0
    try:
        main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    out, err = capsys.readouterr()
    return code, out, err


class _Stop(Exception):
    """Raised by the patched prerequisite check to end `main` there."""


def _run_resume(monkeypatch, capsys) -> tuple[int, str, str, list[Path]]:
    """Run `fujimoto resume SID`; record the cwd the prerequisite check sees."""
    seen: list[Path] = []

    def check() -> list[str]:
        seen.append(Path.cwd())
        raise _Stop

    with patch("fujimoto.cli._check_prerequisites", side_effect=check):
        try:
            code, out, err = _main(monkeypatch, capsys, "resume", SID)
        except _Stop:
            code, out, err = 0, "", ""
    return code, out, err, seen


def test_resume_outside_a_repo_moves_into_the_project(env, monkeypatch, capsys):
    with (
        patch("fujimoto.cli.get_repo_root", side_effect=_repos(env["project"])),
        _locate(env["project"]),
    ):
        code, _, _, seen = _run_resume(monkeypatch, capsys)
    assert code == 0
    assert seen == [env["project"].resolve()]


def test_resume_inside_a_repo_stays_put(env, monkeypatch, capsys):
    with patch(
        "fujimoto.cli.get_repo_root",
        side_effect=_repos(env["elsewhere"], env["project"]),
    ):
        _, _, _, seen = _run_resume(monkeypatch, capsys)
    assert seen == [env["elsewhere"].resolve()]


def test_resume_prefers_the_sessions_own_checkout(env, monkeypatch, capsys):
    with patch("fujimoto.cli.get_repo_root", side_effect=_repos(env["scratch"])):
        _, _, _, seen = _run_resume(monkeypatch, capsys)
    assert seen == [env["scratch"].resolve()]


def test_resume_outside_any_project_explains(env, monkeypatch, capsys):
    with (
        patch("fujimoto.cli.get_repo_root", side_effect=_repos()),
        _locate(None),
    ):
        code, _, err, seen = _run_resume(monkeypatch, capsys)
    assert code == 1
    assert seen == []
    assert "outside any git project" in err
    assert f"fujimoto resume {SID} --detach" in err


def test_resume_unknown_session_outside_a_repo(env, monkeypatch, capsys):
    with patch("fujimoto.cli.get_repo_root", side_effect=_repos()):
        code, _, err = _main(
            monkeypatch, capsys, "resume", "11111111-2222-3333-4444-555555555555"
        )
    assert code == 1
    assert "no session log found" in err


def test_open_outside_any_project_fails_before_opening(env, monkeypatch, capsys):
    with (
        patch("fujimoto.cli.get_repo_root", side_effect=_repos()),
        _locate(None),
        patch("fujimoto.cli.open_terminal") as term,
    ):
        code, _, err = _main(monkeypatch, capsys, "open", SID)
    assert code == 1
    assert "outside any git project" in err
    term.assert_not_called()


def test_open_scratch_chat_runs_plain_resume(env, monkeypatch, capsys):
    with (
        patch("fujimoto.cli.get_repo_root", side_effect=_repos(env["project"])),
        _locate(env["project"]),
        patch("fujimoto.cli.open_terminal") as term,
    ):
        code, _, _ = _main(monkeypatch, capsys, "open", SID)
    assert code == 0
    directory, command = term.call_args.args
    assert directory == env["scratch"]
    assert command[1:] == ["resume", SID]


def test_moving_fujimoto_never_moves_the_session(env, monkeypatch, capsys):
    """fujimoto's cwd moves to the project; the session still runs where it ran."""
    from fujimoto.cli import _enter_session_checkout, _prepare_resume

    args = argparse.Namespace(
        session=SID, fork=False, detach=False, prompt=None, parent=None, wait=0
    )
    with (
        patch("fujimoto.cli.get_repo_root", side_effect=_repos(env["project"])),
        _locate(env["project"]),
        patch("fujimoto.session_query.live.list_live_sessions", return_value=[]),
        patch("fujimoto.session_query.list_session_paths", return_value={}),
        patch("fujimoto.cli._start_launch") as launch,
    ):
        _enter_session_checkout(SID)
        target = _prepare_resume(args, None)
    assert Path.cwd() == env["project"].resolve()
    assert target is not None
    assert target.working_dir == env["scratch"]
    assert target.resume_session_id == SID
    launch.assert_not_called()  # attached: the launch loop starts it from `target`

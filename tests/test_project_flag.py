"""`--project NAME|PATH` on `fujimoto`, `new`, `chat` and `config`, from anywhere."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fujimoto import session_query
from fujimoto.cli import SessionApp, main
from fujimoto.config import read_session_meta


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        # No hooks: a global hook shim (e.g. prek) would reject these commits.
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "f").write_text("x")
    _git(path, "add", "f")
    _git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture(autouse=True)
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated state, no tmux, and a cwd outside any repo."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("FUJIMOTO_GIT_ROOT", str(tmp_path / "git"))
    monkeypatch.delenv("FUJIMOTO_WORKTREE_ROOT", raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with (
        patch("fujimoto.cli.session_exists", return_value=False),
        patch("fujimoto.cli.list_all_sessions", return_value=[]),
        patch("fujimoto.cli.headless.should_use_headless", return_value=False),
        patch("fujimoto.cli.take_pending_action", return_value=None),
        patch("fujimoto.cli.set_terminal_title"),
        patch("fujimoto.cli.launch_claude_in_tmux") as mock_launch,
    ):
        yield mock_launch


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _repo(tmp_path / "git" / "proj")


def _main(monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.argv", ["fujimoto", *argv])
    code = 0
    try:
        main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    out, err = capsys.readouterr()
    return code, out, err


def _attached(monkeypatch, capsys, *argv: str) -> tuple[int, list[Path]]:
    """Run an attached command; return the cwd the home screen then opens in."""
    home_cwds: list[Path] = []
    idle = SessionApp.__new__(SessionApp)
    idle._launch_target = None

    def app(**_: object) -> SessionApp:
        home_cwds.append(Path.cwd())
        return idle

    with (
        patch("fujimoto.cli.SessionApp", side_effect=app),
        patch.object(idle, "run"),
    ):
        code, _, _ = _main(monkeypatch, capsys, *argv)
    return code, home_cwds


@pytest.mark.parametrize("form", ["name", "path", "subdirectory", "relative"])
def test_new_from_outside_a_repo(form, repo, launch, monkeypatch, capsys) -> None:
    (repo / "sub").mkdir()
    value = {
        "name": "proj",
        "path": str(repo),
        "subdirectory": str(repo / "sub"),
        "relative": "../git/proj",
    }[form]
    code, out, err = _main(
        monkeypatch, capsys, "new", "Fix it", "--project", value, "--detach"
    )
    assert code == 0, err
    result = json.loads(out)
    worktree = Path(result["working_dir"])
    assert worktree.is_dir()
    assert worktree.parent.resolve() == (repo / ".fujimoto" / "worktrees").resolve()
    assert result["tmux_session"] == f"proj/{worktree.name}"
    assert Path(read_session_meta(worktree)["source_root"]).samefile(repo)
    assert launch.call_args.args[1] == worktree


def test_new_project_beats_the_current_repo(
    repo, tmp_path, monkeypatch, capsys
) -> None:
    here = _repo(tmp_path / "git" / "here")
    monkeypatch.chdir(here)
    code, out, _ = _main(
        monkeypatch, capsys, "new", "x", "--project", "proj", "--detach"
    )
    assert code == 0
    assert json.loads(out)["tmux_session"].startswith("proj/")
    assert not (here / ".fujimoto").exists()
    assert Path.cwd() == here.resolve()


def test_new_current_is_the_branch_at_the_path(
    repo, tmp_path, monkeypatch, capsys
) -> None:
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree))
    argv = ("new", "x", "--current", "--detach", "--project", str(worktree))
    code, out, _ = _main(monkeypatch, capsys, *argv)
    assert code == 0
    result = json.loads(out)
    assert result["tmux_session"].startswith("proj/")
    assert read_session_meta(Path(result["working_dir"]))["base_branch"] == "feature"


@pytest.mark.parametrize("command", [("new", "x"), ("chat", "x")])
def test_attached_outside_a_repo_moves_into_the_project(
    command, repo, launch, monkeypatch, capsys
) -> None:
    # A relative path: it no longer resolves after the move.
    code, home = _attached(
        monkeypatch, capsys, *command, "--project", "../git/proj/.git/.."
    )
    assert code == 0
    assert home == [repo.resolve()]
    assert launch.call_args.args[0] == "proj"
    assert launch.call_args.kwargs["attach"] is True


@pytest.mark.parametrize("command", [("new", "x"), ("chat", "x")])
def test_attached_inside_a_repo_stays_put(
    command, repo, launch, tmp_path, monkeypatch, capsys
) -> None:
    here = _repo(tmp_path / "git" / "here")
    monkeypatch.chdir(here)
    code, home = _attached(monkeypatch, capsys, *command, "--project", "proj")
    assert code == 0
    assert home == [here.resolve()]
    assert launch.call_args.args[0] == "proj"


@pytest.mark.parametrize("command", [("new", "x", "--detach"), ("chat", "x")])
def test_unknown_project(command, launch, monkeypatch, capsys) -> None:
    code, out, err = _main(monkeypatch, capsys, *command, "--project", "nope")
    assert code == 1
    assert out == ""
    assert "unknown project 'nope'" in err
    launch.assert_not_called()


def test_project_that_is_not_a_repo(tmp_path, launch, monkeypatch, capsys) -> None:
    plain = tmp_path / "git" / "plain"
    plain.mkdir(parents=True)
    code, _, err = _main(
        monkeypatch, capsys, "new", "x", "--detach", "--project", "plain"
    )
    assert code == 1
    assert "is not inside a git repository" in err
    launch.assert_not_called()


def test_new_outside_a_repo_without_project_points_at_the_flag(
    launch, monkeypatch, capsys
) -> None:
    code, _, err = _main(monkeypatch, capsys, "new", "x", "--detach")
    assert code == 1
    assert "Not inside a git repository" in err
    assert "--project" in err
    launch.assert_not_called()


def test_new_help_documents_project(monkeypatch, capsys) -> None:
    code, out, _ = _main(monkeypatch, capsys, "help", "new")
    assert code == 0
    assert "--project NAME|PATH" in out


def test_resolve_project_path_prefers_a_directory(repo, tmp_path, monkeypatch) -> None:
    assert session_query.resolve_project_path("proj") == repo
    local = tmp_path / "elsewhere" / "proj"
    local.mkdir()
    assert session_query.resolve_project_path("proj").resolve() == local.resolve()


class TestConfig:
    """`--local`/`--global` say which file, `--project` says which repo."""

    @pytest.mark.parametrize("form", ["name", "subdirectory", "relative"])
    def test_set_get_unset_another_repo(self, form, repo, monkeypatch, capsys) -> None:
        (repo / "sub").mkdir()
        value = {
            "name": "proj",
            "subdirectory": str(repo / "sub"),
            "relative": "../git/proj",
        }[form]
        where = ("--local", "--project", value)
        code, _, err = _main(
            monkeypatch, capsys, "config", "set", "model", "opus", *where
        )
        assert (code, err) == (0, "")
        assert (repo / ".fujimoto.yaml").read_text().strip() == "model: opus"
        code, out, _ = _main(monkeypatch, capsys, "config", "get", "model", *where)
        assert (code, out.strip()) == (0, "opus")
        code, _, _ = _main(monkeypatch, capsys, "config", "unset", "model", *where)
        assert code == 0
        assert "opus" not in (repo / ".fujimoto.yaml").read_text()

    def test_worktree_path_means_the_main_clone(
        self, repo, tmp_path, monkeypatch, capsys
    ) -> None:
        worktree = tmp_path / "wt"
        _git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree))
        argv = ("set", "model", "opus", "--local", "--project", str(worktree))
        assert _main(monkeypatch, capsys, "config", *argv)[0] == 0
        assert (repo / ".fujimoto.yaml").exists()
        assert not (worktree / ".fujimoto.yaml").exists()

    def test_named_repo_beats_the_current_one(
        self, repo, tmp_path, monkeypatch, capsys
    ) -> None:
        here = _repo(tmp_path / "git" / "here")
        (here / ".fujimoto.yaml").write_text("model: sonnet\n")
        (repo / ".fujimoto.yaml").write_text("model: opus\n")
        monkeypatch.chdir(here)
        argv = ("config", "get", "model", "--project", "proj")
        assert _main(monkeypatch, capsys, *argv)[1].strip() == "opus"

    @pytest.mark.parametrize(
        "argv",
        [
            ("config", "--project", "proj", "--json"),
            ("config", "list", "--project", "proj", "--json"),
            ("config", "--project", "proj", "list", "--json"),
        ],
    )
    def test_list(self, argv, repo, monkeypatch, capsys) -> None:
        code, out, _ = _main(monkeypatch, capsys, *argv)
        assert code == 0
        path = json.loads(out)["files"]["project"]["path"]
        assert Path(path) == repo.resolve() / ".fujimoto.yaml"

    def test_unknown_repo(self, monkeypatch, capsys) -> None:
        code, out, err = _main(monkeypatch, capsys, "config", "--project", "nope")
        assert (code, out) == (1, "")
        assert "unknown project 'nope'" in err

    def test_naming_a_repo_does_not_imply_a_scope(
        self, repo, monkeypatch, capsys
    ) -> None:
        argv = ("config", "set", "model", "opus", "--project", "proj")
        code, _, err = _main(monkeypatch, capsys, *argv)
        assert code == 2
        assert "--local --global is required" in err
        assert not (repo / ".fujimoto.yaml").exists()

    def test_global_scope_takes_no_repo(self, repo, monkeypatch, capsys) -> None:
        argv = ("config", "set", "model", "opus", "--global", "--project", "proj")
        code, _, err = _main(monkeypatch, capsys, *argv)
        assert code == 2
        assert "can't be used with --global" in err

    @pytest.mark.parametrize(
        "argv",
        [
            ("set", "model", "opus", "--project"),
            ("set", "claude_args", "--project", "--", "--verbose"),
            ("set", "--project", "model", "opus"),
            ("unset", "model", "--project"),
            ("get", "model", "--project"),
            ("list", "--project"),
        ],
    )
    def test_project_always_needs_a_name(self, argv, repo, monkeypatch, capsys) -> None:
        monkeypatch.chdir(repo)
        assert _main(monkeypatch, capsys, "config", *argv)[0] == 2
        assert not (repo / ".fujimoto.yaml").exists()


class TestBareFujimoto:
    """`fujimoto --project` is running `fujimoto` in that project."""

    @pytest.mark.parametrize("value", ["proj", "../git/proj"])
    @pytest.mark.parametrize("inside_a_repo", [False, True])
    def test_home_screen_opens_in_the_project(
        self, value, inside_a_repo, repo, launch, tmp_path, monkeypatch, capsys
    ) -> None:
        if inside_a_repo:
            _git(tmp_path / "elsewhere", "init", "-q", "-b", "main")
        code, home = _attached(monkeypatch, capsys, "--project", value)
        assert code == 0
        assert home == [repo.resolve()]
        launch.assert_not_called()

    def test_create_config_goes_to_the_main_clone(
        self, repo, tmp_path, monkeypatch, capsys
    ) -> None:
        worktree = tmp_path / "wt"
        _git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree))
        argv = ("--create-config", "--project", str(worktree))
        code, out, _ = _main(monkeypatch, capsys, *argv)
        assert code == 0
        assert str(repo.resolve() / ".fujimoto.yaml") in out
        assert (repo / ".fujimoto.yaml").exists()
        assert not (worktree / ".fujimoto.yaml").exists()
        # A second run refuses to overwrite it, as without --project.
        assert _main(monkeypatch, capsys, *argv)[0] == 1

    def test_create_config_inside_a_worktree_goes_to_the_main_clone(
        self, repo, tmp_path, monkeypatch, capsys
    ) -> None:
        worktree = tmp_path / "wt"
        _git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree))
        monkeypatch.chdir(worktree)
        assert _main(monkeypatch, capsys, "--create-config")[0] == 0
        assert (repo / ".fujimoto.yaml").exists()
        assert not (worktree / ".fujimoto.yaml").exists()

    @pytest.mark.parametrize("extra", [(), ("--create-config",)])
    def test_unknown_project(self, extra, monkeypatch, capsys) -> None:
        code, _, err = _main(monkeypatch, capsys, "--project", "nope", *extra)
        assert code == 1
        assert "unknown project 'nope'" in err

    @pytest.mark.parametrize("command", [("new", "x"), ("list",), ("log", "abc")])
    def test_before_a_command_is_an_error(
        self, command, repo, launch, monkeypatch, capsys
    ) -> None:
        """It would otherwise be ignored, and act on the wrong repo."""
        code, _, err = _main(monkeypatch, capsys, "--project", "proj", *command)
        assert code == 2
        assert "put --project after the command" in err
        launch.assert_not_called()

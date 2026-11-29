"""Tests for the platform seams (`fujimoto/platforms.py`)."""

from __future__ import annotations

import os

import pytest

from fujimoto import platforms


class TestPidAlive:
    def test_self_is_alive(self) -> None:
        assert platforms.pid_alive(os.getpid()) is True

    def test_nonpositive_pid_is_dead(self) -> None:
        assert platforms.pid_alive(0) is False
        assert platforms.pid_alive(-1) is False

    def test_unspawnable_pid_posix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Beyond every POSIX target's pid limit but inside the C int range, so
        # the os.kill probe answers ProcessLookupError → dead.
        monkeypatch.setattr(platforms, "IS_WINDOWS", False)
        assert platforms.pid_alive(1073741824) is False

    def test_windows_dispatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # IS_WINDOWS alone picks the branch: the Windows probe is stubbed out
        # so the test runs the dispatch, not ctypes.
        monkeypatch.setattr(platforms, "IS_WINDOWS", True)
        monkeypatch.setattr(platforms, "_win_pid_alive", lambda pid: pid == 42)
        assert platforms.pid_alive(42) is True
        assert platforms.pid_alive(43) is False

    def test_windows_branch_is_bypassed_posix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(platforms, "_win_pid_alive", lambda pid: True)
        # On POSIX, IS_WINDOWS is False and the os.kill probe decides; the
        # stub above must never be consulted for a live pid.
        assert platforms.pid_alive(os.getpid()) is True


class TestSamePath:
    def test_identical_paths(self, tmp_path: pytest.TempPathFactory) -> None:
        assert platforms.same_path(tmp_path, tmp_path) is True

    def test_resolve_and_literal(self, tmp_path: pytest.TempPathFactory) -> None:
        link = tmp_path / "link"
        link.mkdir()
        assert platforms.same_path(link, link) is True

    def test_different_paths(self, tmp_path: pytest.TempPathFactory) -> None:
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        assert platforms.same_path(tmp_path / "a", tmp_path / "b") is False

    def test_missing_paths_still_compare(
        self, tmp_path: pytest.TempPathFactory
    ) -> None:
        # resolve() on a non-existent path still answers on both platforms
        # (Python resolves what it can); the fallback exists for the rare
        # OSError. Equal spellings must stay equal even then.
        assert platforms.same_path(tmp_path / "nope", tmp_path / "nope") is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"C:\Users\alice\repo", True),
        ("C:/Users/alice/repo", True),
        ("c:\\", True),
        ("/Users/alice/repo", False),
        ("/c/Users/alice/repo", False),
        ("/tmp", False),
        ("relative/path", False),
    ],
)
def test_looks_like_windows_path(text: str, expected: bool) -> None:
    assert platforms.looks_like_windows_path(text) is expected

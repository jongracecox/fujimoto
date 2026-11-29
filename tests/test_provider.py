"""Tests for the Ollama provider (`fujimoto/provider.py`)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from fujimoto import provider
from fujimoto.git import GitError


@dataclass
class FakeGlobal:
    model: str | None = None
    ollama_enabled: bool = True
    ollama_model: str | None = None


@dataclass
class FakeProj:
    model: str | None = None
    claude_args: list[str] | None = None


class TestEnabled:
    def test_reads_the_global_flag(self) -> None:
        with patch(
            "fujimoto.global_config.load_global_config", return_value=FakeGlobal()
        ):
            assert provider.enabled() is True

    def test_off_by_default(self) -> None:
        with patch(
            "fujimoto.global_config.load_global_config",
            return_value=FakeGlobal(ollama_enabled=False),
        ):
            assert provider.enabled() is False

    def test_config_error_never_enables(self) -> None:
        class Broken:
            def __getattr__(self, name: str) -> object:  # sentinel
                raise RuntimeError("boom")

        with patch("fujimoto.global_config.load_global_config", return_value=Broken()):
            assert provider.enabled() is False


class TestDetect:
    def test_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider.shutil, "which", lambda name: None)
        assert provider.detect(refresh=True) == (False, False)

    def test_installed_and_answering(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider.shutil, "which", lambda name: "/usr/bin/ollama")
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "ollama version is 1.0.0", "")

        monkeypatch.setattr(provider.subprocess, "run", run)
        assert provider.detect(refresh=True) == (True, True)
        assert calls == [["ollama", "--version"]]

    def test_installed_but_not_answering(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider.shutil, "which", lambda name: "/usr/bin/ollama")
        monkeypatch.setattr(
            provider.subprocess,
            "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "broken"),
        )
        assert provider.detect(refresh=True) == (True, False)

    def test_probe_failure_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider.shutil, "which", lambda name: "/usr/bin/ollama")

        def run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 5)

        monkeypatch.setattr(provider.subprocess, "run", run)
        assert provider.detect(refresh=True) == (True, False)

    def test_result_caches_within_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider.shutil, "which", lambda name: None)
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            raise AssertionError("a cached probe must not run a subprocess")

        monkeypatch.setattr(provider.subprocess, "run", run)
        assert provider.detect(refresh=True) == (False, False)
        assert provider.detect() == (False, False)  # answered from cache
        assert calls == []


class TestAvailableModels:
    def test_parses_ollama_ls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (True, True))
        stdout = (
            "NAME                       ID              SIZE     MODIFIED\n"
            "glm-5.3-flash:cloud   abc123    1.2 GB   2 days ago\n"
            "qwen3:30b                  def456    18 GB    3 hours ago\n"
        )

        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        monkeypatch.setattr(provider.subprocess, "run", run)
        assert provider.available_models() == ["glm-5.3-flash:cloud", "qwen3:30b"]

    def test_failure_is_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (True, True))
        monkeypatch.setattr(
            provider.subprocess,
            "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "kaput"),
        )
        assert provider.available_models() == []

    def test_ollama_absent_is_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (False, False))
        assert provider.available_models() == []


class TestLaunchModel:
    def test_project_model_wins(self, tmp_path: Path) -> None:
        def fake_root(cwd=None):
            return tmp_path / "repo"

        def fake_proj(root):
            return FakeProj(model="glm-5.3-flash:cloud")

        with (
            patch("fujimoto.git.get_main_worktree_root", fake_root),
            patch("fujimoto.project_config.load_project_config", fake_proj),
        ):
            assert provider.launch_model(tmp_path) == "glm-5.3-flash:cloud"

    def test_configured_ollama_model(self) -> None:
        with patch(
            "fujimoto.global_config.load_global_config",
            return_value=FakeGlobal(ollama_model="qwen3:30b"),
        ):
            assert provider.launch_model(None) == "qwen3:30b"

    def test_first_listed_model_when_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(provider, "available_models", lambda: ["a:1b", "b:7b"])
        with patch(
            "fujimoto.global_config.load_global_config",
            return_value=FakeGlobal(ollama_model=None),
        ):
            assert provider.launch_model(None) == "a:1b"

    def test_nothing_found_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "available_models", lambda: [])
        with patch(
            "fujimoto.global_config.load_global_config",
            return_value=FakeGlobal(ollama_model=None),
        ):
            assert provider.launch_model(None) is None

    def test_project_error_falls_through(self, tmp_path: Path) -> None:
        def fake_root(cwd=None):
            raise GitError("not a repo")

        with (
            patch("fujimoto.git.get_main_worktree_root", fake_root),
            patch(
                "fujimoto.global_config.load_global_config",
                return_value=FakeGlobal(ollama_model="qwen3:30b"),
            ),
        ):
            assert provider.launch_model(tmp_path) == "qwen3:30b"


class TestCommandPrefix:
    def test_with_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (True, True))
        monkeypatch.setattr(
            provider, "launch_model", lambda wd=None: "glm-5.3-flash:cloud"
        )
        assert provider.command_prefix() == (
            "ollama",
            "launch",
            "claude",
            "--model",
            "glm-5.3-flash:cloud",
            "--",
        )

    def test_without_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (True, True))
        monkeypatch.setattr(provider, "launch_model", lambda wd=None: None)
        assert provider.command_prefix() == ("ollama", "launch", "claude", "--")

    def test_no_probe_no_model_lookup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(provider, "detect", lambda **kw: (True, False))
        monkeypatch.setattr(
            provider,
            "launch_model",
            lambda wd=None: (_ for _ in ()).throw(AssertionError("must not be called")),
        )
        assert provider.command_prefix() == ("ollama", "launch", "claude", "--")

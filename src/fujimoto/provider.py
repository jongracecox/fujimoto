"""Ollama-backed sessions: run claude through `ollama launch claude`.

Off by default; a user opts in with
`fujimoto config set --global ollama_enabled true`. When enabled, a
launch command becomes:

    ollama launch claude [--model <name>] -- <claude cli args>

so the session is still wholly Claude Code — everything fujimoto passes
today (prompt, `--session-id`, `--resume`, hooks) goes through the wrapper's
`--` untouched. Auto-detection is advisory only: whether `ollama` is on PATH
and answering, and which model to run, is discovered but never auto-enabled,
and a failed probe never blocks a launch — the session itself surfaces
whatever ollama reports.

The model a default-model launch uses comes, in order: the project's
`.fujimoto.yaml` `model`, the global `ollama_model`, then the first model
`ollama ls` lists (runtime-only — never persisted, like every other
default-model choice). Claude-side `--model` flags in a session's own launch
options still pass through to claude and win there.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from fujimoto import debug

# `detect` result stays valid this long; the probe runs a subprocess.
_DETECT_TTL = 5.0
_PROBE_TIMEOUT = 5.0
_LS_TIMEOUT = _PROBE_TIMEOUT

_detect_cache: tuple[float, bool, bool] | None = None


def enabled() -> bool:
    """Whether launches wrap claude with ollama (`ollama_enabled`)."""
    from fujimoto.global_config import load_global_config

    try:
        return bool(load_global_config().ollama_enabled)
    except Exception:  # noqa: BLE001 - a config error must never block a launch
        debug.log("provider.enabled", error="config-unreadable")
        return False


def detect(*, refresh: bool = False) -> tuple[bool, bool]:
    """`(found, answering)`: ollama on PATH, and `ollama --version` working.

    Memoized per process for `_DETECT_TTL`; failures answer `(False, False)`
    — this probe is informational, not a gate.
    """
    global _detect_cache
    if not refresh and _detect_cache is not None:
        at, found, answering = _detect_cache
        if time.monotonic() - at < _DETECT_TTL:
            debug.log_once(
                "provider-probe",
                "provider.probe",
                cached=True,
                found=found,
                answering=answering,
            )
            return found, answering

    found = shutil.which("ollama") is not None
    answering = False
    if found:
        try:
            result = subprocess.run(
                ["ollama", "--version"],
                capture_output=True,
                text=True,
                timeout=_PROBE_TIMEOUT,
            )
            answering = result.returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            debug.log(
                "provider.probe", found=True, answering=False, error=type(exc).__name__
            )
    _detect_cache = (time.monotonic(), found, answering)
    debug.log_once(
        "provider-probe",
        "provider.probe",
        cached=False,
        found=found,
        answering=answering,
    )
    return found, answering


def available_models() -> list[str]:
    """Model names `ollama ls` lists, or [] when ollama is absent/unavailable."""
    if not detect()[0]:
        return []
    try:
        result = subprocess.run(
            ["ollama", "ls"],
            capture_output=True,
            text=True,
            timeout=_LS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        debug.log("provider.models", error=type(exc).__name__)
        return []
    if result.returncode != 0:
        debug.log("provider.models", exit_code=result.returncode)
        return []
    names = [line.split()[0] for line in result.stdout.splitlines()[1:] if line.strip()]
    debug.log("provider.models", count=len(names))
    return names


def launch_model(working_dir: Path | None = None) -> str | None:
    """The model an ollama-backed launch runs, or None to let ollama choose.

    Order: the project's `.fujimoto.yaml` `model`, the global `ollama_model`,
    then the first model `ollama ls` lists. A malformed config or a missing
    worktree contributes nothing (same tolerance as the launch-options chain).
    """
    from fujimoto.config import ConfigError

    if working_dir is not None:
        try:
            from fujimoto.git import GitError, get_main_worktree_root
            from fujimoto.project_config import load_project_config

            project_model = load_project_config(
                get_main_worktree_root(working_dir)
            ).model
        except (GitError, ConfigError, OSError):
            project_model = None
        if project_model:
            debug.log(
                "provider.model_detected",
                source="project",
                model=debug.rv(project_model),
            )
            return project_model
    try:
        from fujimoto.global_config import load_global_config

        configured = load_global_config().ollama_model
    except Exception:  # noqa: BLE001 - a config error must never block a launch
        configured = None
    if configured:
        debug.log(
            "provider.model_detected", source="configured", model=debug.rv(configured)
        )
        return configured
    models = available_models()
    if models:
        debug.log(
            "provider.model_detected", source="ollama-ls", model=debug.rv(models[0])
        )
        return models[0]
    debug.log("provider.model_detected", source="none", model="none")
    return None


def command_prefix(working_dir: Path | None = None) -> tuple[str, ...]:
    """`ollama launch claude [--model M] --` when ollama launches are enabled.

    Always non-empty for symmetry with call sites; callers decide by
    `enabled()` whether the prefix or a bare `claude` heads the command.
    """
    _, answering = detect()
    model = launch_model(working_dir) if answering else None
    parts = ["ollama", "launch", "claude"]
    if model:
        parts += ["--model", model]
    parts.append("--")
    return tuple(parts)

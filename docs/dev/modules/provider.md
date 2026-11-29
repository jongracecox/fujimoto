# `provider.py`

**`provider.py`** — Ollama-backed sessions: run claude through
`ollama launch claude [--model M] -- <claude cli args>`. Off unless the user
opted in (`fujimoto config set --global ollama_enabled true`); detection is
strictly advisory and never auto-enables:

- `enabled()` — the global `ollama_enabled` flag; a bad config reads as
  False (a config error must never block a launch).
- `detect()` — `(found, answering)`: `ollama` on PATH, and `ollama
  --version` returning 0. Memoized per process for 5s; informational only —
  a failed probe never blocks a launch, the session surfaces ollama's own
  error instead.
- `available_models()` — names from `ollama ls` (first column, header
  dropped), `[]` on any failure.
- `launch_model(working_dir)` — the model an ollama-backed launch runs:
  project `.fujimoto.yaml` `model` → global `ollama_model` → first `ollama
  ls` model → None (ollama picks). Never persisted — the rule every
  default-model choice follows. `launch_options.with_default_model` logs
  this as `launch_options.model` with `source="ollama"` and adds **no**
  claude-side `--model` (an Anthropic name there is wrong under the
  wrapper); a session's own explicit `--model` still passes through to
  claude after the wrapper's `--`.
- `command_prefix(working_dir)` — `("ollama", "launch", "claude",
  "--model", M, "--")`; called by `_start_launch` and the background-PR
  command (`cli.py`) when `enabled()`, and threaded through
  `launch_claude_in_tmux` → `create_session` → `build_claude_command`
  (`tmux.py`), whose `command_prefix` parameter replaces the leading
  `claude` (empty → byte-identical plain-launch behaviour).

Config keys: `ollama_enabled` (global only) and `ollama_model` (global
only) — see `config_command.KEYS`. Debug events: `provider.probe`,
`provider.models`, `provider.model_detected`.

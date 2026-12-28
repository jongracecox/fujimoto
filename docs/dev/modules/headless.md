# `headless.py`

**`headless.py`** — Headless background sessions (Windows without tmux, or a
tmux-less box): claude runs `-p --output-format stream-json --input-format
stream-json --verbose` under a detached **supervisor**
(`python -m fujimoto.headless supervise <name>`, spawned by `launch()`); the
attach view is `fujimoto connect`. An interactive claude TUI cannot
detach/reattach without a pty multiplexer; pipes can.

- Files per session under `~/.fujimoto/headless/<dir>/` (`dir_name` folds
  `/` → `_` in a tmux-style name): `launch.json` (argv/cwd/session id/
  first prompt — written once), `stream.jsonl` (every stream event,
  verbatim), `status.json` (`{state, exit_code, pid, updated}`; starting →
  running → idle per turn → exited), `control.json` (`{port, token, pid}`)
  only while the supervisor lives.
- `build_headless_argv(...)` — the launch-options-first flag order mirrors
  `build_claude_command`; `--permission-mode` is added from the global
  `headless_permission_mode` (default `acceptEdits`) unless the session's
  options name one (interactive prompts are impossible here — unapproved
  tools are denied by claude). The initial `--prompt` goes over the stream
  (the supervisor sends it), not a positional.
- `supervise(name)` — owns one claude: appends the stream log, tracks
  running/idle state, serves the control channel, and on exit writes the
  exit code and marks the session record `StopKind.STOPPED` when a stop op
  caused it (`PARKED` when the op said `park: true`), `RECOVERED` otherwise.
  The supervisor writes the record after the CLI does, so a park must travel
  in the op: stamping it only in the CLI would be overwritten. A supervisor
  started by a build without `park` ignores it and records `STOPPED`. On Windows, `_adopt_windows_job` puts
  claude in a `KILL_ON_JOB_CLOSE` job, so killing the supervisor cannot
  orphan it.
- Control channel — loopback TCP, newline-delimited JSON, token gated
  (`control.json`): `send_message`, `interrupt`, `stop`, `ping`. One reply
  per request line; the client (`control_request`) holds the socket open
  until the reply lands, so the server handles per line, never waiting for
  EOF.
- `connect(name, *, stdin, stdout)` — tail-renders new stream events only
  (the transcript is `fujimoto log`); typed lines become `send_message`
  ops; `/interrupt`, `/stop`, `/detach` are built in; Ctrl-C detaches.
  Returns how it ended (`detached`/`stopped`/`exited`/`gone`). Detaching
  always leaves the session running.
- `render_event(event)` / `render_new_lines(path, offset)` — pure
  event → display-lines; thinking hidden, tool calls one line with a
  `_tool_hint` peek, a `result` summarises subtype/cost/duration. Unknown
  events render as nothing.
- `should_use_headless()` — the launch-mode gate: `FUJIMOTO_WINDOWS_LAUNCH`
  (`auto`/`headless`/`tmux`); `auto` takes headless only on native win32
  without a **runnable** tmux (`tmux.is_tmux_installed` probes `tmux -V`,
  since a broken MSYS binary on PATH crashes with rc=3221225785 and must
  not block the headless path). macOS/Linux never switch on their own.
- `stop(name, *, park=False)` — through the control port; False when nothing is running.

Session record: `SessionRecord.mode` (`""` = tmux pane, `"headless"`) and
`supervisor_pid`, set by `session_state.set_supervisor` after the launch;
claude transcripts still land in `~/.claude/projects`, so `list`/`log`/
`search` are untouched. Debug events: `headless.launch`,
`headless.supervisor_started`, `headless.supervise`,
`headless.control_server`, `headless.exited`, `headless.launch_mode`.
Tests (`tests/test_headless.py`) drive `supervise` against a **fake
claude** stub script — never real sessions or real data.

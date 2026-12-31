# `mcp_server.py`, `mcp_setup.py` and `mcp_doctor.py`

User-facing docs: `site/outside/desktop-apps.md`, `site/reference/mcp.md`. Why it is
built this way: [design decisions](../design-decisions.md) ("MCP server").

**`mcp_server.py`**: `fujimoto mcp [--key KEY]`, a stdio MCP server built on
the official SDK's `MCPServer` (mcp 2.x; v1's `FastMCP` was renamed). `mcp`
is an optional extra (`fujimoto[mcp]`), imported only inside `build_server`
and `serve`, so the rest of fujimoto never pays for it. `serve` prints the
install command when the extra is missing.

- **Read tools, in-process.** `list_sessions`, `search_sessions`,
  `read_transcript`, `listening_sessions`, `message_status`,
  `follow_message` (`follow.follow`, `wait` capped at `MAX_WAIT`, text or
  JSON; see [follow.md](follow.md)), `server_health`
  (`mcp_doctor.self_checks` with the server's own key and environment) and
  `agent_instructions` (`session_query.agent_instructions()`, the bundled
  guide `fujimoto agent-instructions` prints, so a client without a shell
  can read it; MCP clients read no CLAUDE.md and can't run CLI commands)
  call `session_query` / `broadcast`. The first three take `format: "text" |
  "json"` (default text): text is the CLI's own `format_list` /
  `format_search` / `format_log`, minus their "Next: fujimoto …" CLI hint
  lines (`_text`); JSON is `list_json` / `search_json` / `log_json`. A tool
  returning `str | dict` still gets an output schema from the SDK, with the
  value under `result`. `fields` is validated with `parse_fields` against
  `LIST_FIELDS` / `LOG_FIELDS` (`_fields`), implies JSON, and goes to
  `list_json` / `log_json`, which force the full `session_id` first.
  `list_sessions` also passes `sessions` (refs; the scope is then
  `Scope(all_projects=True)`), `waiting` (`waiting_only`) and `states`
  (`SessionState(name)`, a bad name is a tool error listing the valid ones)
  to `run_list`. `session_id_for` turns an id, prefix, path or running peer
  name into a full id (`find_session_log`, else `run_list(refs=…)`, since the
  peer lookup is private to `session_query`); `read_transcript` and
  `resume_session` use it. The other read tools return `show_json` /
  `status_json`; `listening_sessions` adds `version` (`get_version()` of
  the process serving, so a client can tell a stale server from the
  `fujimoto` on PATH). `read_transcript` with no window (summary, grep, head, tail,
  after, reply_to, index) gets `tail=DEFAULT_TAIL` (40). With `full`, a result
  over `MAX_FULL_CHARS` (100,000, measured on what would be returned) is a tool
  error naming the largest messages, not a silent cut; `index` is exempt, since
  one message was asked for by name. Its text skips `_text`, whose `Next: `
  filter would drop matching lines from inside a message. `wait` is capped at
  `MAX_WAIT` (120s). A tool error is `FujimotoToolError`, turned into the
  SDK's `ToolError` (an `is_error` result) in `build_server`'s `call`.
- **Mutating tools, by subprocess.** `Commands` builds argv and runs
  `sys.executable -m fujimoto … --json` (`__main__.py`) with stdin closed,
  stdout/stderr captured, `SUBPROCESS_TIMEOUT` and `CLAUDE_CODE_SESSION_ID`
  removed from the env. Non-zero exit → `_cli_error`: stderr from the first
  `fujimoto: ` line on, prefixes removed, at most `MAX_ERROR_CHARS` (the last
  line alone can be only "not launched", with the failed init command above
  it); with no such line, the last one. Stderr on success comes back as `notes`
  (e.g. chat's trust hint). The runner is injectable (`run=`) for tests.
  - `start_session` runs `new` with the cwd set to the project root
    (`resolve_scope(project=…).root`), because `new`/`resume` check they run
    inside a repo and Claude Desktop starts servers in `/`. `resume_session`
    resolves the session first and runs in its recorded `cwd` (home if gone,
    so the CLI gives the real error). `start_chat`, `stop_session` and
    messaging run from home. `stop_session(park=true)` adds `--park`.
  - Optional values go as `--flag=value`, so a prompt starting with `-`
    isn't read as a flag. Positionals (title, session, text) that start with
    `-` are refused (`_positional`), since `send`/`stop` accept no `--`.
- **Messaging only with a key.** `send_message` and `broadcast` are
  registered only when `serve` got `--key`. `check_key` normalizes it to a
  literal public key and refuses one that matches a `user` signer. The
  literal goes to `--key=`, so `broadcast.resolve_signing_key` takes the
  literal path: the agent signs, and `ssh-keygen` never opens a private key
  file. `send_message` takes an optional `approval`, passed as
  `--approval=…` so the CLI's limits, signing and single-session target
  apply; an empty one is passed too, so it fails instead of going out as an
  ordinary message. `broadcast` has none: an untargeted approval never
  verifies (see design decisions).
- Tool annotations: read tools `readOnlyHint`; start/resume/send/broadcast
  not read-only, not destructive; `stop_session` `destructiveHint`.
  `INSTRUCTIONS` is the server's guide for the client model, ends by naming
  `agent_instructions` as where the fuller guide lives (worktree setup
  included), and never re-explains what the guide's CLI sections cover:
  the two are kept in step by pointing, not by duplicating
  (see [design decisions](../design-decisions.md)).
- The SDK logs at `WARNING` (stderr), so tool failures don't fill Claude
  Desktop's server log.
- Instrumented as `mcp.serve` (started, messaging / reason), `mcp.tool`
  (tool, ok), `mcp.send` (approval: whether one was given, never its text) and `mcp.cli` (command, rc: int, `timeout` or `oserror`).

**`mcp_setup.py`**: `fujimoto mcp setup [claude-desktop|chatgpt|codex] [--key KEY] [--replace] [--name N] [--json | --config-only]`.
Stdlib + `broadcast` only, so it runs before the extra is installed.
Read-only unless a client is named: `check_setup` returns `Check(name, status ok|warn|fail, detail,
fix[])` for the mcp package, tmux, the key (must be public; a private key
file fails), the private key at rest (`private_key_has_passphrase`: `ssh-keygen
-y -P ''` succeeds only for an unencrypted key; matched on the phrase
"incorrect passphrase", never a bare word, since stderr echoes the path), the
SSH agent holding it (`broadcast._agent_keys`), per-use confirmation (always
a warning: not observable), the signer (missing → the `add-signer … --role
agent` command; `user` role → fail) and broadcast enabled (fail only with a
key). Exit 1 when any check fails.
`--config-only` prints only `client_config` (`{"mcpServers": {"fujimoto":
…}}`) so stdout is always pasteable JSON; when a check fails it prints
nothing there, writes `format_failures` to stderr and exits 1, so an insecure
setup never yields config to paste. `--json` and `--config-only` are
mutually exclusive.

`desktop_entry` builds the `mcpServers.fujimoto` JSON: the `fujimoto` path,
`args` with `--key <literal>`, and `env` with `PATH` (the dirs holding tmux,
git, ssh-keygen and claude) and the current `SSH_AUTH_SOCK`. `_stable_dir`
walks `PATH` itself and skips directories whose own name or parent's name
contains "shim": terminal wrappers such as cmux put per-session shim dirs
first, and those are gone when Claude Desktop starts the server later.
Logged as `mcp.setup` (one `name=status` list).

**`setup CLIENT`** (`install_client_config`, CLI `_install_mcp_client`)
writes `desktop_entry` into `config_path(client)`, and only when
`report.ok`: a failing setup gets `format_failures` on stderr and exit 1,
the same rule as `--config-only`, which with a client prints `client_snippet` in
that client's format (JSON or TOML) instead of writing. Steps:
parse the file (invalid JSON, a non-object, or a non-object `mcpServers` →
`InstallError`, nothing touched; a missing file is created `0600`; a missing
`Claude/` directory is an error), compare the current `fujimoto` entry
(equal → `unchanged`, no backup; one `setup` wrote, per `_is_ours` — a
command named `fujimoto` with `mcp` in its args — is updated in place,
keeping any global flags before `mcp` via `_keep_global_flags`, so adding
`--key` later is just a re-run; anything else → `conflict` with a unified
diff and exit 1 unless `--replace`), `shutil.copy2` to `<name>.bak-<stamp>`, write
a temp file in the same directory with the original mode and `os.replace` it,
then read it back and restore the backup if anything other than
`mcpServers.fujimoto` changed. Indentation is detected from the file and
key order kept (`json` preserves insertion order). Logged as
`mcp.client_install` (client, status, backup).

Each client is a `_Format` (`_FORMATS`): the table name, a parser and a
renderer. Claude Desktop is JSON (`mcpServers`, `_render_json` re-serializes
with the detected indent). `chatgpt` and its alias `codex` are TOML
(`mcp_servers` in `codex_config_path()`: `$CODEX_HOME/config.toml` or
`~/.codex/config.toml`, shared by the ChatGPT desktop app and the Codex CLI).
`_render_toml` is a text edit: it drops every `[mcp_servers.fujimoto…]` table
(each runs to the next header), puts `toml_block(entry)` where the first one
was or at the end, and leaves every other byte alone. stdlib has no TOML
writer, and a round-trip library would reformat a file the ChatGPT app
manages. Safety comes from `unchanged_but_ours`: the rendered text is parsed
and must equal the original with only `fujimoto` changed, or the install is
refused (`InstallError`, nothing written). That is how an inline table or
dotted-key definition, which the text edit can't see, is caught.
`toml_block` writes strings as JSON strings, which are valid TOML basic
strings for anything setup produces. Logged as `mcp.client_install` (client,
status, backup).

**Sessions with no transcript yet.** `new`, `chat` and `resume --detach`
report a session id before Claude writes its transcript, which happens with
the first message: seconds later with a prompt, never until someone types
without one. `start_chat` and `start_session` wait up to `START_WAIT` (10s)
for it when given a prompt, return at once without one, and report
`transcript_ready` (plus `note` when false). Until it exists,
`read_transcript` and `list_sessions(sessions=…)` answer with a `starting`
row (`_starting_row` / `_starting_line`) from
`session_query.pending_session` instead of "not found", and `stop_session`
works by id through `tmux_for_session`'s pending fallback. A `waiting`,
`states` or `running_only` filter never matches a starting session. Logged as
`mcp.start_wait` (prompted, ready).

**Carried settings.** GUI clients don't read the shell profile, so
`desktop_entry` adds `CARRIED_SETTINGS` (`FUJIMOTO_GIT_ROOT`,
`FUJIMOTO_WORKTREE_ROOT`) to the entry's `env` when set, expanded to absolute
paths (`carried_settings`). It is an explicit allowlist: no other variable,
and never a token or credential, is copied. Without them a client-launched
server can't resolve a project by name and misses worktrees under the root.

**`mcp_doctor.py`**: `fujimoto mcp doctor [claude-desktop|chatgpt|codex]
[--timeout SECS] [--json]`. Read-only. `setup` checks a key you propose;
`doctor` checks what each client is *configured* with, run the way the
client runs it. Stdlib + `mcp_setup` + `broadcast`, so it works without the
extra in this process (the server it starts needs it, which is the point).

- `diagnose(clients)`: for each client (`codex` folds into `chatgpt`,
  one file) `mcp_setup.read_client_entry` (read-only twin of the install
  parse; a bad file is a FAIL check, a missing entry a WARN with the `mcp
  setup CLIENT` fix). With no client named and none configured, it adds a
  `setup-preview` target for `desktop_entry(None)`.
- `check_entry`: `server_env(entry)` is a GUI-like base (`HOME`, `USER`,
  `LOGNAME`, `TMPDIR`, `LANG`, `SHELL`, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`)
  plus the entry's own env, never this shell's `PATH` or `FUJIMOTO_*`, so a
  missing carried setting shows up. Launcher: absolute path, or found on the
  entry's `PATH`; executable; `--version` prints `fujimoto X` (WARN if X
  differs from this one). `tools on PATH`: tmux, git, claude (+ ssh-keygen
  with a key) on the entry's `PATH`.
- `probe_server`: starts `[command, *args]` in `/` with that env and speaks
  newline-delimited JSON-RPC itself (`_Reader`, `selectors` over stdout and
  stderr with a deadline): `initialize`, `notifications/initialized`,
  `tools/list`, then closes stdin and waits (terminate, then kill). Only
  the tool list is asked for, so no tool runs. Failure detail is the exit
  code and the last stderr line (300 chars). A crashing server's pipes
  close just before its exit code can be read, so it waits up to
  `EXIT_GRACE` for one. `messaging tools` FAILs when the entry has `--key`
  but `send_message`/`broadcast` aren't listed.
- Signing readiness only when the entry has `--key` (`entry_key`): setup's
  `check_setup` minus its local-process checks (`mcp package`, `tmux`), with
  `agent_keys` from `ssh-add -L` run against the entry's `SSH_AUTH_SOCK`
  (`_agent_keys_at`) and that socket named in the detail (`agent_sock`).
  Without a key: an OK "messaging off by design" line.
- **`self_checks(key)`** is the subset a running server can make of itself,
  behind MCP `server_health`: `_drift_check` (its own `get_version()` vs
  the `fujimoto` on its PATH; WARN with "restart the client" on a
  mismatch, WARN when there is nothing to compare, never FAIL), the PATH
  tools, and signing readiness for its `--key` against its own
  `SSH_AUTH_SOCK`. The launcher and startup checks are left out: a server
  answering the call has started. Logged as `mcp.server_health`.
- Logged as `mcp.doctor` (target:check=status list) and `mcp.doctor_probe`
  (client, ok, tools, elapsed).

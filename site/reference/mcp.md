# MCP server

The tools, setup and checks for `fujimoto mcp`. For a walkthrough, see [Claude Desktop, ChatGPT and Codex](../outside/desktop-apps.md).

## Quick start

Install the `mcp` extra, then connect your app:

```sh
uv tool install --force 'fujimoto[mcp]'
fujimoto mcp setup claude-desktop     # or: fujimoto mcp setup chatgpt (also sets up Codex)
```

Quit the app completely (⌘Q), reopen it, and ask *"Which of my fujimoto
sessions are waiting for me?"* If it doesn't work, run `fujimoto mcp doctor`.

For any other local MCP client, print the config and paste it in:

```sh
fujimoto mcp setup --config-only
```

That's a complete setup for finding, reading, starting and stopping sessions.
Sending messages needs [a signing key](#setting-it-up). For an agent on another
machine, see [Connect from another machine](../outside/remote-access.md).

## Tools

`fujimoto mcp` is a local MCP server (stdio) that gives Claude Desktop, the
ChatGPT desktop app, Codex, or any local MCP client, the session tools: list, search and read sessions, start, resume
and stop them, and message them.

| Tool | Does | CLI twin |
|---|---|---|
| `list_sessions` | Sessions, newest first; `running_only`, `waiting` (needs you), `states`, `sessions` (by id, prefix or peer name), `fields` | `fujimoto list` |
| `search_sessions` | Full-text transcript search | `fujimoto search` |
| `read_transcript` | One transcript (by id, prefix or peer name): `summary`, `grep`, `tail`, `after` cursor, `reply_to` + `wait`, `index` (one message, whole), `full`, `fields` | `fujimoto log` |
| `listening_sessions` | Sessions that can receive a message now, and the server's fujimoto `version` | `fujimoto broadcast show` (`fujimoto --version`) |
| `message_status` | Recent messages and their delivery receipts | `fujimoto broadcast status` |
| `server_health` | This server's own health: version drift (restart the client?), tmux/git/claude on its PATH, and signing readiness for its key; ok/warn/fail with fixes | `fujimoto mcp doctor` |
| `agent_instructions` | The written guide to fujimoto for agents: commands, sessions and worktrees, project setup (`.fujimoto.yaml`; copy/link/init) | `fujimoto agent-instructions` |
| `follow_message` | One message's delivery, approval check, reply and target activity, with a bounded `wait` | `fujimoto broadcast follow` |
| `start_session` | New worktree + session in a project | `fujimoto new --detach` |
| `start_chat` | Chat session, no worktree | `fujimoto chat --detach` |
| `resume_session` | Bring a stopped session back (or fork it) | `fujimoto resume --detach` |
| `stop_session` | Stop a running session; `park` marks it parked instead of stopped | `fujimoto stop` (`--park`) |
| `send_message` | Signed message to one session *(only with a key)*; `approval` relays an action you approved | `fujimoto send` (`--approval`) |
| `broadcast` | Signed message to a project or everyone *(only with a key)* | `fujimoto broadcast send` |

`list_sessions`, `search_sessions` and `read_transcript` answer in the same
compact text as the CLI, which is cheaper for a model to read. Pass
`format: "json"` for the structured record, or `fields` (which implies JSON)
for just the values you need, e.g. `["active.waiting", "title"]`; the full
`session_id` always comes first. `list_sessions` with `waiting: true` is the
cheap answer to "what needs me?". A read with no window returns the last 40
messages, so the client doesn't pull a whole transcript by accident.
`read_transcript` with `summary: true` is the cheap first look.

Long tool inputs and results are clipped, and say so
(`… (20 of 150 lines shown)`). `index: 148` returns message #148 whole, however
long it is. `full: true` clips nothing in the messages selected, but fails if
the result is over 100,000 characters, naming the largest messages so the
client can read those by `index` instead.

## Setting it up

`fujimoto mcp setup` checks each step below and prints the command for the
next one, then the exact JSON to add to Claude Desktop's config. It changes
nothing itself, so you (or Claude, walking you through it) run every step
knowingly. Re-run it until there are no ✗ lines.

1. **Read-only first.** `fujimoto mcp setup` with no key gives a server that
    reads, starts and stops sessions, with no messaging. That is a complete
    setup; stop here if you don't need `send_message` / `broadcast`.
2. **Give the server its own key.** Messages from the server are signed as an
    *agent*, so sessions see "Message from claude-desktop, an agent with a
    trusted key", never "from the user". Don't reuse your own broadcast key:
    setup refuses a key that is a `user` signer. The private key must be
    protected at rest and held by an SSH agent. Use whichever you have:

    - a key manager that holds the key and asks on use (1Password's SSH
        agent, Secretive, a hardware security key), or

    - a passphrase-protected key file, loaded with confirmation:

        ```sh
        ssh-keygen -t ed25519 -C claude-desktop -f ~/.ssh/fujimoto_claude_desktop   # set a passphrase
        ssh-add -c ~/.ssh/fujimoto_claude_desktop   # -c: confirm every signature (needs ssh-askpass)
        ```

3. **Check it.** `fujimoto mcp setup --key ~/.ssh/fujimoto_claude_desktop.pub`
    (or the literal public key). It fails if you pass the private key, if the
    private key file has no passphrase, if the SSH agent doesn't hold the key,
    or if the key isn't a signer yet.
4. **Trust it as an agent:** `fujimoto broadcast add-signer claude-desktop
    "<public key>" --role agent`, and `fujimoto broadcast enable` if broadcast
    is off. Sessions fix their trusted keys at launch, so restart the ones that
    should receive this agent's messages.
5. **Add the entry to Claude Desktop.** `fujimoto mcp setup claude-desktop`
    (with the same `--key`) writes it for you, only if every check passes. It
    copies `claude_desktop_config.json` to `claude_desktop_config.json.bak-<time>`
    first, changes nothing but `mcpServers.fujimoto`, keeps the file's
    indentation and permissions, and reads it back to check. Re-running it
    updates the entry it wrote before (e.g. adding `--key` later), showing the
    diff and keeping any global flags you put before `mcp`, such as
    `--debug-redacted`. A `fujimoto` entry it didn't write is only overwritten
    with `--replace`. Then quit Claude Desktop (⌘Q) and reopen it.

    To edit the file yourself instead, `fujimoto mcp setup [--key …] --config-only`
    prints just `{"mcpServers": {"fujimoto": …}}` (nothing if a check fails) to
    merge into `~/Library/Application Support/Claude/claude_desktop_config.json`.

    **ChatGPT desktop and Codex:** `fujimoto mcp setup chatgpt` (or `codex`,
    the same thing) writes the same server as `[mcp_servers.fujimoto]` into
    `~/.codex/config.toml` (`$CODEX_HOME` moves it). The ChatGPT desktop app
    and the Codex CLI share that file, so both get the server. Only
    fujimoto's own tables are touched: the rest of the file, comments
    included, stays byte-for-byte, and the new file is parsed before it is
    written. The same backup, update and `--replace` rules apply, and
    `setup chatgpt --config-only` prints the TOML instead. Then quit the
    ChatGPT app (⌘Q) and reopen it. ChatGPT on the web and on mobile only
    reach *remote* MCP servers (public HTTPS), so they aren't supported:
    fujimoto's server controls your sessions and never listens on the
    network.

    The entry holds an absolute path to `fujimoto`, a `PATH` that finds tmux,
    git and claude (GUI apps get a minimal one), the public key, and your
    current `SSH_AUTH_SOCK` so the server reaches the same agent: GUI apps don't
    read your shell profile, and `ssh-keygen` ignores `~/.ssh/config`'s
    `IdentityAgent`. If your agent's socket changes (a different key manager, a
    new login), run `setup claude-desktop` again.

## fujimoto mcp doctor

`mcp setup` checks a key you propose; `mcp doctor` checks what each client
is actually configured with, the way the client will run it:

```sh
fujimoto mcp doctor                  # every client with a fujimoto entry
fujimoto mcp doctor claude-desktop --json
```

For each entry it checks that the launcher exists and reports a version
(warning if it differs from the `fujimoto` you ran), that tmux, git and
claude are on the entry's own `PATH`, and then starts the server with the
entry's args and env (on a minimal GUI-like environment, in `/`), asks it to
`initialize` and list its tools, and closes it. If the entry has `--key`, it
also runs setup's signing checks against the agent the entry's
`SSH_AUTH_SOCK` names. It never signs, sends, edits a config or touches a
session. With no client configured, it checks the entry `mcp setup` would
write. Exit 1 when any check fails.

## What it can and can't do

- **Signing never touches a private key file.** The server passes `send` the
    *public* key, so `ssh-keygen` asks the agent to sign. The private key stays
    in the agent or key manager.
- **The agent is the boundary.** Anything running as you that can reach the
    agent can sign as `claude-desktop`. That is why per-use confirmation (step
    2) matters, and why setup reports it as a warning it can't verify.
- **Relayed approvals are opt-in.** When you explicitly approve an action,
    `send_message` can carry it as `approval`, the same as `fujimoto send
    --approval`: one session only, at most 500 characters. The session checks it
    with `fujimoto broadcast verify`, and it counts only if [your `CLAUDE.md`
    says so](messaging.md#agents-as-senders). `broadcast` can't carry one. See
    [what a relayed approval proves](../outside/security.md#what-a-relayed-approval-proves)
    before accepting them from a key on this machine.
- **Claude Desktop asks before each tool call** (unless you allow a tool
    always). Starting and stopping sessions and sending messages are marked as
    write tools, and `stop_session` as destructive.
- **Everything is local.** The server runs as you on this machine, over
    stdio. It has no network listener.

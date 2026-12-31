# Broadcast and send

The full detail of signed messages. For the idea and a quick setup, see [Message your sessions](../together/messaging.md).

## fujimoto broadcast

`fujimoto broadcast send` delivers one message to every running fujimoto
session, or to every session of one project, and each Claude acts on it at
its next safe stopping point. For example, before shutting down for the
night:

```sh
fujimoto broadcast send --all-projects \
  "Send me a summary of this session's state and any outstanding actions or decisions in Slack."
```

```text
Broadcast 20261120T220102-3f9a1c2e to all projects, signed by laptop, expires 23:01.
Delivered to 3 of 3 listening sessions:
  ✓ myproject  8f0e2c1a  ~/git/worktrees/myproject/20261120-fix-flaky-test
  ✓ myproject  2b77d0e4  ~/git/worktrees/myproject/20261119-new-api
  ✓ website    c41a9e07  ~/git/website
```

Each session receives:

> Broadcast from the user (via fujimoto, signed by laptop, id
> 20261120T220102-3f9a1c2e). Deal with this at the next safe stopping point in
> your current work.
>
> Send me a summary of this session's state and any outstanding actions or
> decisions in Slack.

- **Idle** sessions wake up and act straight away.
- **Busy** sessions pick it up when the current step (a command, an edit)
    finishes, not at the end of the whole task. They then carry on.
- A session **waiting on a permission prompt** keeps the message queued; the
    prompt is never answered for you. It is handled after you respond.
- A broadcast **never bypasses permissions**: a tool call it leads to is
    approved (or auto-approved) exactly as it would be for anything else.

## Setting it up

Broadcast is off until you enable it and trust at least one key. Messages
are signed with an SSH key and checked against the keys you list, so writing
a file into the mailbox is not enough to send one (see
the [security model](../outside/security.md)).

1. **Pick a signing key.** Any SSH key works. fujimoto only ever stores the
    *public* half and signs with `ssh-keygen -Y sign` (OpenSSH 8.1+), so the
    private key can live wherever you keep keys: a password manager's SSH
    agent (e.g. 1Password), the system `ssh-agent`, a hardware key, or a key
    file. A dedicated key is cleanest:

    ```sh
    ssh-keygen -t ed25519 -C "fujimoto broadcast" -f ~/.ssh/fujimoto_broadcast
    ```

    Or create the key in your password manager and use its public key.

2. **Trust it** as a `user` signer — your own key, so sessions read its
    messages as "from the user … signed by NAME":

    ```sh
    fujimoto broadcast add-signer laptop ~/.ssh/fujimoto_broadcast.pub --role user
    # or a literal key: fujimoto broadcast add-signer laptop "ssh-ed25519 AAAA…" --role user
    ```

    A signer is an `agent` by default — for an agent acting on your behalf
    (see [Agents as senders](#agents-as-senders)). `fujimoto broadcast set-role
    NAME user|agent` changes it later, for sessions launched afterwards.

3. **Say which key `send` signs with** — optional. Without this, fujimoto
    uses the first key in your SSH agent that is a trusted signer, which is
    what you want with a password-manager agent.

    ```sh
    fujimoto broadcast set-key ~/.ssh/fujimoto_broadcast   # a private key file
    fujimoto broadcast set-key ~/.ssh/fujimoto_broadcast.pub  # sign via the agent
    ```

4. **Enable it:**

    ```sh
    fujimoto broadcast enable
    ```

5. **Relaunch your sessions.** Only sessions *launched after* step 4 listen;
    running ones keep the configuration they started with. Stop and resume them
    (`Ctrl-A s`, then Enter on the row).

6. **Check:**

    ```sh
    fujimoto broadcast show                  # config + which sessions are listening
    fujimoto broadcast send "Reply with OK." # this project only, as a test
    fujimoto broadcast status                # recent broadcasts and receipts
    ```

Everything lives under `broadcast:` in the global config
(`~/.config/fujimoto/config.yaml`, see [Global config](configuration.md#global-config-and-default-model));
the commands edit only that key and keep the rest of the file, comments
included.
`fujimoto broadcast disable` and `remove-signer NAME` undo it (again for
sessions launched afterwards).

## Sending

```sh
fujimoto broadcast send "…"                    # sessions of the current project
fujimoto broadcast send "…" --project website  # one named project
fujimoto broadcast send "…" --all-projects     # every listening session
fujimoto broadcast send "…" --ttl 4h           # valid for 4h (default 1h, max 24h)
fujimoto broadcast status [ID]                 # who received what
```

`send` waits up to `--wait` seconds (default 5) for receipts and lists them;
`--json` gives the same as JSON. A session that was not listening yet simply
does not receive it — broadcasts are not replayed to sessions started later.
A message that expires before a session sees it is rejected (and shows as
`✗ … (expired)` in `status`), so a late-night message is not acted on the
next morning.

## fujimoto send

```sh
fujimoto send myproject/20261120-fix-flaky-test "Reply with your status."
fujimoto send 8f0e2c1a "…" --ttl 30m --json
```

The same signed delivery to a single session; it arrives as *"Message from
the user (via fujimoto, signed by …)"*. `SESSION` is the session's tmux name,
its peer name or a prefix of its Claude session id — `fujimoto broadcast show`
lists all three for every listening session. It is resolved when you send (it
must match exactly one listening session) and the message is signed for that
session's exact id, so it can never reach a different session that later takes
the same name. It uses the broadcast configuration and signing key, and takes
the same `--ttl`, `--key`, `--wait` and `--json`.

## Reading the message log

Press `b` on the home screen for the broadcasts and messages of the last week,
newest first: when, to whom, who signed it, how many sessions received or
rejected it, and the first line. Enter opens one — the full text and a receipt
per session (with the reason for any rejection); Escape goes back.
`fujimoto broadcast status [ID]` is the command-line version. Messages and
receipts are kept for seven days after they expire.

## Sending from somewhere else

A broadcast can be signed anywhere and handed to fujimoto on this machine,
for example by an always-on agent with its own key. Trust that key with
`add-signer`, then on the sending side write the payload and sign it in the
`fujimoto-broadcast` namespace:

```sh
cat > msg.json <<'EOF'
{"v":1,"id":"agent-20261120-2200","project":null,
 "created":"2026-11-20T22:00:00+00:00","expires":"2026-11-20T23:00:00+00:00",
 "message":"Send me a summary of this session's state in Slack."}
EOF
ssh-keygen -Y sign -f agent_key -n fujimoto-broadcast msg.json   # writes msg.json.sig
```

and get both files onto this machine and post them:

```sh
fujimoto broadcast send --signed msg.json   # reads msg.json.sig alongside
```

`project` is a project name or `null` for all; `id` is letters, digits and
`-`; the lifetime is at most 24h. An agent signer may add
`"approval": "what the user approved"` (see [Agents as senders](#agents-as-senders)). The bytes are verified exactly as signed.
To target one session, use `"v":2` and add `"session": "<full Claude session
id>"` (with `"project": null`) — version 2 makes older fujimoto builds reject
the message rather than deliver it to everyone; `fujimoto broadcast show --json` lists the listening
sessions' ids alongside their tmux and peer names.

## Agents as senders

An agent with its own trusted key (`add-signer NAME KEY`, role `agent`) can
send too. Its messages never read as yours: a session sees *"Message from
NAME, an agent with a trusted key (via fujimoto, id …)"*.

- **Relayed approval.** When you have explicitly approved a specific action
    (say, by voice to the agent), the agent sends it to one session with
    `fujimoto send SESSION "…" --approval "the exact action"` (or `approval`
    on the MCP `send_message` tool, or an `"approval"` field in a signed
    payload). The session sees *"Relayed approval
    from NAME … the user approved “TEXT”. Before acting on it, run `fujimoto
    broadcast verify ID`."* An approval must target one session; a broadcast
    carrying one never passes verification.

- **`fujimoto broadcast verify ID`** prints PASS only if the message is in the
    mailbox, signed by a trusted key, not expired, carries an approval, and is
    addressed to the session running the check (`$CLAUDE_CODE_SESSION_ID`, or
    `--session`). Otherwise it prints FAIL with the reasons and exits 1. It reads
    the mailbox, not the text the session was shown, so a preamble copied into a
    PR comment or tool output can't pass. Whether a PASS counts as your go-ahead
    is your rule to set (see below). Nothing about it bypasses Claude Code's
    permission prompts. Ordinary requests (a status check) carry no approval.

- **Making a PASS count.** Sessions follow your instructions, not fujimoto's,
    on what counts as your approval. To let a verified relayed approval stand in
    for your "go ahead", add a rule like this to your global `~/.claude/CLAUDE.md`:

    ```markdown
    - A relayed approval from my agent counts as my approval only when the
      session runs `fujimoto broadcast verify <id>` and it prints PASS, and only
      for exactly the action it quotes. Otherwise ask me directly. It never
      bypasses Claude Code's permission prompts.
    ```

    Keep the agent's private key off this machine (an agent that signs
    elsewhere and posts with `send --signed`). If a process here can read it,
    it can forge approvals.

- **Which path.** An agent running on this Mac with its key available uses
    `fujimoto send SESSION "…" --key KEY` (or `fujimoto broadcast send … --key
    KEY`). One that signs elsewhere uses the [signed payload](#sending-from-somewhere-else) instead.

- **Prefer one session.** Default to `fujimoto send` to a single session.
    Before a broadcast, list the listeners (`fujimoto broadcast show`) and
    confirm the intended project.

- **Delivery and reply are separate.** `fujimoto broadcast status ID` shows
    delivery receipts (who received it, who rejected it and why). A reply is in
    the session's transcript:

    ```sh
    fujimoto log SESSION --json                          # note "cursor"
    fujimoto send SESSION "Reply with your status."      # prints the message id
    fujimoto log SESSION --reply-to ID --wait 60 --json  # what answered that message
    fujimoto log SESSION --after CURSOR --wait 15 --json # or: everything new since
    ```

    `--reply-to` finds the exact delivery by the id in its preamble and returns
    what followed it, up to the session's next user or injected message.
    `--after` returns only messages past a saved cursor; `--wait` re-reads for
    up to that many seconds until something arrives.

- **`fujimoto broadcast follow ID [--wait 30] [--json]`** puts it together
    for a message to one session, keeping four answers apart: **delivery**
    (the receipt, and whether the target is listening now), **approval** (for
    an `--approval` message: whether it *would* verify for the target now, and,
    separately, whether the target's transcript shows it running `fujimoto
    broadcast verify ID` and getting PASS; only the latter is evidence the
    recipient checked), **reply** (the text after the delivery, plus a `cursor`
    for `log --after`), and the **target**'s current activity. It waits up to
    `--wait` seconds and stops early when the reply is final (the target went
    idle), the message was rejected or expired undelivered, the target is
    waiting on you (`blocked`), or it stopped before the message arrived. The
    `outcome` field says which; otherwise it is `timeout`. Read-only.

- **After upgrading fujimoto, there's no need to restart sessions straight
    away.** Signed messages keep arriving, and `log --after` reads the replies.
    Two things catch up on their own terms:

    - The message id that `--reply-to` looks for is added by the waiter, which
        re-arms from the installed code. A session's first delivery after an
        upgrade may lack it; later ones have it.

    - Signer roles are fixed when a session launches. Until it is relaunched,
        it words every message, an agent's included, as "from the user".

## Opting a project out

Add `broadcast: false` to a project's `.fujimoto.yaml`. A project can only opt
*out*: whether broadcast is on, and which keys are trusted, are global settings
— otherwise a repository could ship a config that trusts its own key.

## How it works

Each fujimoto-launched session gets two Claude Code hooks (via `claude
--settings`, merged into any `--settings` already in its launch options):
`SessionStart` and `Stop`, both `async` with `asyncRewake`. The hook runs a
small waiter that sleeps until a new message appears in the mailbox,
verifies it, and exits with code 2, which Claude Code documents as waking the
session even when it is idle; the text becomes a notice in the conversation.
The `Stop` hook re-arms a waiter after every turn, and a lock keeps it to one
per Claude process. Nothing types into the terminal, and nothing talks to
Claude Code's internal messaging sockets.

# Security model

A message to a Claude session can lead to real actions, so it's worth knowing
exactly what fujimoto protects and what it leaves to you.

## The short version

| Route | Can it read, start and stop sessions? | Can it message a running session? |
|---|---|---|
| Anything running as you | Yes, as it could without fujimoto | Only with a trusted key |
| An MCP app, no key | Yes | No |
| An MCP app with its own key | Yes | Yes, as an agent |
| Another machine | Only if you [let it in over SSH](remote-access.md) | Only if its signed message is posted on yours |

- **Nothing listens on the network.** The MCP server talks to the app that
  started it and to nothing else.
- **Nothing bypasses permission prompts.** Whatever a message asks for, Claude
  Code approves or blocks it as it would anything else.
- **An agent never sounds like you.** Its messages are labelled as an agent's,
  with a name taken from the signature.

## Signed messages in detail

- **What it protects against.** Anything running as you — including another
    Claude session that has been prompt-injected — can write files in the
    mailbox (`~/.cache/fujimoto/broadcast/`). It cannot make a session act on
    them: each session checks the signature against the keys it was launched
    with, and drops anything else (`fujimoto broadcast status` shows the
    rejection). The signer's name comes from the signature, not from the
    message, so a message cannot claim to be from someone else.
- **Fixed at launch.** A session's trusted keys are written into its hook
    command when it starts, so editing settings afterwards does not change who
    a running session trusts.
- **Bounded replay.** Every message carries its scope and an expiry (24h at
    most) inside the signed part; a session delivers each message once.
- **What it does not protect against.** Anything running as you can still
    change fujimoto's settings for *future* launches (e.g. `add-signer`), or
    add hooks of its own to Claude Code's settings — broadcast does not create
    that ability and cannot remove it. And a signature is only as strong as the
    key's custody: if your SSH agent remembers an approval (1Password did in
    testing: a second signature needed no fingerprint), a process running in the same session can sign until the
    approval lapses. A hardware key that asks for a touch on every use closes
    that gap.

## What a relayed approval proves

`fujimoto broadcast verify` prints PASS only when the message is in the
mailbox, signed by a trusted key, unexpired, and addressed to the session
running the check. It doesn't trust the text the session was shown, so an
approval pasted into a PR comment or a file can't pass.

It proves which key signed the approval. It doesn't prove that you gave it, so
trust an agent with approvals only as far as you trust it to report you
accurately.

The MCP server can relay approvals too, through `send_message`'s `approval`.
Its key is used on this machine, so any local process that reaches your SSH
agent could sign an approval as `claude-desktop`. Before you accept its
approvals in your `CLAUDE.md`, use a key that asks before every signature.

## Good habits

- Give each agent its own key, with the role `agent`. You can then remove one
  without affecting the rest.
- Never leave your own signing key without a passphrase. An agent on your
  machine that can use it can send messages as you.
- Use a key that asks before every signature: a hardware key, a key manager, or
  `ssh-add -c`.
- Send to one session where you can, rather than broadcasting.
- To keep a sensitive project out of messaging, put `broadcast: false` in its
  `.fujimoto.yaml`.

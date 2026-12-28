# Message your sessions

Send one session a message, or send every session the same one:

```sh
fujimoto send fix-login-8f0e2c1a "Use the staging config, not production."
fujimoto broadcast send "Reply with your status and anything you need from me."
```

Idle sessions wake up and act on it. Busy ones pick it up when their current
step finishes, then carry on. A session sitting at a permission prompt keeps
the message until you've answered the prompt.

## Why messages are signed

A message can make Claude do things, so a session has to know who sent it.
Each message is signed with an SSH key, and a session ignores any message that
isn't signed by a key it trusts.

```mermaid
sequenceDiagram
    participant S as You or an agent
    participant K as SSH key
    participant M as Mailbox on disk
    participant C as Claude session
    S->>K: Sign this message
    K-->>S: Signature
    S->>M: Message and signature
    C->>M: Is there anything for me?
    C->>C: Check the signature against trusted keys
    alt Trusted
        C->>C: Act at the next safe point
    else Not trusted, altered or expired
        C->>C: Drop it and record why
    end
```

## Set it up

1. Make a key, or use one from your password manager's SSH agent:

    ```sh
    ssh-keygen -t ed25519 -C "fujimoto broadcast" -f ~/.ssh/fujimoto_broadcast
    ```

2. Trust it as yours, sign with it, and turn messaging on:

    ```sh
    fujimoto broadcast add-signer laptop ~/.ssh/fujimoto_broadcast.pub --role user
    fujimoto broadcast set-key ~/.ssh/fujimoto_broadcast
    fujimoto broadcast enable
    ```

3. Stop and resume your running sessions. Only sessions launched after this
    point listen for messages.

4. Try it:

    ```sh
    fujimoto broadcast show                    # who is listening
    fujimoto broadcast send "Reply with OK."   # this project's sessions
    ```

!!! warning "Protect this key"

    Sessions treat messages signed with it as coming from *you*. Give it a
    passphrase or keep it in a key manager: any program on your machine that
    can use the key can sign as you.

## Choose who receives it

| Command | Reaches |
|---|---|
| `fujimoto send SESSION "…"` | One session |
| `fujimoto broadcast send "…"` | This project's sessions |
| `fujimoto broadcast send "…" --all-projects` | Every listening session |

Messages expire after an hour unless you set `--ttl`, so last night's message
isn't acted on tomorrow. Press `b` on the home screen to see what was sent and
who received it.

More detail: [Broadcast and send](../reference/messaging.md) and the
[Security model](../outside/security.md).

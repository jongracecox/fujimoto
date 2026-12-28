# An assistant of your own

This is for an agent you run yourself: a bot you message on Slack, a voice
assistant, a scheduled job. If it can run a shell command, it can use fujimoto.

## On the same machine

Have the agent read the built-in guide, which covers every command below:

```sh
fujimoto agent-instructions
```

Most requests come down to three steps:

```sh
fujimoto list --waiting --all-projects --json      # what needs you?
fujimoto log 8f0e2c1a --summary                    # what is it asking?
fujimoto send 8f0e2c1a --key ~/.ssh/my_agent.pub \
  "Keep the endpoint, but mark it deprecated."
```

The first two need no setup. To send, turn on
[messaging](../together/messaging.md) and give the agent its own key:

```sh
fujimoto broadcast add-signer my-agent ~/.ssh/my_agent.pub --role agent
```

Sessions launched after that see *"Message from my-agent, an agent with a
trusted key"*.

When a session needs you in person, have the agent include a
[link that opens it](../everyday/session-links.md):

```sh
fujimoto link url 8f0e2c1a --markdown
```

## Find out what happened

A message being delivered isn't the same as it being answered.
`broadcast follow` reports both, given the id that `send` printed:

```sh
fujimoto broadcast follow 20261120T220102-3f9a1c2e --wait 30 --json
```

Its `outcome` says whether the session replied, is blocked waiting for you, or
never received the message.

## On another machine

See [Connect from another machine](remote-access.md) for how to reach fujimoto
over Tailscale.

For messages, the safest arrangement keeps the private key with the agent. It
signs a small JSON file there, copies it over, and your machine only posts it:

```sh
fujimoto broadcast send --signed msg.json
```

The file format is in
[Sending from somewhere else](../reference/messaging.md#sending-from-somewhere-else).

## Relay an approval

Sometimes a session needs *your* yes, not just an answer: to merge, or to
deploy. An agent can pass on an approval you gave it, and the session can check
that it really came through that agent.

```mermaid
sequenceDiagram
    actor You
    participant A as Your assistant
    participant S as Claude session
    S-->>A: Waiting: OK to merge PR 42?
    A-->>You: It wants to merge PR 42. OK?
    You->>A: Yes, merge it
    A->>S: Signed: the user approved "merge PR 42"
    S->>S: fujimoto broadcast verify
    alt PASS
        S->>S: Merges PR 42, and only that
    else FAIL
        S-->>You: Asks you directly
    end
```

The agent names the exact action:

```sh
fujimoto send 8f0e2c1a "Go ahead with the merge." --approval "merge PR 42"
```

By itself this changes nothing: a session follows your instructions about what
counts as approval. To accept relayed approvals, add a rule to
`~/.claude/CLAUDE.md`:

```markdown
- A relayed approval from my agent counts as my approval only when the
  session runs `fujimoto broadcast verify <id>` and it prints PASS, and only
  for exactly the action it quotes. Otherwise ask me directly. It never
  bypasses Claude Code's permission prompts.
```

!!! warning "Keep that key off this machine"

    A PASS proves the message was signed with the agent's key. It can't prove
    you said yes. If another process here can use the key, it can forge an
    approval, so have the agent sign somewhere else.

More detail: [Agents as senders](../reference/messaging.md#agents-as-senders).

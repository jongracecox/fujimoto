# Delegate and ask

You don't type these commands: Claude does. This page shows what happens when
you ask it to.

## Hand off a separate problem

One session can start another in the background and keep working:

```sh
fujimoto new fix-flaky-test --detach \
  --prompt "Fix the flaky test in test_api.py, then open a PR" \
  --parent 20261013-my-session-9f \
  -- --name 20261013-fix-flaky-test
```

`--parent` tells the new session who started it, and `--name` gives it an
address up front. From then on the two talk using Claude Code's own
`SendMessage`:

```mermaid
sequenceDiagram
    actor You
    participant A as Your session
    participant B as New session
    You->>A: That test is a separate problem, spin it off
    A->>B: fujimoto new --detach --parent
    A-->>You: Started. Carrying on here
    B->>B: Works in its own worktree
    B->>A: SendMessage: done, PR is open
    A-->>You: The flaky test is fixed
```

The new session appears on your home screen like any other, so you can connect
and watch or take over.

## Ask a finished session

A finished session still remembers why it did what it did. Resume it with a
question:

```sh
fujimoto resume 8f0e2c1a --detach \
  --parent 20261020-my-session-b5 \
  --prompt "Why did we drop the retry logic? Reply with SendMessage."
```

Add `--fork` to ask a copy and leave the original conversation as it was. When
you have your answer, stop the session you resumed:

```sh
fujimoto stop myproject/20261013-fix-flaky-test
```

!!! warning "Background sessions still need permission"

    Nobody is watching a detached session. If it reaches a permission prompt,
    it waits until someone attaches. `fujimoto list --waiting` finds these.

More detail: [Starting sessions](../reference/starting-sessions.md) and
[Resuming sessions](../reference/resuming-sessions.md).

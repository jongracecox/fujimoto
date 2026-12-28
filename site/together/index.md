# Sessions working together

So far *you* have been the one looking across sessions. Claude can do the same,
because fujimoto also has a command line, designed for agents. That lets one session:

- find out whether another already worked on this ticket
- read what was decided, and why
- hand off a separate problem instead of getting sidetracked
- ask a finished session about its own work

## Turn it on

Add one line to your `CLAUDE.md`:

```markdown
To search, read or talk to other Claude sessions, run `fujimoto agent-instructions`.
```

That command prints a guide written for agents, so Claude learns the tools only
when it needs them. You don't have to teach it any syntax. Then ask in plain
language:

> Has another session already looked at ABC-123? What did it conclude?

> This flaky test is a separate problem. Start a new session for it and carry on.

## Three ways to interact

| | What it does | Needs setup? |
|---|---|---|
| **Read** | List, search and read any session, running or not | No |
| **Delegate** | Start a new session, or resume an old one, with a prompt | No |
| **Message** | Send signed messages to running sessions | Yes, a signing key |

Reading is always safe: it changes nothing and doesn't interrupt anyone. Start
there, then see [Delegate and ask](delegate.md) and
[Message your sessions](messaging.md).

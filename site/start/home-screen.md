# Home screen tour

Run `fujimoto` in a repository to see all of its sessions:

```text
+ New worktree session
+ New project-root session (⎇ main)
+ New chat
───── recovered ─────
🔄 20260306-flaky-test-hunt     (worktree)
───── sessions ─────
🟢 20260309-cleanup-ui          (worktree)
🟢 auth-question                (💬 project-root)
🅿️ 20260305-spike-caching       (worktree)
🟠 20260307-parser-rewrite      (worktree)
───── previous sessions ─────
⚫ 20260308-old-experiment      (worktree)
```

Move with the arrow keys and press Enter on a row to see what you can do with
it. `Escape` goes back.

## What the icons mean

| | State | In practice |
|---|---|---|
| 🟢 | Running | Claude is alive. Connect to it any time. |
| 🔄 | Recovered | It was running when something else ended it, such as a reboot. Resume it and carry on. |
| 🅿️ | Parked | You set it aside and mean to come back. |
| 🟠 | Stopped | You're done with it for now. |
| ⚫ | Previous | Finished with, but the conversation can still be resumed. |

The transcript is kept whichever way a session ends, so you can pick the
conversation up again.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Running: start
    Running --> Parked: Park
    Running --> Stopped: Stop
    Running --> Recovered: reboot or crash
    Running --> Previous: Terminate
    Parked --> Running: resume
    Stopped --> Running: resume
    Recovered --> Running: resume
    Previous --> Running: resume
```

Park and Stop do the same thing. The icon is a note to yourself about whether
you plan to return.

## Keys worth knowing

| Key | What it does |
|---|---|
| `/` | Filter the list by name |
| `s` | Search inside every conversation |
| `p` | Show the first prompt under each session, to jog your memory |
| `r` | Refresh |

The footer always shows what works where you are. The complete list is in
[Keyboard shortcuts](../reference/shortcuts.md), and every detail of this
screen is in the [Home screen reference](../reference/home-screen.md).

## Who needs me?

Running sessions also show what Claude is doing. Look for these two:

- **awaiting input**: Claude has finished its turn or asked you something
- **approve tool**: Claude is stopped at a permission prompt

The home screen covers one project at a time. Choose **Switch project** to
move to another, or [ask an agent](../outside/index.md) to check them all.

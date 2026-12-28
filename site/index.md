---
hide:
  - navigation
---

# Mission control for every Claude Code session on your machine

Running one Claude Code session is easy. Running ten is chaos: you get back
from lunch, open the wrong terminal twice, and finally find Claude still
waiting for you to say yes.

fujimoto gives each piece of work its own session, keeps them all alive, and
shows you which ones need you. When you're ready for more, your agents can see
and drive those sessions too.

```sh
uv tool install fujimoto
cd ~/git/my-app
fujimoto
```

[Get started](start/install.md){ .md-button .md-button--primary }
[See recipes](recipes.md){ .md-button }

## Start small, stop anywhere

Each step builds on the one before and is useful without the ones after it.
Plenty of people never need to go past step 2 or 3.

<figure class="diagram">
--8<-- "ladder.svg"
</figure>

<div class="grid cards" markdown>

- **1. Give a task its own session**

    ---

    A fresh branch in its own directory, with Claude already running in it.
    Close the terminal and it carries on.

    [Your first session](start/first-session.md)

- **2. Run many at once**

    ---

    One screen lists every session: running, waiting for you, parked, or
    recovered after a restart.

    [Home screen tour](start/home-screen.md)

- **3. Find anything you ever discussed**

    ---

    Search every past conversation for a ticket number or half-remembered
    phrase, then pick up where it stopped.

    [Find old work](everyday/find-old-work.md)

- **4. Let sessions work together**

    ---

    One session can start another, question a finished one, or pass on a
    message from you.

    [Sessions working together](together/index.md)

- **5. Drive it all from outside**

    ---

    Ask Claude Desktop, ChatGPT or your own assistant "what needs me?" and
    answer without opening a terminal.

    [Driving from outside](outside/index.md)

</div>

## Good to know

- **It's still Claude Code.** fujimoto launches the `claude` you already have,
  with your settings and permissions. It never answers a permission prompt for
  you.
- **It's local.** Sessions run in tmux on your machine. There is no fujimoto
  account or server.
- **macOS and Linux** get everything. Windows runs sessions
  [in the background](reference/platforms.md#windows-without-tmux) from the
  command line.

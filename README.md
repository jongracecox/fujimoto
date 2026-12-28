# fujimoto

**Mission control for every Claude Code session on your machine.**

[![pypi package](https://badge.fury.io/py/fujimoto.svg)](https://pypi.org/project/fujimoto)
[![release](https://github.com/jongracecox/fujimoto/actions/workflows/release.yml/badge.svg)](https://github.com/jongracecox/fujimoto/actions/workflows/release.yml)
[![GitHub last commit](https://img.shields.io/github/last-commit/jongracecox/fujimoto.svg)](https://github.com/jongracecox/fujimoto/commits/main)
[![GitHub](https://img.shields.io/github/license/jongracecox/fujimoto.svg)](https://github.com/jongracecox/fujimoto/blob/main/LICENSE)
[![downloads](https://pepy.tech/badge/fujimoto)](https://pepy.tech/project/fujimoto)
[![monthly downloads](https://img.shields.io/pypi/dm/fujimoto.svg)](https://pypistats.org/packages/fujimoto)
[![tests](https://github.com/jongracecox/fujimoto/actions/workflows/tests.yml/badge.svg)](https://github.com/jongracecox/fujimoto/actions/workflows/tests.yml)
![coverage](https://raw.githubusercontent.com/jongracecox/fujimoto/badges/coverage.svg)
[![GitHub stars](https://img.shields.io/github/stars/jongracecox/fujimoto.svg?style=social)](https://github.com/jongracecox/fujimoto/stargazers)

**[Documentation](https://jongracecox.github.io/fujimoto/)** · [Install](https://jongracecox.github.io/fujimoto/start/install/) · [Recipes](https://jongracecox.github.io/fujimoto/recipes/) · [Reference](https://jongracecox.github.io/fujimoto/reference/)

[![buymeacoffee](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://www.buymeacoffee.com/jongracecox)


Running one Claude Code session is easy. Running ten is chaos. You know the
drill. You get back from lunch, open the wrong terminal twice, and finally
find Claude still waiting for you to say yes.

That's why I built Fujimoto. I can see which sessions are still working and
which ones are waiting for me. My agents can see that too. I can ask,
"Am I holding anything up?" and get an answer without interrupting any of
the sessions.

Before I head out for lunch, I can send one message to all my running Fujimoto
sessions in a project: "What do you need from me?" If one's waiting for a
decision, I can give it an answer before I leave.

If something comes up while I'm out, I can message my assistant on Slack.
As long as my Mac is awake and connected, the assistant can use the Fujimoto
CLI to find the right session, pass along my answer, and check what happened.
I can do the same from the ChatGPT desktop app without opening Claude Code.

If all I've got is an old Jira ticket number, I'll ask Claude which session
worked on PROJ-123 and what we decided. Claude uses Fujimoto's commands to
search my past sessions, find the right one and read it back to me. It doesn't
matter which repo I was in or whether the session is still running, as long as
the transcript is still on disk.

I don't always have to open a terminal at all. The half-page scrolling change
in [#73](https://github.com/jongracecox/fujimoto/pull/73) started with me
describing what was annoying me in chat. A detached Claude Code session made
the change and opened the PR. I tried it without opening Claude Code.

## What you can do with it

- **[Start work in seconds](https://jongracecox.github.io/fujimoto/everyday/session-types/).** A worktree session
  on its own branch, a session in your main clone, or a chat in a scratch
  directory, each [set up the way your project needs](https://jongracecox.github.io/fujimoto/everyday/project-setup/).
- **[Close the terminal, keep the session](https://jongracecox.github.io/fujimoto/start/home-screen/).** Sessions
  run in tmux, so they survive detaching and upgrades, and you can resume them
  after a reboot.
- **[Find an old conversation](https://jongracecox.github.io/fujimoto/everyday/find-old-work/).** Search for a
  ticket number or a phrase you remember, even if the session isn't running.
- **[Let your agents work together](https://jongracecox.github.io/fujimoto/together/).** Sessions list, read and
  message each other, and can resume or fork a finished session to ask it a
  question.
- **[Know who needs you](https://jongracecox.github.io/fujimoto/recipes/).** The home screen shows which
  sessions are waiting for your input or approval, and your agents can check
  every project at once.
- **[Drive it from any agent](https://jongracecox.github.io/fujimoto/outside/).** `fujimoto mcp` gives Claude
  Desktop, the ChatGPT desktop app, Codex and other local MCP clients the same
  tools. Any agent that can run a shell command can use the CLI directly.

## Quick start

You need Python 3.11+, [uv](https://docs.astral.sh/uv/), git and
[Claude Code](https://code.claude.com/docs). On macOS and Linux you also need
tmux, which fujimoto offers to install with Homebrew on macOS.

```sh
uv tool install fujimoto
```

From inside any git repository:

```sh
fujimoto
```

Choose **+ New worktree session**, give it a title, and Claude opens in its own
branch and directory.

In a session, `Ctrl-A` then `d` returns to the home screen and leaves Claude
running. `Ctrl-A` then `?` lists the other shortcuts.

[Your first session](https://jongracecox.github.io/fujimoto/start/first-session/) walks through one task from start
to finish. To upgrade, run `uv tool upgrade fujimoto`.

macOS and Linux have the full experience. Windows runs sessions
[in the background, without tmux](https://jongracecox.github.io/fujimoto/reference/platforms/#windows-without-tmux).

## Learn more

| I want to… | Read |
|---|---|
| Set up `.env` files and dependencies in every worktree | [Set up each project](https://jongracecox.github.io/fujimoto/everyday/project-setup/) |
| Change keys, models or locations | [Configuration](https://jongracecox.github.io/fujimoto/reference/configuration/) |
| Send a message to all my sessions | [Message your sessions](https://jongracecox.github.io/fujimoto/together/messaging/) |
| Use it from Claude Desktop, ChatGPT or Codex | [Desktop apps](https://jongracecox.github.io/fujimoto/outside/desktop-apps/) |
| Connect my own assistant | [An assistant of your own](https://jongracecox.github.io/fujimoto/outside/assistant/) |
| Reach my sessions from another machine | [Connect from another machine](https://jongracecox.github.io/fujimoto/outside/remote-access/) |
| Understand what is and isn't protected | [Security model](https://jongracecox.github.io/fujimoto/outside/security/) |
| Report a problem | [Troubleshooting](https://jongracecox.github.io/fujimoto/reference/troubleshooting/) |

## Why "Fujimoto"?

![Fujimoto from Ponyo](https://blogger.googleusercontent.com/img/b/R29vZ2xl/AVvXsEgvxtZPGfaqKfU1raaHuiClWT5y4owbSl9YqZfTJNsrtIQFrskPIWvqIbbNpae0OHElC2I-8F3va46uyUNBkz9c8_vE9MwRldXxWFsKyFwVw_uFRCKGre5Oo9jwC5C9asaJm86z/s1600/004.jpeg)

Named after Fujimoto from Hayao Miyazaki's *Ponyo* — a former human turned fastidious caretaker of the sea. Fujimoto is obsessed with order and control, meticulously tending to the balance of his domain while managing his many daughters and their chaotic tendencies.

Like his namesake, this tool is a caretaker and orchestrator — keeping your worktrees organised, your sessions tracked, and your branches tidy. It manages the lifecycle from creation through to cleanup, fretting over unpushed commits and unmerged branches so you don't have to. And like Fujimoto learning to accept that Ponyo must live her own life, it knows when to let go — spinning off background Claude sessions to handle their own PRs and gracefully cleaning up when the work is done.

He carries himself with dignity, even in defeat. Your worktrees should too.

## Development

```sh
uv sync
uv run fujimoto        # Run locally
uv run pytest          # Run tests with coverage
```

See [CONTRIBUTING](https://github.com/jongracecox/fujimoto/blob/main/CONTRIBUTING.md)
for setup, code style and how to preview the documentation site.

## License

MIT

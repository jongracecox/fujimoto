# Driving from outside

You don't have to be at the terminal, or even in Claude Code. Any agent that
can run a command or use an MCP server can see your sessions and act on them
for you:

> **You:** Am I holding anything up?
>
> **Assistant:** `new-api` is asking whether to keep the old endpoint. The
> other two are still working.
>
> **You:** Keep it, but mark it deprecated.

<figure class="diagram">
--8<-- "topology.svg"
<figcaption>Every route ends at the same local tool. Reading, starting and stopping work straight away. Messaging a session needs a signature from a key you trust.</figcaption>
</figure>

## Pick your route

```mermaid
flowchart TD
    A{"What is driving?"}
    A -->|"Claude Desktop, ChatGPT<br>desktop, Codex"| B["<b>MCP server</b><br>fujimoto mcp"]
    A -->|"An agent or script<br>on this machine"| C["<b>Command line</b><br>fujimoto agent-instructions"]
    A -->|"An agent on<br>another machine"| D["<b>Either one, over SSH</b><br>on a private network"]
```

| Driver | Guide |
|---|---|
| Claude Desktop, ChatGPT desktop, Codex, other local MCP clients | [Claude Desktop, ChatGPT and Codex](desktop-apps.md) |
| Your own agent | [An assistant of your own](assistant.md) |
| Any agent on another machine | [Connect from another machine](remote-access.md) |

## Jump in when you want to

An agent can hand you a link instead of a description. Click it, and the
session opens in iTerm2 or Terminal, attached if it's running and resumed if it
isn't:

> **You:** What's `new-api` stuck on?
>
> **Assistant:** It wants to delete the old migration, and that needs your
> approval at the prompt. [Open new-api](../everyday/session-links.md)

This is the quickest way past anything only you can answer, such as a
permission prompt. [Set up session links](../everyday/session-links.md) once,
then tell your agent to include one, made with `fujimoto link url`, whenever a
session needs you.

## Add trust in stages

You don't need all of this at once. Each stage works by itself:

1. **Look and manage.** The agent lists, searches, reads, starts and stops
   sessions. It has no key, so it can't message a running one.
2. **Message.** Give the agent its own key. Sessions see its messages as coming
   from *an agent*, never from you.
3. **Relay approvals.** Optionally, let it pass on a specific "yes" from you,
   which the session checks before acting.

At every stage, Claude Code's own permission prompts still apply. Read the
[Security model](security.md) before going past stage 1.

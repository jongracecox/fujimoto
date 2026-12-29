# Reference

fujimoto has two front doors. **You** use the home screen. **Your agents** use
the command line or the MCP server.

## The home screen

- [Home screen](home-screen.md): the list, its states, filtering and search
- [Session actions](session-actions.md): what you can do with a session
- [Keyboard shortcuts](shortcuts.md)

## Commands you might type

| Command | Does |
|---|---|
| `fujimoto` | Open the [home screen](home-screen.md) |
| [`fujimoto --project NAME`](home-screen.md#open-another-project) | Open another project's home screen, from any directory |
| [`fujimoto config`](configuration.md#the-config-command) | Show or change settings |
| [`fujimoto --create-config`](project-setup.md) | Write a starter `.fujimoto.yaml` |
| [`fujimoto update`](../start/install.md#upgrade) | Check for a newer release |
| [`fujimoto restart`](../start/install.md#upgrade) | Reload fujimoto after an upgrade |
| [`fujimoto --debug`](troubleshooting.md) | Write a diagnostic log |
| [`fujimoto link install`](resuming-sessions.md#fujimoto-link) | Let links open sessions on this Mac |
| [`fujimoto mcp setup`](mcp.md#quick-start) | Connect a desktop app |
| [`fujimoto broadcast`](messaging.md#setting-it-up) | Set up signed messages |

## Commands for agents and scripts

`fujimoto help COMMAND` prints the options for any of these.

### Start and manage sessions

| Command | Does |
|---|---|
| [`fujimoto new`](starting-sessions.md#fujimoto-new) | Create a worktree and launch Claude in it |
| [`fujimoto chat`](starting-sessions.md#fujimoto-chat) | Start a chat, with no new worktree |
| [`fujimoto resume`](resuming-sessions.md#fujimoto-resume-and-stop) | Resume or fork a session by id |
| [`fujimoto stop`](resuming-sessions.md#fujimoto-resume-and-stop) | Stop or park a running session |
| [`fujimoto connect`](platforms.md#windows-without-tmux) | Attach to a background session on Windows |
| [`fujimoto link`](resuming-sessions.md#fujimoto-link) | Make a link that opens a session |

### Find and read

| Command | Does |
|---|---|
| [`fujimoto list`](finding-sessions.md#fujimoto-list) | List sessions, newest first |
| [`fujimoto search`](finding-sessions.md#fujimoto-search-and-log) | Search every transcript |
| [`fujimoto log`](finding-sessions.md#fujimoto-search-and-log) | Read one transcript |

### Message and integrate

| Command | Does |
|---|---|
| [`fujimoto send`](messaging.md#fujimoto-send) | Send a signed message to one session |
| [`fujimoto broadcast`](messaging.md#fujimoto-broadcast) | Message many sessions, and manage signing keys |
| [`fujimoto mcp`](mcp.md) | Serve the session tools to a desktop app |
| [`fujimoto agent-instructions`](../together/index.md) | Print the guide for AI agents |

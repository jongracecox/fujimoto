# Claude Desktop, ChatGPT and Codex

`fujimoto mcp` is a local MCP server. It gives these apps the same session
tools you have on the command line.

## Connect the app

First, install the `mcp` extra:

```sh
uv tool install --force 'fujimoto[mcp]'
```

=== "Claude Desktop"

    ```sh
    fujimoto mcp setup claude-desktop
    ```

=== "ChatGPT desktop or Codex"

    ```sh
    fujimoto mcp setup chatgpt
    ```

    The ChatGPT desktop app and the Codex command line share one config file,
    so this sets up both.

It checks your setup, backs up the app's config, and adds one entry. Quit the
app completely (⌘Q), reopen it, and ask:

> Which of my fujimoto sessions are waiting for me?

You can stop here. The app can now list, search, read, start, resume and stop
sessions.

!!! note "Desktop only"

    ChatGPT on the web and on mobile can only reach MCP servers on the public
    internet. fujimoto's server controls your sessions, so it deliberately
    never listens on the network. For an agent on another machine of yours, see
    [Connect from another machine](remote-access.md).

## Let it message sessions

This part needs [messaging](../together/messaging.md) turned on, and a key for
the app itself. Don't reuse your own key.

1. Make a key with a passphrase, and load it so that every signature asks you
    first:

    ```sh
    ssh-keygen -t ed25519 -C claude-desktop -f ~/.ssh/fujimoto_claude_desktop
    ssh-add -c ~/.ssh/fujimoto_claude_desktop
    ```

    A key held by 1Password, Secretive or a hardware key works too.

2. Trust it as an agent:

    ```sh
    fujimoto broadcast add-signer claude-desktop ~/.ssh/fujimoto_claude_desktop.pub --role agent
    ```

3. Run setup again with the key, then restart the app:

    ```sh
    fujimoto mcp setup claude-desktop --key ~/.ssh/fujimoto_claude_desktop.pub
    ```

4. Stop and resume the sessions that should hear from it. A session's trusted
    keys are fixed when it launches.

For ChatGPT, make a separate key and signer, and use `setup chatgpt` in step 3.

## If something isn't working

```sh
fujimoto mcp doctor
```

This starts the server the way each app does and tells you what to fix.

More detail: [MCP server](../reference/mcp.md), including every tool.

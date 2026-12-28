# Connect from another machine

fujimoto never listens on the network, so an agent on another machine needs a
private way in. SSH over [Tailscale](https://tailscale.com) works well: only
your own devices can reach yours, and nothing is open to the internet.

`fujimoto mcp` talks over standard input and output, which SSH carries as they
are. The remote agent runs `ssh` where a local one would run `fujimoto`.

```mermaid
flowchart LR
    subgraph R["Agent's machine"]
        A["Agent"] --> B["ssh"]
    end
    subgraph M["Your machine"]
        C["SSH server"] --> D["fujimoto mcp"] --> E["Your sessions"]
    end
    B -->|"Tailscale, private<br>and encrypted"| C
```

## Set it up

You need the [`mcp` extra](desktop-apps.md#connect-the-app) on your machine, and
both machines signed in to the same Tailscale network.

1. **Turn on SSH on your machine.** On a Mac, that's **Remote Login** in System
    Settings, under General > Sharing. Allow only your own user.

2. **On the agent's machine, make a key** just for this:

    ```sh
    ssh-keygen -t ed25519 -C my-agent -f ~/.ssh/fujimoto_remote
    ```

3. **On your machine, allow that key to run fujimoto and nothing else.** Add
    this as one line in `~/.ssh/authorized_keys`, ending with the contents of
    `fujimoto_remote.pub`:

    ```text
    restrict,from="100.64.0.0/10,fd7a:115c:a1e0::/48",command="export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH; exec fujimoto mcp" ssh-ed25519 AAAA… my-agent
    ```

    `from` accepts only Tailscale addresses, and `command` means the key can't
    open a shell. SSH sessions get a minimal `PATH`, so it must list the
    directories that hold `fujimoto`, `tmux` and `claude`.

4. **Connect once by hand** from the agent's machine to accept the host key.
    It then waits silently for MCP input, so press `Ctrl-C`:

    ```sh
    ssh -i ~/.ssh/fujimoto_remote me@my-mac
    ```

5. **Add the server to the agent's MCP config:**

    ```json
    {
      "mcpServers": {
        "fujimoto": {
          "command": "ssh",
          "args": ["-T", "-o", "BatchMode=yes", "-i", "~/.ssh/fujimoto_remote", "me@my-mac"]
        }
      }
    }
    ```

Then ask the agent to call `server_health`. If it says a tool isn't on the
`PATH`, add that tool's directory in step 3. Your machine has to be awake for
any of this to work.

## What you've allowed

This server has no signing key, so the agent can't message running sessions.
It can still read every transcript, and start sessions with a prompt of its
choosing. Only connect an agent you'd trust to do that.

To let it send messages as well, have it
[sign them on its own machine](assistant.md#on-another-machine). Posting them
needs a second SSH key, without the `command` limit or with one of its own.

## Other ways in

- **Another private network**, such as WireGuard, works the same way. Change
  the addresses in `from`.
- **The command line instead of MCP** needs a key without the `command` limit.
  That gives the agent a full shell as you, so prefer MCP.

!!! danger "Don't put it on the public internet"

    Avoid public tunnels such as Tailscale Funnel or ngrok, and bridges that
    turn the MCP server into a web address. Anyone who got through could start
    sessions on your machine. This is why ChatGPT on the web and on mobile
    isn't supported.

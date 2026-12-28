# Link to a session

A session link opens one session on your Mac from a doc, a ticket or a chat
message. If the session is running, you get a terminal attached to it. If it
has stopped, it resumes.

Set it up once per Mac:

```sh
fujimoto link install
```

It opens links in Terminal.app. If you use iTerm2:

```sh
fujimoto config set terminal iterm2 --global
```

Then ask for a link when you need one. Any Claude session that
[knows about fujimoto](../together/index.md#turn-it-on) can make it:

> Give me a fujimoto link to this session for the ticket.

To make one yourself, use the start of the session's id:

```sh
fujimoto link url 8f0e2c1a --markdown
```

The first click asks whether your browser may open the app. In Chrome, tick
**Always allow** and later links open straight away.

On a phone or another computer the link can't open the session, so the page
shows the `fujimoto resume` command to copy instead.

## Is it safe to share?

A link holds a session id and nothing else. It can't carry a prompt or any
Claude options, and the id isn't sent to the web server. It only opens a
session on a machine that already has that session.

More detail: [fujimoto link](../reference/resuming-sessions.md#fujimoto-link).

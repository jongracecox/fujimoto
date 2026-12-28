# Recipes

Short answers to "how do I…?" Each one names what it needs beyond a basic
install.

## See everything that's waiting for me

Open the home screen and look for **awaiting input** and **approve tool**. For
every project at once, ask an agent that
[knows about fujimoto](together/index.md#turn-it-on):

> Which of my sessions are waiting for me, and what do they need?

## Pick up a ticket from months ago

1. Press `s` on the home screen and type the ticket number.
2. Open the likeliest result and choose **View session log** to check it.
3. Go back and choose **Resume**.

Not sure which project it was in? Ask an agent to search them all.

## Try two approaches side by side

1. Get a worktree session to the point where the choice appears, and commit.
2. Press `Ctrl-A` then `f` to fork it, and name the fork.
3. Tell each session which approach to take, then compare the branches.
4. **Finish** the winner and **Discard & Delete** the other.

## Clear the decks before lunch

*Needs [messaging](together/messaging.md).*

```sh
fujimoto broadcast send "What do you need from me before I go? If nothing, carry on."
```

Then watch the home screen for sessions that are waiting for you.

## Shut down for the night

*Needs [messaging](together/messaging.md).*

```sh
fujimoto broadcast send --all-projects \
  "Commit your work in progress and reply with a one-line status."
```

Then reboot if you like. Sessions that were running show up as 🔄 recovered,
ready to resume.

## Fix something without opening a terminal

*Needs [a desktop app connected](outside/desktop-apps.md).*

Ask Claude Desktop or ChatGPT:

> Start a fujimoto session in my-app called half-page-scroll. Page Down jumps
> too far in lists; make it move half a page. Open a PR when the tests pass.

Later, ask how it's going. The session is on your home screen if you want to
take over.

## Answer a question from my phone

*Needs [an assistant of your own](outside/assistant.md), and your machine awake.*

1. You ask your assistant: "Is anything waiting for me?"
2. It runs `fujimoto list --waiting --all-projects`, then `fujimoto log` on
   each session to see the question.
3. You reply in your own words.
4. It passes your answer on with `fujimoto send`, and confirms with
    `fujimoto broadcast follow`.

If the session is at a *permission prompt*, your message waits until the prompt
is answered at the terminal. Pre-approve routine tools in your Claude settings
to avoid that.

## Put the session link in the ticket

*Needs [session links](everyday/session-links.md), macOS only.*

Ask the session itself:

> Give me a fujimoto link to this session, in Markdown.

Clicking it opens the session in your terminal.

## Stop two sessions doing the same work

Add this to your `CLAUDE.md`:

```markdown
Before starting on a ticket, run `fujimoto search <ticket> --all-projects`.
If another session has worked on it, read its summary with
`fujimoto log <id> --summary` and tell me before you continue.
```

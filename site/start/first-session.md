# Your first session

This takes one small task from start to finish. Run it in any git repository
you use with Claude Code.

## 1. Start it

```sh
fujimoto
```

This opens the home screen, where you do nearly everything. Then:

1. Choose **+ New worktree session**.
2. Type a title, such as `fix-login-typo`, and press Enter.
3. Choose where to start from. **Default branch** is usually right.

fujimoto creates a branch and a separate directory (a git *worktree*) for the
task, and opens Claude there. Your main clone isn't touched, so whatever you
had in progress is still in progress.

!!! note "On Windows"

    The home screen isn't available yet. Use the
    [command line](../reference/platforms.md#windows-without-tmux) instead.

## 2. Work, then walk away

Use Claude as you normally would. When you want to leave, press `Ctrl-A` then
`d` to **detach**. You land on the fujimoto home screen and Claude carries on
working. Closing the terminal window is fine too.

!!! tip "The one shortcut to remember"

    `Ctrl-A` then `?` shows every in-session shortcut. `Ctrl-A` then `t` opens
    a terminal beside Claude, in the same directory.

## 3. Come back

Run `fujimoto` again. Your session is in the list with a 🟢 if it's still
running. Press Enter on it and choose **Connect**.

Start a second one the same way. Each has its own directory and branch, so
they can't overwrite each other's files.

## 4. Finish

Select the session and choose **Finish**. fujimoto checks the state of the
branch and offers to:

- **Push & Create PR**, with a background Claude session writing the PR
- **Cherry-pick to base**, which applies your commits to the original branch
- **Discard & Delete**, which asks first if anything is unpushed

That's the whole loop. Next, see what the
[home screen](home-screen.md) tells you once you have several on the go.

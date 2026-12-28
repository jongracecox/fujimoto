# `links.py`, `site/open/`

Session links: an https link that opens one session on a Mac.

**The chain.** `fujimoto link url SESSION` prints
`REDIRECT_BASE#<uuid>` (`https://jongracecox.github.io/fujimoto/open/#<uuid>`).
That page, `site/open/index.html`, is copied unchanged into the documentation
site by `.github/workflows/pages.yml` (see [docs-site.md](../docs-site.md)). Its script checks the fragment against
`UUID_PATTERN` and sets `location.href` to `fujimoto://session/<uuid>`; it
also shows a copyable `fujimoto resume <uuid>` and an "Open in fujimoto" button
for when the redirect does nothing. Right after the hand-off, the page
waits `HANDOFF_CHECK_MS` (300 ms) and closes its tab if it still has focus:
then Chrome showed no prompt (the site is always-allowed), and `fujimoto
open` holds the terminal back for `links.HANDOFF_DELAY_S` (1 s) when the
target is a `fujimoto://` URL, so nothing has taken focus yet. Measured on a
Mac, the terminal took focus 2 to 2.6 s after the click, and the handler app
itself never became frontmost. Otherwise the page closes its tab when the user
comes back to the browser after being away for at least `AWAY_MS` (2 s): it
notes the time on `blur` (or `visibilitychange` to hidden) and calls
`window.close()` on the next `focus` (or visible). It must never close while
the user is away: Chrome's "open this app?" prompt takes focus from the page
too, and the first version, which closed on `blur`, dismissed the prompt
before it could be answered. A quick return means the prompt was cancelled,
so the tab and its copy command stay. Browsers only let a script close a tab
with no other history (a link opened in a new tab); where the close is
refused, the page adds "If the session opened, you can close this tab". macOS hands the `fujimoto://` URL to the
handler app, whose AppleScript runs `<fujimoto> open <url>`.
`_run_open_command` (cli.py) parses it, resolves the transcript, checks the
cwd still exists and calls `terminal.open_terminal(cwd, [fujimoto, "resume",
id])`. From there `resume` does what it always does: attach a running session
(via the launch loop, so `Ctrl-A` actions work), resume a stopped one, and
refuse a session running outside tmux, all visibly in the new window. `resume`
moves into the session's checkout itself when started outside a repo, so a
scratch chat works too; a session outside any project fails in `open` with
`outcome=no_checkout` before any window opens.

- `UUID_PATTERN` — lowercase UUID; shared with the page (a test compares the
  two). `parse_open_target(text)` accepts a bare UUID or
  `fujimoto://session/<uuid>[/]` and nothing else: no prefix (it could later
  match a different session), no query string, no other path.
- `session_url(id)`, `markdown_link(label, url)` (escapes `[`, `]`, `\`).
- `handler_script(exe)` — `on open location` runs `do shell script` with the
  absolute fujimoto path (`do shell script` has a minimal PATH) and turns a
  non-zero exit into a notification carrying fujimoto's stderr. `on run`
  explains the app if double-clicked.
- `install_handler(exe=None)` — `~/Applications/Fujimoto Link.app`: unregister
  and delete any old copy, `osacompile`, set `CFBundleIdentifier`
  (`BUNDLE_ID`), `CFBundleURLTypes` (`fujimoto`) and `LSUIElement` in
  Info.plist with `plistlib`, re-sign ad hoc (`codesign --force --deep -s -`),
  register with `lsregister -f -R`. `_executable()` prefers the running
  `fujimoto` (argv[0]) over `PATH`, so a `uv run` checkout installs a handler
  for itself. Reinstall after moving the fujimoto install.
- `uninstall_handler()` — `lsregister -u`, then delete. macOS-only, like
  install (`LinkError` elsewhere).

Logged events: `links.install`, `links.uninstall`, `links.run` (tool name and
exit code of each subprocess), `links.unregister`, `cli.open` (`outcome`:
`bad_target`, `missing`, `cwd_missing`, `no_checkout`, `terminal_failed`,
`opened`), `cli.resume_checkout` (`moved`),
`cli.link`.

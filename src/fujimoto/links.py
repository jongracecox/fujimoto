"""Session links: open a fujimoto session from a link in a web page or doc.

Many tools (Notion among them) only keep `http`/`https` links, so a link to a
session is an https URL on the project's GitHub Pages site:

    https://jongracecox.github.io/fujimoto/open/#<session uuid>

That page (`site/open/index.html`) checks the id and redirects the browser
to `fujimoto://session/<uuid>`. On a Mac where `fujimoto link install` has
run, macOS hands that URL to a small AppleScript app in `~/Applications`,
which runs `fujimoto open <url>`. The id sits after the `#`, so the browser
never sends it to the web server.

The link can only ever open or resume the one session it names: the id is
checked against a strict UUID pattern here and in the page, and `fujimoto
open` takes no other arguments.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

from fujimoto import debug

SCHEME = "fujimoto"
REDIRECT_BASE = "https://jongracecox.github.io/fujimoto/open/"
BUNDLE_ID = "io.github.jongracecox.fujimoto.link"
APP_NAME = "Fujimoto Link.app"
# How long `fujimoto open` waits, when the link handler calls it, before it
# opens a terminal. The redirect page closes its own tab if it still has focus
# shortly after the hand-off (`HANDOFF_CHECK_MS` in site/open/index.html,
# 300 ms); this keeps the terminal from taking focus before that check.
HANDOFF_DELAY_S = 1.0
LSREGISTER = Path(
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)

# Lowercase only: Claude Code writes session ids in lowercase, and one exact
# spelling means a link can't name a session two ways.
UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UUID_RE = re.compile(rf"^{UUID_PATTERN}$")
_SESSION_URL_RE = re.compile(rf"^{SCHEME}://session/({UUID_PATTERN})/?$")


class LinkError(Exception):
    """A link or link-handler operation that can't go ahead."""


def parse_open_target(text: str) -> str:
    """The session id in a `fujimoto://session/<uuid>` URL or a bare uuid.

    >>> parse_open_target("fujimoto://session/0b8e5a52-3c1d-4e7f-9a20-6d4c1b2e8f90")
    '0b8e5a52-3c1d-4e7f-9a20-6d4c1b2e8f90'
    >>> parse_open_target("0b8e5a52")
    Traceback (most recent call last):
    ...
    fujimoto.links.LinkError: not a fujimoto session link or full session id: '0b8e5a52'
    """
    value = text.strip()
    if _UUID_RE.match(value):
        return value
    match = _SESSION_URL_RE.match(value)
    if match:
        return match.group(1)
    raise LinkError(f"not a fujimoto session link or full session id: {text!r}")


def is_session_url(text: str) -> bool:
    """Whether `text` is a `fujimoto://` link (what the handler passes)."""
    return text.strip().startswith(f"{SCHEME}://")


def session_url(session_id: str) -> str:
    """The https link that opens `session_id` through the redirect page."""
    if not _UUID_RE.match(session_id):
        raise LinkError(f"not a full session id: {session_id!r}")
    return f"{REDIRECT_BASE}#{session_id}"


def markdown_link(label: str, url: str) -> str:
    """`[label](url)`, with the label's brackets escaped."""
    escaped = re.sub(r"([\\\[\]])", r"\\\1", label)
    return f"[{escaped}]({url})"


def handler_path() -> Path:
    return Path.home() / "Applications" / APP_NAME


def _applescript_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def handler_script(executable: str) -> str:
    """The AppleScript behind the handler app.

    `do shell script` runs with a minimal PATH, so the app calls fujimoto by
    the absolute path it was installed with. A failing `fujimoto open`
    writes its reason to stderr, which `do shell script` raises as the error
    message, shown here as a notification: a link never fails silently.
    """
    exe = _applescript_string(executable)
    return f"""on open location theURL
	try
		do shell script quoted form of {exe} & " open " & quoted form of theURL
	on error errMsg
		display notification errMsg with title "fujimoto"
	end try
end open location

on run
	display dialog "This app opens fujimoto session links. Make one with: fujimoto link url SESSION" buttons {{"OK"}} default button 1 with title "fujimoto"
end run
"""


def _executable() -> str:
    """The absolute path of the running fujimoto, for the handler to call."""
    found = shutil.which("fujimoto")
    argv0 = Path(sys.argv[0])
    if argv0.name == "fujimoto" and argv0.exists():
        return str(argv0.absolute())
    if found:
        return found
    raise LinkError("cannot find the fujimoto executable on PATH")


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise LinkError(f"link handlers are macOS-only (this is {sys.platform})")


def _run(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    debug.log("links.run", tool=Path(cmd[0]).name, returncode=result.returncode)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise LinkError(f"{Path(cmd[0]).name} failed: {detail}")


def install_handler(executable: str | None = None) -> Path:
    """Build, sign and register the `fujimoto://` handler app.

    The app goes in `~/Applications`: macOS registers an app under `/tmp`
    but never routes URLs to it. Editing Info.plist after `osacompile`
    breaks the app's ad-hoc signature, so it is signed again afterwards.
    """
    _require_macos()
    exe = executable or _executable()
    app = handler_path()
    debug.log("links.install", app=debug.rp(app), exe=debug.rp(exe))
    app.parent.mkdir(parents=True, exist_ok=True)
    if app.exists():
        _unregister(app)
        shutil.rmtree(app)
    script = app.parent / ".fujimoto-link.applescript"
    script.write_text(handler_script(exe))
    try:
        _run(["osacompile", "-o", str(app), str(script)])
    finally:
        script.unlink(missing_ok=True)
    plist_path = app / "Contents" / "Info.plist"
    with plist_path.open("rb") as f:
        plist = plistlib.load(f)
    plist["CFBundleIdentifier"] = BUNDLE_ID
    plist["CFBundleName"] = "Fujimoto Link"
    plist["LSUIElement"] = True
    plist["CFBundleURLTypes"] = [
        {"CFBundleURLName": "fujimoto session", "CFBundleURLSchemes": [SCHEME]}
    ]
    with plist_path.open("wb") as f:
        plistlib.dump(plist, f)
    _run(["codesign", "--force", "--deep", "--sign", "-", str(app)])
    _run([str(LSREGISTER), "-f", "-R", str(app)])
    return app


def _unregister(app: Path) -> None:
    result = subprocess.run(
        [str(LSREGISTER), "-u", str(app)], capture_output=True, check=False
    )
    debug.log("links.unregister", returncode=result.returncode)


def uninstall_handler() -> Path | None:
    """Unregister and delete the handler app; None if it wasn't installed."""
    _require_macos()
    app = handler_path()
    debug.log("links.uninstall", app=debug.rp(app), found=app.exists())
    if not app.exists():
        return None
    _unregister(app)
    shutil.rmtree(app)
    return app

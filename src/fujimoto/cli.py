from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
import sys
import textwrap
import threading
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, NamedTuple, NoReturn

from rich.markup import escape
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.worker import get_current_worker
from textual.widget import Widget
from textual.widgets import (
    Button,
    Collapsible,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Static,
)

from fujimoto import debug, launch_options
from fujimoto.claude import (
    ClaudeLogError,
    ClaudeSession,
    SessionState,
    TranscriptMessage,
    get_sessions_for_path,
    read_raw_transcript,
    read_transcript,
)
from fujimoto.claude import live, trust
from fujimoto.claude import search as claude_search
from fujimoto.claude.search import (
    ContentMode,
    Matcher,
    SearchError,
    SearchHit,
    Snippet,
)
from fujimoto.config import (
    ConfigError,
    build_worktree_path,
    config_once_applied,
    fujimoto_executable,
    get_next_adhoc_session_name,
    DEFAULT_CHAT_TITLE,
    DEFAULT_SESSION_TITLE,
    chat_files_dir,
    get_chat_scratch_dir,
    get_project_worktrees_dir,
    list_projects,
    mark_config_once_applied,
    next_session_name,
    read_parent_session,
    read_session_meta,
    slugify,
    store_session_meta,
    write_parent_session,
)
from fujimoto.git import (
    GitError,
    cherry_pick_branch,
    create_worktree,
    delete_branch,
    fetch_branch,
    get_current_branch,
    get_default_branch,
    get_main_worktree_root,
    get_project_name,
    get_project_root,
    get_repo_root,
    get_unpushed_commits,
    has_remote_branch,
    is_branch_merged,
    list_branches,
    push_branch,
    remove_worktree,
)
from fujimoto.project_config import (
    OnError,
    Trigger,
    apply_project_config,
    load_project_config,
    write_config_template,
)
from fujimoto import links
from fujimoto.terminal import open_terminal
from fujimoto.version import get_version
from fujimoto import version_check
from fujimoto.version_check import check_for_update, dismiss as dismiss_update_version
from fujimoto.vscode import open_vscode
from fujimoto.global_config import load_global_config
from fujimoto.paging import DEFAULT as DEFAULT_PAGE_STEP
from fujimoto.paging import PageStep, parse_page_step
from fujimoto.settings import Settings, load_settings, save_settings
from fujimoto import chats, config_command, session_query, session_state
from fujimoto import broadcast
from fujimoto import headless
from fujimoto import provider
from fujimoto.platforms import same_path
from fujimoto.session_query import relative_time as _relative_time
from fujimoto.session_state import StopKind
from fujimoto.tmux import (
    TmuxError,
    create_session_with_command,
    disable_quick_terminal_binding,
    display_message,
    enable_quick_terminal_binding,
    get_session_path,
    install_tmux,
    is_tmux_installed,
    kill_session,
    launch_claude_in_tmux,
    list_all_sessions,
    session_exists,
    list_project_sessions,
    meta_key,
    quick_terminal_key,
    rename_session,
    PENDING_CLOSE,
    PENDING_FORK,
    PENDING_RESTART,
    PENDING_STOP,
    attach_session,
    current_session,
    loop_client,
    request_restart,
    session_name,
    set_terminal_title,
    take_pending_action,
)

if TYPE_CHECKING:  # the MCP modules load lazily, only for `fujimoto mcp`
    from fujimoto import mcp_setup as mcp_setup_types

BRANCH_ICON = "\ue0a0"
ICON_EYES = "\U0001f440"
ICON_SHIELD = "\U0001f6e1\ufe0f"
ICON_GEAR = "\u2699"
ICON_ZZZ = "\U0001f4a4"
ICON_GREEN_CIRCLE = "\U0001f7e2"
ICON_ORANGE_CIRCLE = "\U0001f7e0"
ICON_PARKED = "\U0001f17f\ufe0f"
ICON_RECOVERED = "\U0001f504"
ICON_BLACK_CIRCLE = "\u26ab"
ICON_HLINE = "\u2500"
ICON_WIZARD = "\U0001f9d9\U0001f3fd\u200d\u2642\ufe0f"
ICON_FORK = "\U0001f374"
# How a session running in the project root (the main clone) is labelled.
# Deliberately not the branch: whatever the clone has checked out can change.
ROOT_LOCATION = "project-root"
# A chat session in the project's shared scratch directory, outside the repo.
# (Called "temp" before it was one persistent directory per project.)
SCRATCH_LOCATION = "scratch"
ICON_CHAT = "\U0001f4ac"


_KEY_PREFIX_LABELS = {"C-": "Ctrl+", "M-": "Alt+", "S-": "Shift+"}


def _friendly_key_label(key: str) -> str:
    """Render a tmux key spec like 'C-`' as a user-friendly 'Ctrl+`'."""
    parts: list[str] = []
    remaining = key
    while len(remaining) >= 2 and remaining[:2] in _KEY_PREFIX_LABELS:
        parts.append(_KEY_PREFIX_LABELS[remaining[:2]])
        remaining = remaining[2:]
    return "".join(parts) + remaining


def _claude_state_label(state: SessionState) -> str:
    if state == SessionState.WAITING_FOR_USER:
        return f" [dim]{ICON_EYES} awaiting input[/]"
    if state == SessionState.WAITING_FOR_TOOL_APPROVAL:
        return f" [dim]{ICON_SHIELD} approve tool[/]"
    if state == SessionState.WORKING:
        return f" [dim]{ICON_GEAR} working[/]"
    if state == SessionState.IDLE:
        return f" [dim]{ICON_ZZZ} idle[/]"
    return ""


def _natural_key(name: str) -> tuple[object, ...]:
    """Split a name so embedded numbers sort numerically.

    `direct-10` has to sort after `direct-2`, which a plain string comparison
    gets backwards — and the name is the only ordering signal left for a
    session whose creation time is unknown.
    """
    parts = re.split(r"(\d+)", name)
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts if p != "")


def _creation_time(path: Path) -> float:
    """When a directory was created, as epoch seconds (0.0 if unknown).

    `st_birthtime` is the real thing and exists on macOS; elsewhere `st_ctime`
    is the closest available (inode change time, which for a directory nothing
    has moved is its creation). Either way this is a *stat per worktree*, so it
    belongs in `_init_git_info`, never in the home render path.
    """
    try:
        st = path.stat()
    except OSError:
        return 0.0
    return float(getattr(st, "st_birthtime", st.st_ctime))


def _parse_created(stamp: str) -> float:
    """Epoch seconds for a `SessionRecord.created` stamp (0.0 if unusable)."""
    if not stamp:
        return 0.0
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return 0.0


def _format_prompt_lines(text: str, max_width: int) -> list[str]:
    """Format a prompt for multi-line display in the resume picker.

    Each raw line is word-wrapped at max_width, so long single-line prompts
    produce multiple display lines.  Returns the first 2 display lines, then
    (when there are more) a '…' marker and the last line.
    """

    def _trunc(line: str) -> str:
        return line[: max_width - 1] + "…" if len(line) > max_width else line

    display_lines: list[str] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        display_lines.extend(textwrap.wrap(raw, max_width) or [raw])

    lines = [_trunc(ln) for ln in display_lines]
    if len(lines) <= 2:
        return lines
    return [lines[0], lines[1], "…", lines[-1]]


# Style applied to a matched substring inside a search snippet. `$warning`
# resolves against the active theme, so it reads in light and dark alike.
SNIPPET_MATCH_STYLE = "b $warning"


def _fit_snippet(
    snippet: Snippet, max_width: int
) -> tuple[str, tuple[tuple[int, int], ...]]:
    """Trim a snippet to `max_width`, keeping its first match on screen.

    A plain right-truncation would cut the match off on a narrow terminal (the
    snippet is centred on the match with `SNIPPET_RADIUS` chars of lead-in), so
    when the text has to lose characters the window slides to keep the match in
    view. Spans are shifted to the new offsets, and any that fall outside the
    window are dropped.

    Room for an elision marker is reserved at *both* ends whether or not both
    are needed. Costing at most one unused column keeps the arithmetic obvious —
    the alternative is a fixed-point loop, because adding a marker narrows the
    body, which can move the window, which changes whether a marker is needed.
    """
    text = snippet.text
    if len(text) <= max_width:
        return text, snippet.spans

    body_width = max(1, max_width - 2)
    first = snippet.spans[0][0] if snippet.spans else 0
    # Lead-in before the match, clamped so the window never runs off either end.
    low = max(0, min(first - body_width // 4, len(text) - body_width))
    high = low + body_width

    head = "…" if low > 0 else ""
    tail = "…" if high < len(text) else ""
    shift = len(head) - low
    limit = len(head) + (high - low)

    spans: list[tuple[int, int]] = []
    for span_start, span_end in snippet.spans:
        span_start = max(span_start + shift, len(head))
        span_end = min(span_end + shift, limit)
        if span_end > span_start:
            spans.append((span_start, span_end))
    return f"{head}{text[low:high]}{tail}", tuple(spans)


def _render_snippet(snippet: Snippet, max_width: int) -> Content:
    """Styled content for a snippet: dim context, highlighted matches.

    Assembled from `(text, style)` pairs rather than a markup string, because
    snippet text is arbitrary transcript bytes spliced at arbitrary offsets: a
    fragment ending in `[` or `\\` swallows the very tag that closes it, and
    `rich.markup.escape` cannot help — it only escapes a `[` that still looks
    like a tag in the fragment it is given. `Content.assemble` never parses the
    text at all, and styling spans separately also stops `dim` from being
    inherited by the highlight (which would wash it out).
    """
    text, spans = _fit_snippet(snippet, max_width)
    parts: list[tuple[str, str]] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append((text[cursor:start], "dim"))
        parts.append((text[start:end], SNIPPET_MATCH_STYLE))
        cursor = end
    if cursor < len(text):
        parts.append((text[cursor:], "dim"))
    return Content.assemble(*parts)


# Style applied to a matched substring inside the session log viewer. Same
# `$warning` accent as a search snippet, so a match reads the same in both.
LOG_MATCH_STYLE = "b $warning"

# Half-open `(start, end)` offsets of the matches inside one transcript body.
Spans = tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class LogBody:
    """One highlightable body in the log viewer, and what hides it.

    Searching updates these in place rather than rebuilding the transcript:
    on a real log a full rebuild costs about half a second, which is a visible
    stall between keystrokes. `folds` is the chain of `Collapsible`s a body sits
    inside (a call, and the run that call belongs to), so a match can open its
    way out of both.
    """

    widget: Static
    text: str
    folds: tuple[Collapsible, ...] = ()


def _match_spans(text: str, matcher: Matcher | None) -> Spans:
    """Where `matcher` hits inside `text`.

    Zero-width matches (`x*` against a run with no `x`) are dropped: they
    highlight nothing and there is nothing to scroll to, so counting them would
    only inflate the tally.
    """
    if matcher is None:
        return ()
    return tuple(
        (m.start(), m.end())
        for m in matcher.pattern.finditer(text)
        if m.end() > m.start()
    )


def _highlight(text: str, spans: Spans) -> Content:
    """Transcript text as `Content`, with `spans` picked out.

    Assembled from `(text, style)` pairs rather than markup for the reason
    snippets are: transcript text is arbitrary bytes and a stray `[` would be
    parsed as a tag.
    """
    if not spans:
        return Content(text)

    parts: list[str | tuple[str, str]] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(text[cursor:start])
        parts.append((text[start:end], LOG_MATCH_STYLE))
        cursor = end
    if cursor < len(text):
        parts.append(text[cursor:])
    return Content.assemble(*parts)


def _log_body(text: str, folds: tuple[Collapsible, ...] = ()) -> LogBody:
    """An unhighlighted transcript body, ready for a query to be applied."""
    return LogBody(Static(Content(text), classes="log-body"), text, folds)


# How each transcript role is labelled and styled in the log viewer.
_TRANSCRIPT_ROLES: dict[str, tuple[str, str]] = {
    "user": ("You", "log-user"),
    "assistant": ("Claude", "log-assistant"),
    "thinking": ("Thinking", "log-thinking"),
    "tool_use": ("⚒ Tool", "log-tool"),
    "tool_result": ("↳ Result", "log-tool"),
}


def _first_line(text: str, max_width: int) -> str:
    """First non-empty line of `text`, truncated to `max_width`."""
    for raw in text.splitlines():
        if raw.strip():
            line = raw.strip()
            return line[: max_width - 1] + "…" if len(line) > max_width else line
    return ""


def _tool_summary(msg: TranscriptMessage) -> str:
    """One-line title for a collapsed tool call or result.

    `tool_use` bodies are `name\nparams`, so the name becomes the title and the
    first parameter line its detail. A result has no name, so it is summarised
    by size instead — enough to judge whether it is worth opening.
    """
    lines = [ln for ln in msg.text.splitlines() if ln.strip()]
    if msg.role == "tool_use":
        name = lines[0] if lines else "tool"
        detail = _first_line("\n".join(lines[1:]), 60) if len(lines) > 1 else ""
        return f"⚒ {name}  {detail}" if detail else f"⚒ {name}"
    count = len(lines)
    detail = _first_line(msg.text, 60)
    unit = "line" if count == 1 else "lines"
    return (
        f"↳ Result ({count} {unit})  {detail}"
        if detail
        else f"↳ Result ({count} {unit})"
    )


_TOOL_ROLES = ("tool_use", "tool_result")


def _tool_run_title(run: list[TranscriptMessage]) -> str:
    """Title for a folded run of tool calls: how many, and which tools."""
    names = []
    for msg in run:
        if msg.role != "tool_use":
            continue
        name = msg.text.splitlines()[0] if msg.text else "tool"
        if name not in names:
            names.append(name)
    calls = sum(1 for msg in run if msg.role == "tool_use")
    unit = "tool call" if calls == 1 else "tool calls"
    shown = ", ".join(names[:4])
    if len(names) > 4:
        shown += f", +{len(names) - 4} more"
    return f"⚒ {calls} {unit}  {shown}" if shown else f"⚒ {calls} {unit}"


def _result_heading(result: TranscriptMessage) -> str:
    """Divider between a call's arguments and the output it produced."""
    count = len([ln for ln in result.text.splitlines() if ln.strip()])
    return f"↳ {count} {'line' if count == 1 else 'lines'}"


def _tool_collapsible(
    title: str, *contents: Widget, collapsed: bool, classes: str
) -> Collapsible:
    """A `Collapsible` whose title is never parsed as console markup.

    Textual annotates `title` as `str` but hands it to
    `Content.from_text(markup=True)`, so a title cut from transcript bytes
    (`⚒ Bash  command: until [ "$(gh run list …`) opens a tag it cannot close
    and raises `MarkupError`, taking the whole viewer down. `Content` is what
    the widget actually wants — the annotation is just narrower than the
    runtime contract.
    """
    return Collapsible(
        *contents,
        title=Content(title),  # ty: ignore[invalid-argument-type]
        collapsed=collapsed,
        classes=classes,
    )


def _tool_widget(
    msg: TranscriptMessage, result: TranscriptMessage | None = None
) -> tuple[Collapsible, list[LogBody]]:
    """One folded tool call, with its result inside if it has one.

    The result belongs to the call, so it is shown as part of that expansion
    rather than as a row of its own — one thing to open, not two.

    Returns the widget and its bodies, each carrying the fold it sits inside so
    a later search can open its way out to a match.
    """
    if msg.role == "tool_result":
        body = _log_body(msg.text)
        fold = _tool_collapsible(
            _tool_summary(msg), body.widget, collapsed=True, classes="log-tool"
        )
        return fold, [replace(body, folds=(fold,))]

    # The title already names the tool, so the body drops that first line and
    # keeps the arguments, which the title only shows clipped.
    bodies = [_log_body(msg.text.partition("\n")[2] or msg.text)]
    contents: list[Widget] = [bodies[0].widget]
    if result is not None:
        contents.append(Static(_result_heading(result), classes="log-result-heading"))
        bodies.append(_log_body(result.text))
        contents.append(bodies[-1].widget)
    fold = _tool_collapsible(
        _tool_summary(msg), *contents, collapsed=True, classes="log-tool"
    )
    return fold, [replace(body, folds=(fold,)) for body in bodies]


def _pair_results(
    run: list[TranscriptMessage],
) -> list[tuple[TranscriptMessage, TranscriptMessage | None]]:
    """Pair each tool call in a run with its result.

    Pairing is by `tool_id`, falling back to the next unclaimed result for logs
    that carry no ids. A result nothing claims (its call clipped away, or a log
    that only recorded the reply) is returned on its own.
    """
    by_id = {
        m.tool_id: m for m in run if m.role == "tool_result" and m.tool_id is not None
    }
    claimed: set[int] = set()
    pairs: list[tuple[TranscriptMessage, TranscriptMessage | None]] = []

    for index, msg in enumerate(run):
        if msg.role != "tool_use":
            continue
        result = by_id.get(msg.tool_id) if msg.tool_id is not None else None
        if result is None:
            result = next(
                (
                    later
                    for offset, later in enumerate(run[index + 1 :], index + 1)
                    if later.role == "tool_result"
                    and later.tool_id is None
                    and offset not in claimed
                ),
                None,
            )
        if result is not None:
            claimed.add(run.index(result))
        pairs.append((msg, result))

    used = {id(result) for _, result in pairs if result is not None}
    for msg in run:
        if msg.role == "tool_result" and id(msg) not in used:
            pairs.append((msg, None))
    return pairs


def _render_transcript(
    messages: list[TranscriptMessage],
) -> tuple[list[Widget], list[LogBody]]:
    """Build the widgets for a transcript, styled by role.

    Prose (you, Claude, thinking) is rendered as a role header plus a body.
    Tool calls and their results are folded away instead: they are the bulk of a
    transcript by volume and the least of it by interest, and hiding them is what
    keeps the conversation itself readable.

    Each result is folded into its own call's expansion, so a call and its reply
    are one row rather than two. A *run* of consecutive tool messages collapses
    as a unit once it holds more than one call — a session that made twenty calls in a row would otherwise
    still fill the screen with twenty one-line rows. Opening the run reveals the
    individual calls, each still folded. A lone call is left unwrapped, since
    wrapping two rows in a third helps nobody.

    Bodies are `Content` rather than markup for the same reason snippets are:
    transcript text is arbitrary bytes, and a stray `[` or trailing backslash
    would otherwise be parsed as (or corrupt) a console markup tag.

    The second return value is every body in document order, which is what the
    `/` search updates in place — it never rebuilds this.
    """
    widgets: list[Widget] = []
    bodies: list[LogBody] = []
    index = 0
    while index < len(messages):
        msg = messages[index]

        if msg.role not in _TOOL_ROLES:
            label, css = _TRANSCRIPT_ROLES.get(msg.role, (msg.role, "log-assistant"))
            body = _log_body(msg.text)
            widgets.append(Static(label, classes=f"log-role {css}"))
            widgets.append(body.widget)
            bodies.append(body)
            index += 1
            continue

        end = index
        while end < len(messages) and messages[end].role in _TOOL_ROLES:
            end += 1
        run = messages[index:end]
        index = end

        calls = [_tool_widget(call, result) for call, result in _pair_results(run)]
        if sum(1 for m in run if m.role == "tool_use") > 1:
            outer = _tool_collapsible(
                _tool_run_title(run),
                *[widget for widget, _ in calls],
                collapsed=True,
                classes="log-tool log-tool-run",
            )
            widgets.append(outer)
            # A body inside a run is hidden twice over, so it records both folds.
            bodies.extend(
                replace(body, folds=body.folds + (outer,))
                for _, call_bodies in calls
                for body in call_bodies
            )
        else:
            widgets.extend(widget for widget, _ in calls)
            bodies.extend(body for _, call_bodies in calls for body in call_bodies)
    return widgets, bodies


def _is_fork_worktree(worktree: Path) -> bool:
    """Whether this worktree was created by forking another session."""
    return bool(read_session_meta(worktree).get("forked_from_session_id"))


class ClaudeData(NamedTuple):
    """Transcript data for a project's root and worktrees."""

    path_to_latest: dict[str, ClaudeSession]
    root_sessions: list[ClaudeSession]
    # Every parsed transcript, by session id — so a row whose conversation is
    # known can find it even when it is not its directory's latest.
    by_id: dict[str, ClaudeSession]


def _get_claude_sessions(
    project_root: Path | None,
    worktrees: list[Path],
    extra: Iterable[Path] = (),
) -> ClaudeData:
    """Fetch Claude sessions for the project root and worktree paths.

    `extra` adds directories that are neither — a chat's scratch directory —
    whose transcripts the home screen still has rows for.
    """
    path_to_latest: dict[str, ClaudeSession] = {}
    root_sessions: list[ClaudeSession] = []
    by_id: dict[str, ClaudeSession] = {}

    if project_root is not None:
        root_sessions = get_sessions_for_path(project_root)
        if root_sessions:
            path_to_latest[str(project_root)] = root_sessions[0]
        by_id.update((cs.session_id, cs) for cs in root_sessions)

    for wt in worktrees:
        wt_sessions = get_sessions_for_path(wt)
        if wt_sessions:
            path_to_latest[str(wt)] = wt_sessions[0]
        by_id.update((cs.session_id, cs) for cs in wt_sessions)

    for path in extra:
        if str(path) in path_to_latest:
            continue
        sessions = get_sessions_for_path(path)
        if sessions:
            path_to_latest[str(path)] = sessions[0]
        by_id.update((cs.session_id, cs) for cs in sessions)

    return ClaudeData(path_to_latest, root_sessions, by_id)


def _live_claude() -> dict[str, live.LiveSession]:
    """Claude Code's registry entry for each tmux session running claude.

    Says which conversation it is writing (it follows a `/clear`, which a
    recorded id does not) and what it is doing right now (`status`).
    """
    return {
        entry.tmux_session: entry
        for entry in live.list_live_sessions()
        if entry.tmux_session
    }


# Claude Code's registry `status` for a running session, as a row state. It is
# what the process is doing *now*, which a transcript can only guess at: a
# `tool_use` with no result yet reads the same whether the tool is running or
# waiting for permission (verified: a permission prompt is `waiting`). Other
# values (`shell`, …) fall back to the transcript.
_REGISTRY_STATES = {
    "busy": SessionState.WORKING,
    "waiting": SessionState.WAITING_FOR_TOOL_APPROVAL,
    "idle": SessionState.WAITING_FOR_USER,
}


CSS = """\
Screen {
    background: $surface;
}

#main {
    width: 100%;
    height: 100%;
    padding: 1 2;
}

#home-panel {
    height: 1fr;
}

#home-panel .section-label {
    text-style: bold;
    margin-bottom: 0;
}

#home-search {
    margin-bottom: 1;
}

#home-list {
    height: 1fr;
}

#search-panel {
    height: 1fr;
    padding: 1 2;
    border: round $primary;
}

#search-panel .form-label {
    margin-bottom: 1;
    text-style: bold;
}

#search-status {
    color: $text-muted;
    height: 1;
    margin-bottom: 1;
}

#search-results {
    height: 1fr;
}

#search-results > ListItem {
    padding: 0 2;
    margin-bottom: 1;
}

#search-results:focus > ListItem.--highlight {
    background: $accent;
}

#home-list > ListItem {
    padding: 0 2;
}

#messages-panel {
    height: 1fr;
    padding: 1 2;
    border: round $primary;
}

#messages-panel .form-label, #message-detail .form-label {
    margin-bottom: 1;
    text-style: bold;
}

#messages-list {
    height: 1fr;
}

#messages-list > ListItem {
    padding: 0 2;
    margin-bottom: 1;
}

#messages-list:focus > ListItem.--highlight {
    background: $accent;
}

#message-detail {
    height: 1fr;
    padding: 1 2;
    border: round $primary;
}

#message-detail .message-body {
    margin: 1 0;
    padding: 0 1;
    border-left: thick $accent;
}

#chat-location-panel {
    height: 1fr;
    padding: 1 2;
    border: round $primary;
}

#chat-location-panel .form-label {
    margin-bottom: 1;
    text-style: bold;
}

#chat-location-status {
    color: $text-muted;
    height: 1;
}

#chat-location-list {
    height: 1fr;
}

#chat-location-list > ListItem {
    padding: 0 2;
}

#chat-location-list:focus > ListItem.--highlight {
    background: $accent;
}

#home-list:focus > ListItem.--highlight {
    background: $accent;
}

.separator-item {
    color: $text-muted;
    height: 1;
}

/* The first prompt under a home-screen row (`p`). Indented past the status
   icon so it reads as belonging to the row above. */
.session-prompt {
    color: $text-muted;
    padding-left: 3;
}

#home-list.prompt-line .session-prompt {
    text-wrap: nowrap;
    text-overflow: ellipsis;
}

#create-panel {
    height: auto;
    padding: 1 2;
    border: round $primary;
}

#create-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#create-panel Input {
    margin-bottom: 1;
}

#branch-list {
    height: auto;
    max-height: 6;
    margin-bottom: 1;
}

#branch-list:focus > ListItem.--highlight {
    background: $accent;
}

#fork-branch-list {
    height: auto;
    max-height: 6;
    margin-bottom: 1;
}

#fork-branch-list:focus > ListItem.--highlight {
    background: $accent;
}

#branch-picker-list {
    height: auto;
    max-height: 16;
    margin-bottom: 1;
}

#branch-picker-list:focus > ListItem.--highlight {
    background: $accent;
}

#conflict-panel {
    height: auto;
    padding: 1 2;
    border: round $warning;
}

#conflict-panel .form-label {
    margin-bottom: 1;
    text-style: bold;
}

#conflict-list {
    height: auto;
    max-height: 6;
}

#conflict-list:focus > ListItem.--highlight {
    background: $accent;
}

.hint {
    color: $text-muted;
    margin-top: 1;
}

#log-panel {
    height: 1fr;
    padding: 1 2;
    border: round $primary;
}

/* The messages scroll; the header, search box and hint stay put. */
#log-messages {
    height: 1fr;
}

#log-search {
    margin-bottom: 1;
}

#log-raw-warning {
    color: $warning;
    height: auto;
    margin-bottom: 1;
}

#log-search-status {
    color: $text-muted;
    height: auto;
    margin-bottom: 1;
}

/* The match `n`/`N` last landed on, so it is findable in a dense body. */
.log-match-current {
    background: $accent 30%;
}

#log-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#log-panel .session-info {
    color: $text-muted;
    margin-bottom: 1;
}

.log-role {
    text-style: bold;
    margin-top: 1;
}

.log-user {
    color: $success;
}

.log-assistant {
    color: #a78bfa;
}

.log-thinking {
    color: $text-muted;
}

.log-tool {
    margin-top: 1;
    /* Textual's default Collapsible reserves a bottom pad and a top rule,
       which read as gaps between messages in a transcript. */
    padding: 0;
    border-top: none;
    background: transparent;
}

.log-tool CollapsibleTitle {
    color: $warning;
    padding: 0;
}

.log-tool Contents {
    padding: 0;
    margin: 0 0 0 2;
}

.log-result-heading {
    color: $text-muted;
    margin-top: 1;
}

.log-tool-run > CollapsibleTitle {
    color: $accent;
}

/* Inside an opened run the calls are a list, not separate messages. */
.log-tool-run .log-tool {
    margin-top: 0;
}

.log-body {
    color: $text;
}

#actions-panel {
    height: auto;
    padding: 1 2;
    border: round $primary;
}

#actions-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#actions-panel .session-info {
    color: $text-muted;
    margin-bottom: 1;
}

#session-actions {
    height: auto;
    max-height: 10;
}

#session-actions:focus > ListItem.--highlight {
    background: $accent;
}

#finish-panel {
    height: auto;
    padding: 1 2;
    border: round $warning;
}

#finish-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#finish-panel .branch-status {
    color: $text-muted;
    margin-bottom: 1;
}

#finish-list {
    height: auto;
    max-height: 8;
}

#finish-list:focus > ListItem.--highlight {
    background: $accent;
}

#confirm-panel {
    height: auto;
    padding: 1 2;
    border: round $error;
}

#confirm-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#confirm-panel .warning-text {
    color: $warning;
    margin-bottom: 1;
}

#confirm-list {
    height: auto;
    max-height: 4;
}

#confirm-list:focus > ListItem.--highlight {
    background: $accent;
}

#project-panel {
    height: auto;
    padding: 1 2;
    border: round $primary;
}

#project-panel .form-label {
    margin-bottom: 0;
    text-style: bold;
}

#project-filter {
    margin-bottom: 1;
}

#project-list {
    height: auto;
    max-height: 20;
}

#project-list > ListItem {
    padding: 0 2;
}

#project-list:focus > ListItem.--highlight {
    background: $accent;
}

#bottom-bar {
    dock: bottom;
    height: 2;
}

#version-label {
    height: 1;
    padding: 0 2;
    text-align: right;
    color: $text-muted;
    background: $surface;
}

#bottom-bar Footer {
    dock: initial;
    height: 1;
}

#update-banner {
    height: auto;
    padding: 0 2;
    margin-bottom: 1;
    background: $accent;
    color: $text;
}

#update-banner .hint {
    color: $text-muted;
    margin-top: 0;
}

QuickTerminalPrompt {
    align: center middle;
}

QuickTerminalPrompt > #qt-dialog {
    width: 60;
    height: auto;
    padding: 1 2;
    border: round $primary;
    background: $surface;
}

QuickTerminalPrompt #qt-buttons {
    height: auto;
    align: center middle;
    margin-top: 1;
}

QuickTerminalPrompt Button {
    margin: 0 1;
}

ConfigErrorDialog {
    align: center middle;
}

ConfigErrorDialog > #ce-dialog {
    width: 80;
    max-width: 90%;
    height: auto;
    max-height: 80%;
    padding: 1 2;
    border: round $error;
    background: $surface;
}

ConfigErrorDialog #ce-message {
    height: auto;
    max-height: 20;
    overflow-y: auto;
    margin-top: 1;
}

ConfigErrorDialog #ce-buttons {
    height: auto;
    align: center middle;
    margin-top: 1;
}

LaunchOptionsDialog {
    align: center middle;
}

LaunchOptionsDialog > #lo-dialog {
    width: 90;
    max-width: 95%;
    height: auto;
    padding: 1 2;
    border: round $accent;
    background: $surface;
}

LaunchOptionsDialog #lo-input {
    margin-top: 1;
}

LaunchOptionsDialog #lo-error {
    color: $error;
    height: auto;
}
"""


class PagingListView(ListView):
    """A `ListView` whose PageUp/PageDown/Home/End move the highlight.

    Textual's `ListView` only binds up/down/enter, so the paging keys fall
    through to the scroll container: the view moves but the highlight stays
    put, and the next arrow key scrolls straight back to it. Here they move
    the highlight instead, and the view follows it.

    How far a page moves comes from `page_step` (see `paging.py`), shared by
    every list in the app: `SessionApp` loads it from the global config.
    """

    page_step: ClassVar[PageStep] = DEFAULT_PAGE_STEP

    BINDINGS = [
        Binding("pageup", "page_cursor(-1)", "Page up", show=False),
        Binding("pagedown", "page_cursor(1)", "Page down", show=False),
        Binding("home", "edge_cursor(-1)", "First", show=False),
        Binding("end", "edge_cursor(1)", "Last", show=False),
    ]

    def _nearest_enabled(self, index: int, direction: int) -> int | None:
        """The enabled row at `index`, else the nearest one, preferring `direction`."""
        nodes = self._nodes
        for step in (direction, -direction):
            probe = index
            while 0 <= probe < len(nodes):
                if not nodes[probe].disabled:
                    return probe
                probe += step
        return None

    def action_page_cursor(self, direction: int) -> None:
        """Move the highlight by `page_step`: a share of the viewport, or N rows."""
        nodes = self._nodes
        if not nodes:
            return
        if self.index is None:
            self.action_edge_cursor(direction)
            return
        step = self.page_step
        index = self.index
        if step.kind == "rows":
            moved = 0
            while moved < step.amount and 0 <= index + direction < len(nodes):
                index += direction
                moved += 1
        else:
            # Rows can be taller than one line (search results carry
            # snippets), so count rows until their heights fill the share of
            # the viewport.
            viewport = max(self.scrollable_content_region.height, 1)
            page = max(viewport * step.amount // 100, 1)
            covered = 0
            while 0 <= index + direction < len(nodes):
                covered += max(nodes[index + direction].outer_size.height, 1)
                if covered > page:
                    break
                index += direction
        if index == self.index:
            # Viewport too small to hold another row: still make progress.
            index = max(0, min(len(nodes) - 1, index + direction))
        target = self._nearest_enabled(index, direction)
        if target is not None:
            self.index = target

    def action_edge_cursor(self, direction: int) -> None:
        """Move the highlight to the first (-1) or last (1) selectable row."""
        if not self._nodes:
            return
        start = 0 if direction < 0 else len(self._nodes) - 1
        target = self._nearest_enabled(start, -direction)
        if target is not None:
            self.index = target


class QuickTerminalPrompt(ModalScreen[bool]):
    BINDINGS = [
        Binding("escape", "answer_no", show=False),
        Binding("y", "answer_yes", show=False),
        Binding("n", "answer_no", show=False),
    ]

    def __init__(self, key: str) -> None:
        super().__init__()
        self._key = key
        self._key_label = _friendly_key_label(key)

    def compose(self) -> ComposeResult:
        yield Container(
            Label("Enable quick terminal shortcut?", classes="form-label"),
            Static(""),
            Static(
                f"Press {self._key_label} in any tmux session to toggle a 30% "
                "bottom terminal pane. This installs a global tmux binding "
                "that applies to every tmux session on this machine. You "
                "can change this later from the home screen.",
            ),
            Horizontal(
                Button(f"Yes ({self._key_label})", id="qt-yes", variant="primary"),
                Button("No thanks", id="qt-no"),
                id="qt-buttons",
            ),
            id="qt-dialog",
        )

    def on_mount(self) -> None:
        self.query_one("#qt-yes", Button).focus()

    @on(Button.Pressed, "#qt-yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#qt-no")
    def _no(self) -> None:
        self.dismiss(False)

    def action_answer_yes(self) -> None:
        self.dismiss(True)

    def action_answer_no(self) -> None:
        self.dismiss(False)


class ConfigErrorDialog(ModalScreen[None]):
    """Modal shown at startup when `.fujimoto.yaml` or the global config is invalid."""

    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("enter", "close", show=False),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        yield Container(
            Label("[bold red]⚠ fujimoto config is invalid[/]", markup=True),
            # markup=False: validation text can contain brackets that aren't markup.
            Static(self._message, markup=False, id="ce-message"),
            Label(
                "The invalid file will be skipped until this is fixed.",
                classes="hint",
            ),
            Horizontal(
                Button("OK", id="ce-ok", variant="primary"),
                id="ce-buttons",
            ),
            id="ce-dialog",
        )

    def on_mount(self) -> None:
        self.query_one("#ce-ok", Button).focus()

    @on(Button.Pressed, "#ce-ok")
    def _ok(self) -> None:
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


# Linked from the launch options dialog. Textual captures the mouse, so the
# click is handled as an action that calls `App.open_url`.
CLAUDE_CLI_FLAGS_URL = "https://code.claude.com/docs/en/cli-reference#cli-flags"


class LaunchOptionsDialog(ModalScreen["tuple[str, ...] | None"]):
    """Edit the extra `claude` arguments for one launch.

    Pre-filled with the options the launch would otherwise use, so editing is
    the common case and retyping is not. Dismisses with the parsed arguments
    (an empty tuple is a deliberate "no options"), or None on Escape, which
    cancels the launch rather than falling back to the defaults.
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(
        self,
        title: str,
        resolved: launch_options.Resolved,
        *,
        editing: bool = False,
        default_model: launch_options.DefaultModel | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._resolved = resolved
        self._default_model = default_model
        # Opened from the session menu: Enter saves without launching.
        self._editing = editing

    def compose(self) -> ComposeResult:
        yield Container(
            Label(f"Launch options — {self._title}", classes="form-label"),
            Static(
                f"[dim]Extra claude CLI arguments, e.g. "
                f"--plugin-dir ./plugins. Current: "
                f"{self._resolved.source.label}.[/]",
                markup=True,
            ),
            Static(
                "[dim]See the [/][@click=screen.open_docs][u]claude CLI flags "
                "reference[/u][/] [dim](click to open)[/]",
                markup=True,
                id="lo-docs",
            ),
            Static(self._model_hint(), id="lo-model"),
            Input(
                value=launch_options.render(self._resolved.args),
                placeholder="--plugin-dir ./plugins",
                select_on_focus=False,
                id="lo-input",
            ),
            Static("", id="lo-error"),
            Static(
                "[dim]Enter saves these for later launches of this session · "
                "empty for none · Esc cancels[/]"
                if self._editing
                else "[dim]Enter launches and saves these for later launches of "
                "this session · empty for none · Esc cancels[/]",
                markup=True,
                classes="hint",
            ),
            id="lo-dialog",
        )

    def _model_hint(self) -> Content:
        default = self._default_model
        if default is None or default.model is None:
            text = (
                "No default model set: claude uses the last /model choice. "
                "Set one with `fujimoto config set --global model …`."
            )
        else:
            text = (
                f"Default model: {default.model} ({default.source.label}), "
                "added unless these options set --model."
            )
        # Content, not markup: the model name comes from a config file.
        return Content.assemble((text, "dim"))

    def on_mount(self) -> None:
        box = self.query_one("#lo-input", Input)
        box.focus()
        box.cursor_position = len(box.value)

    @on(Input.Submitted, "#lo-input")
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        try:
            args = launch_options.parse(event.value)
        except launch_options.LaunchOptionsError as exc:
            # Content, not markup: the message quotes what the user typed.
            self.query_one("#lo-error", Static).update(
                Content(f"Can't parse these options: {exc}")
            )
            return
        self.dismiss(args)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_open_docs(self) -> None:
        # App has `open_url` but no matching action, so a markup `@click`
        # can't call it directly.
        debug.log("tui.launch_options_docs")
        self.app.open_url(CLAUDE_CLI_FLAGS_URL)


class PromptMode(StrEnum):
    """How much of each session's first prompt the home screen shows (`p`)."""

    OFF = "off"
    LINE = "line"
    FULL = "full"

    def next(self) -> "PromptMode":
        """The mode `p` moves to: off → first line → full → off."""
        modes = list(PromptMode)
        return modes[(modes.index(self) + 1) % len(modes)]


def _prompt_text(prompt: str | None, mode: PromptMode) -> str | None:
    """The part of `prompt` a home row shows in `mode`, or `None` for no line.

    `LINE` is the first non-blank line; the row's CSS clips it to one screen
    line with an ellipsis, since the width is only known at render time.
    """
    if mode is PromptMode.OFF or not prompt or not prompt.strip():
        return None
    if mode is PromptMode.LINE:
        return next(line.strip() for line in prompt.splitlines() if line.strip())
    return prompt.strip()


def _session_row(label_text: str, item_id: str, prompt: str | None) -> ListItem:
    """A home-screen session row: its label, plus the prompt line if any.

    The prompt is transcript text, so it reaches the widget as `Content` —
    never markup (see the `Content.assemble` gotcha in docs/dev/gotchas.md).
    """
    children: list[Widget] = [Label(label_text, markup=True)]
    if prompt is not None:
        children.append(Static(Content(prompt), classes="session-prompt"))
    return ListItem(*children, id=item_id)


@dataclass
class SessionInfo:
    name: str
    session_type: str  # "worktree", "direct", "chat", "adhoc", or "claude"
    project: str
    path: Path
    tmux_session: str
    is_active: bool
    branch: str
    # Not running, but the user never terminated it through fujimoto — so it
    # is still theirs to come back to, and `stop_kind` says how it got here:
    # parked, stopped, or recovered (nobody told fujimoto, so something outside
    # it took the session away). `None` means there is no open record: the
    # session is live, or it is an inactive worktree nobody claims.
    stop_kind: StopKind | None = field(default=None)
    claude_session_id: str | None = field(default=None)
    claude_state: SessionState | None = field(default=None)
    is_fork: bool = field(default=False)

    @property
    def is_stopped(self) -> bool:
        """Has an open record but no live tmux session, whatever ended it."""
        return not self.is_active and self.stop_kind is not None


# Widgets on which Shift+Enter / `o` means "launch this, but ask for options":
# every list or box whose Enter leads (perhaps via further steps) to a launch.
_LAUNCH_OPTION_WIDGETS = frozenset(
    {
        "home-list",
        "session-actions",
        "resume-picker",
        "title-input",
        "branch-list",
        "branch-picker-list",
        "branch-filter",
        "conflict-list",
        "direct-title-input",
        "chat-title-input",
        "chat-location-list",
        "fork-title-input",
        "fork-branch-list",
        "fork-picker",
    }
)


class LaunchTarget(NamedTuple):
    """What `main()` should launch once the TUI exits.

    `resume_session_id` means "resume this conversation in place". A fork is
    described instead by `forked_from_session_id` (the *parent's* conversation)
    plus `forked_from_worktree` (where that conversation was running) — for a
    fork, `working_dir` is the newly created worktree, so the two ideas cannot
    share a field. A non-None `forked_from_session_id` is what marks a launch
    as a fork; there is no separate boolean.
    """

    project: str
    working_dir: Path
    tmux_name: str | None
    session_type: str
    resume_session_id: str | None = None
    forked_from_session_id: str | None = None
    forked_from_worktree: Path | None = None
    # Launch options chosen in the dialog for *this* launch, which `main()`
    # also saves as the session's options. None means "not asked" — use
    # whatever is saved, inherited or configured (`launch_options.resolve`).
    claude_args: tuple[str, ...] | None = None
    # `fujimoto new` only: the id to give a *new* claude conversation
    # (`--session-id`) and its first message. Neither is saved or replayed.
    session_id: str | None = None
    prompt: str | None = None
    # `fujimoto resume` only. `extra_args` are added after the launch options
    # for this launch and never saved (the automatic `--name`), so they cannot
    # replace a session's chosen options. `fork_in_place` resumes
    # `resume_session_id` with `--fork-session` in its own directory, unlike a
    # worktree fork. `parent_session` is a peer address for the system prompt,
    # for sessions with no `meta.json` to remember it in.
    extra_args: tuple[str, ...] = ()
    fork_in_place: bool = False
    parent_session: str | None = None


class SessionApp(App):
    TITLE = "Session Manager"
    CSS = CSS
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("escape", "go_back", "Back", show=True),
        Binding("d", "dismiss_update", "Dismiss update", show=False),
        # `/` means two different things, so it is two bindings on one key —
        # `check_action` disables whichever doesn't apply, and Textual falls
        # through to the next binding for the key. One action with a switch
        # inside it could not give the footer a per-view label.
        Binding("slash", "search", "Filter", show=True),
        Binding("slash", "log_search", "Search", show=True),
        Binding("s", "session_search", "Search transcripts", show=True),
        Binding("r", "refresh", "Refresh", show=True),
        Binding("p", "cycle_prompt_mode", "Prompts", show=True),
        Binding("b", "show_messages", "Messages", show=True),
        # Mode toggles for the transcript search and the log viewer's own. They
        # have to fire while the query Input holds focus, so they are Ctrl
        # chords (which Input leaves alone) rather than plain letters — and
        # unlike a plain letter, Textual still shows a chord in the footer with
        # the box focused, which is exactly when you want to see them.
        # `check_action` confines them to the views they act on.
        Binding("ctrl+r", "toggle_search_regex", "Regex", show=True),
        Binding("ctrl+t", "toggle_search_mode", "Raw/text", show=True),
        # Ctrl+I is the same byte as Tab in a legacy terminal; it only arrives
        # distinctly under the kitty keyboard protocol, which Textual requests.
        Binding("ctrl+i", "toggle_search_case", "Match case", show=True),
        # Session-log viewer only: step through the `/` matches. Plain letters
        # are safe here because the query Input swallows them while it has
        # focus, and `check_action` hides both outside the viewer.
        Binding("n", "log_next_match", "Next match", show=True),
        Binding("N", "log_prev_match", "Previous match", show=True),
        # Shift+Enter only arrives as its own key under the kitty keyboard
        # protocol; a legacy terminal sends a plain Enter. `o` is the fallback
        # that works everywhere — on a list, since an Input would type it.
        Binding(
            "shift+enter,o",
            "launch_with_options",
            "Launch with options",
            key_display="⇧↵/o",
            show=True,
        ),
    ]

    def __init__(
        self,
        pending_fork: Path | None = None,
        pending_close: LaunchTarget | None = None,
    ) -> None:
        super().__init__()
        # Set when an in-session `Ctrl-A f` detached to hand the fork over to
        # the TUI; the home screen then opens straight onto the fork flow.
        self._pending_fork: Path | None = pending_fork
        # Set when an in-session `Ctrl-A x` detached to ask whether the session
        # should be terminated or merely stopped. Carries enough to re-attach
        # if the user cancels.
        self._pending_close: LaunchTarget | None = pending_close
        self._pending_close_target: LaunchTarget | None = None
        self._project_cwd: Path | None = None
        self._project_name: str = ""
        self._current_branch: str = ""
        # What the project root (the main clone) has checked out — not the
        # cwd's branch, which differs when fujimoto runs from a worktree.
        self._root_branch: str = ""
        self._default_branch: str = ""
        self._active_sessions: set[str] = set()
        self._title_value: str = ""
        self._base_branch: str = ""
        self._start_point: str = ""
        self._worktree_path: Path | None = None
        self._launch_target: LaunchTarget | None = None
        # Set by Shift+Enter / `o`: the next launch from this flow asks for
        # launch options first. Survives the steps between (a branch list, a
        # conversation picker) and is dropped on returning home.
        self._launch_options_armed: bool = False
        self._project_root: Path | None = None
        self._existing_worktrees: list[Path] = []
        self._session_map: dict[str, SessionInfo] = {}
        # Sessions the user still considers open, keyed by tmux name. Loaded
        # once per `_init_git_info` rather than per render, so search keystrokes
        # don't re-read the cache file.
        self._open_sessions: dict[str, session_state.SessionRecord] = {}
        # This project's chats by name, open or closed (`chats.py`), loaded
        # with the records; a chat with no record and no tmux session is a
        # *previous* one.
        self._chat_metas: dict[str, chats.ChatMeta] = {}
        self._available_projects: list[Path] = []
        self._project_dir_paths: dict[str, Path] = {}
        self._selected_session: SessionInfo | None = None
        self._finish_action: str = ""
        self._branch_picker_names: dict[str, str] = {}
        self._poll_timer: object | None = None
        # tmux session → the conversation its claude is writing, from Claude
        # Code's live registry; refreshed alongside `_claude_cache`.
        self._live_claude: dict[str, live.LiveSession] = {}
        self._resume_sessions: list[ClaudeSession] = []
        self._log_sessions: list[ClaudeSession] = []
        # Fork state. `_fork_source` being set is what turns the shared create
        # flow into a fork; both are cleared when entering the plain create
        # flow so a cancelled fork can't leak into the next worktree.
        self._forking: bool = False
        self._fork_sessions: list[ClaudeSession] = []
        self._fork_source: ClaudeSession | None = None
        self._fork_parent_path: Path | None = None
        self._update_banner_version: str | None = None
        self._on_home: bool = False
        # How much of each session's first prompt the home rows show (`p`).
        # Deliberately not persisted: every TUI appearance starts at OFF.
        self._prompt_mode: PromptMode = PromptMode.OFF
        # Home-screen search. `_searching` is whether the search box is armed
        # (visible/focused); `_search_query` is the live filter, which stays
        # applied after Enter hands focus back to the list.
        self._searching: bool = False
        self._search_query: str = ""
        # Parsed Claude transcript data for the home screen, memoized so a `/`
        # keystroke re-filters rows instead of re-reading every JSONL log.
        self._claude_cache: ClaudeData | None = None
        # `.fujimoto/meta.json` is read once per worktree per app run rather
        # than once per rendered row.
        self._fork_marker_cache: dict[Path, bool] = {}
        # Where each inferred "direct" session is really running, and on what
        # branch. Resolving it runs subprocesses, and `_build_home_items` runs
        # on every `/` keystroke, so it is memoized like `_claude_cache`.
        self._direct_cwd_cache: dict[str, tuple[Path, str]] = {}
        # `_location_name` per (session type, path); same lifetime.
        self._location_cache: dict[tuple[str, Path], str] = {}
        # Creation time (epoch seconds) per worktree/session directory, used to
        # order every home-screen section newest-first. Filled by
        # `_init_git_info` because it is one `stat` per directory.
        self._creation_times: dict[str, float] = {}
        # -- Broadcast/message log (`b`) --
        self._on_messages: bool = False
        self._on_message_detail: bool = False
        self._message_rows: list[broadcast.StatusRow] = []
        self._message_selected: int | None = None
        # -- Transcript search (`s`) --
        self._on_search: bool = False
        self._transcript_query: str = ""
        self._transcript_regex: bool = False
        # Message text rather than raw: it is the quieter of the two (no JSON
        # keys, uuids or tool noise) and measurably the faster, since the files
        # it has to parse are only the ones that survive the whole-file reject.
        # `ctrl+t` reaches raw, and the choice then sticks for the session.
        self._transcript_mode: ContentMode = ContentMode.TEXT
        self._transcript_case_sensitive: bool = False
        # Bumped for every scan started; batches arriving from a superseded
        # worker carry a stale token and are dropped.
        self._search_token: int = 0
        self._search_debounce: Timer | None = None
        self._search_hits: list[SearchHit] = []
        self._search_result_map: dict[str, SessionInfo] = {}
        # Set when the session-actions menu was opened from a search result, so
        # Cancel/Escape returns to the results instead of the home screen.
        self._actions_from_search: bool = False
        # -- New chat: title, then where it runs --
        self._chat_title: str = ""
        self._on_chat_location: bool = False
        # Item id → directory for the location rows on screen; `None` is the
        # scratch-dir row, created only once it is chosen.
        self._chat_locations: dict[str, Path | None] = {}
        # "name" (`/`) filters worktrees by name; "text" (`s`) by what their
        # transcripts say. `_chat_text_matches` is None until a text scan has
        # answered for the current query.
        self._chat_filter_mode: str = "name"
        self._chat_filter_query: str = ""
        self._chat_text_matches: set[Path] | None = None
        self._chat_search_token: int = 0
        self._chat_debounce: Timer | None = None
        self._chat_refresh_lock = asyncio.Lock()
        # Which result row the actions menu was opened from, so backing out
        # lands the highlight there instead of at the top of the list.
        self._search_selected_index: int | None = None

        # -- Session log viewer, and its own `/` search --
        self._on_log: bool = False
        self._log_session: ClaudeSession | None = None
        self._log_messages: list[TranscriptMessage] = []
        # Set together when `read_transcript` fails on a shape it doesn't know:
        # the log's lines as written, and what went wrong. `_log_parse_error`
        # being non-None is what puts the viewer in raw mode.
        self._log_raw_lines: list[str] = []
        self._log_parse_error: str | None = None
        # `_log_searching` is whether the query box is armed; `_log_query` is
        # what is highlighted. Regex/case mirror the transcript-search toggles
        # but are tracked separately, since the two views are used differently.
        self._log_searching: bool = False
        self._log_query: str = ""
        self._log_regex: bool = False
        self._log_case_sensitive: bool = False
        self._log_error: str | None = None
        # Every highlightable body in the open transcript, in document order.
        # Searching updates these in place — the viewer is never rebuilt for a
        # query, which is what a half-second render would otherwise cost.
        self._log_bodies: list[LogBody] = []
        # The spans last applied to each body, so a rescan only repaints what
        # actually changed rather than every body in the transcript.
        self._log_spans: list[Spans] = []
        # The subset currently matching, plus which one `n`/`N` is sitting on.
        self._log_matches: list[Static] = []
        self._log_match_index: int = -1
        self._log_debounce: Timer | None = None
        # Same role as `_search_token`: a scan's result can land after the query
        # has moved on, so the handler checks generation rather than trusting
        # worker cancellation.
        self._log_search_token: int = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield VerticalScroll(id="main")
        yield Vertical(
            Static(f"fujimoto v{get_version()}", id="version-label"),
            Footer(),
            id="bottom-bar",
        )

    async def on_mount(self) -> None:
        try:
            if not is_tmux_installed():
                await self._show_tmux_install()
                return
            self._init_git_info()
            self._load_page_step()
            self._start_update_check()
            await self._show_home()
            await self._open_pending_fork()
            await self._open_pending_close()
            config_error = self._project_config_error()
            if config_error is not None:
                self.push_screen(ConfigErrorDialog(config_error))
            if load_settings().quick_terminal_enabled is None and quick_terminal_key():
                self._prompt_quick_terminal()
        except (ConfigError, GitError) as e:
            debug.log_exception("tui.mount_failed", e)
            await self._show_error(str(e))

    def _load_page_step(self) -> None:
        """Apply the `page_step` global config key to every `PagingListView`.

        Read at startup and on refresh (`r`), never while rendering. An
        invalid config falls back to the default; the config error dialog
        already reports it.
        """
        try:
            raw = load_global_config().page_step
        except ConfigError:
            raw = None
        step = DEFAULT_PAGE_STEP if raw is None else parse_page_step(raw)
        PagingListView.page_step = step
        debug.log("tui.page_step", page_step=str(step), configured=raw is not None)

    def _start_update_check(self) -> None:
        def _run() -> None:
            try:
                latest, notify = check_for_update(get_version())
            except Exception:  # noqa: BLE001
                return
            if notify and latest is not None:
                self.call_from_thread(self._on_update_available, latest)

        threading.Thread(target=_run, daemon=True).start()

    def _on_update_available(self, latest: str) -> None:
        self._update_banner_version = latest
        if self._on_home:
            self.run_worker(self._show_home(), exclusive=True)

    async def action_dismiss_update(self) -> None:
        if not self._update_banner_version or not self._on_home:
            return
        dismiss_update_version(self._update_banner_version)
        self._update_banner_version = None
        await self._show_home()

    def _init_git_info(self) -> None:
        cwd = self._project_cwd
        self._project_name = get_project_name(cwd)
        root = get_project_root(cwd)
        self._project_root = root
        self._current_branch = get_current_branch(cwd)
        self._root_branch = _session_branch(root)
        self._default_branch = get_default_branch(cwd)
        self._active_sessions = set(list_project_sessions(self._project_name))
        self._open_sessions = session_state.prune()
        self._chat_metas = {m.name: m for m in chats.prune(self._project_name)}
        # A different project means different transcripts and worktrees.
        self._claude_cache = None
        self._fork_marker_cache = {}
        self._direct_cwd_cache = {}
        self._location_cache = {}
        self._available_projects = list_projects()
        self.sub_title = self._project_name
        set_terminal_title(_session_manager_title(self._project_name))
        debug.log(
            "tui.git_info",
            cwd=debug.rp(cwd) if cwd else "none",
            project=debug.rv(self._project_name),
            root=debug.rp(self._project_root),
            current_branch=debug.rref(self._current_branch),
            root_branch=debug.rref(self._root_branch),
            default_branch=debug.rref(self._default_branch),
            active_sessions=len(self._active_sessions),
            projects=len(self._available_projects),
        )

        self._existing_worktrees = []
        try:
            project_dir = get_project_worktrees_dir(
                self._project_name, self._project_root
            )
            if project_dir.exists():
                self._existing_worktrees = [
                    d for d in project_dir.iterdir() if d.is_dir()
                ]
        except ConfigError:
            pass

        # One stat per worktree and per open-session directory, so the render
        # path can order rows without touching the disk. Records carry their
        # own `created` stamp; the directory time is the fallback for the ones
        # written before that field existed, and for worktrees with no record.
        self._creation_times = {}
        record_paths = [r.path for r in self._open_sessions.values()]
        for path in [*self._existing_worktrees, *record_paths]:
            key = str(path)
            if key not in self._creation_times:
                self._creation_times[key] = _creation_time(path)
        self._existing_worktrees.sort(key=self._order_key_for_path, reverse=True)
        debug.log(
            "tui.creation_times",
            resolved=sum(1 for t in self._creation_times.values() if t),
            unknown=sum(1 for t in self._creation_times.values() if not t),
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide bindings that don't apply to the view on screen.

        The footer is the only place most of these keys are advertised, so a
        binding that silently does nothing here (`s` in the log viewer, `n`
        anywhere else) is worse than absent. Note the polarity: Textual treats
        `False` as "hide entirely" and `None` as "show, greyed out" — hiding is
        what we want, so this returns `False`, never `None`.
        """
        if action == "search":
            return self._on_home or self._on_chat_location
        if action == "log_search":
            return self._on_log
        if action == "session_search":
            return self._on_home or self._on_chat_location
        if action == "refresh":
            # `action_refresh` already no-ops off the home screen; this is so
            # the footer stops offering it there.
            return self._on_home
        if action == "cycle_prompt_mode":
            return self._on_home
        if action == "show_messages":
            return self._on_home
        if action in ("log_next_match", "log_prev_match"):
            return self._on_log and bool(self._log_matches)
        if action in ("toggle_search_regex", "toggle_search_case"):
            return self._on_search or self._on_log
        if action == "toggle_search_mode":
            return self._on_search
        if action == "launch_with_options":
            focused = self.focused
            return focused is not None and focused.id in _LAUNCH_OPTION_WIDGETS
        return True

    async def action_launch_with_options(self) -> None:
        """Select the focused item like Enter, but ask for launch options."""
        focused = self.focused
        if focused is None or focused.id not in _LAUNCH_OPTION_WIDGETS:
            return
        self._launch_options_armed = True
        debug.log("tui.launch_options_armed", widget=debug.rid(focused.id))
        if isinstance(focused, ListView):
            focused.action_select_cursor()
        elif isinstance(focused, Input):
            await focused.action_submit()

    def _launch(self, target: LaunchTarget) -> None:
        """Hand `target` to `main()`, asking for launch options if armed."""
        if not self._launch_options_armed:
            self._launch_target = target
            self.exit()
            return
        self._launch_options_armed = False
        name = target.tmux_name or session_name(target.project, target.working_dir.name)
        if name in self._active_sessions:
            # Options belong to a claude process, and this one is running.
            self.notify(
                "Session is already running — stop it to relaunch with options.",
                severity="warning",
            )
            self._launch_target = target
            self.exit()
            return
        resolved = launch_options.resolve(
            target.working_dir,
            name,
            target.resume_session_id,
            parent_dir=target.forked_from_worktree,
            parent_session_id=target.forked_from_session_id,
        )
        display = name.split("/", 1)[1] if "/" in name else name

        def chosen(args: tuple[str, ...] | None) -> None:
            if args is None:
                debug.log("tui.launch_options", outcome="cancelled")
                return
            debug.log("tui.launch_options", outcome="launch", count=len(args))
            self._launch_target = target._replace(claude_args=args)
            self.exit()

        self.push_screen(
            LaunchOptionsDialog(
                display,
                resolved,
                default_model=self._default_model_for(target.working_dir),
            ),
            chosen,
        )

    async def _clear_main(self) -> None:
        self._stop_polling()
        self._stop_transcript_search()
        self._stop_log_search()
        self._stop_chat_location()
        self._on_home = False
        self._on_messages = False
        self._on_message_detail = False
        main = self.query_one("#main")
        await main.remove_children()
        self.refresh_bindings()

    def _stop_log_search(self) -> None:
        """Leave the log viewer: drop the body list and cancel any pending scan.

        The bodies are live widgets, so holding them past a teardown would pin a
        removed subtree and let `n` scroll to something no longer mounted. The
        token is bumped before the cancel, so a scan already handed back to the
        event loop is stale from the moment the decision is made.
        """
        self._on_log = False
        self._log_bodies = []
        self._log_spans = []
        self._log_matches = []
        self._log_match_index = -1
        if self._log_debounce is not None:
            self._log_debounce.stop()
            self._log_debounce = None
        self._log_search_token += 1
        self.workers.cancel_group(self, "log-search")

    def _stop_transcript_search(self) -> None:
        """Leave the search view: cancel the scan and any pending debounce.

        Bumping the token as well as cancelling means a batch already queued on
        the event loop is dropped rather than mounted into a view that has gone.
        """
        self._on_search = False
        if self._search_debounce is not None:
            self._search_debounce.stop()
            self._search_debounce = None
        self._search_token += 1
        self.workers.cancel_group(self, "transcript-search")

    def _stop_polling(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()  # type: ignore[union-attr]
            self._poll_timer = None

    async def _show_error(self, message: str) -> None:
        await self._clear_main()
        main = self.query_one("#main")
        # Escape the message: error text (e.g. pydantic validation output) can
        # contain brackets that would otherwise be parsed as console markup.
        await main.mount(
            Static(f"[bold red]Error:[/] {escape(message)}", markup=True),
        )

    def _prompt_quick_terminal(self) -> None:
        def _handle(answer: bool | None) -> None:
            if answer is None:
                return
            save_settings(Settings(quick_terminal_enabled=answer))
            if answer:
                enable_quick_terminal_binding()
            self.run_worker(self._refresh_home_settings_row(), exclusive=False)

        self.push_screen(QuickTerminalPrompt(quick_terminal_key()), _handle)

    async def _refresh_home_settings_row(self) -> None:
        """Re-render the home screen so the Settings row reflects the new value."""
        if self._on_home:
            await self._show_home()

    async def _show_tmux_install(self) -> None:
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label("tmux is not installed", classes="form-label"),
                Static("tmux is required to manage sessions."),
                Static(""),
                PagingListView(
                    ListItem(
                        Label(
                            "Install with brew"
                            if sys.platform == "darwin"
                            else (
                                "Show Windows tmux options"
                                if sys.platform == "win32"
                                else "Show install command"
                            )
                        ),
                        id="install-tmux",
                    ),
                    ListItem(Label("Quit"), id="quit-app"),
                    id="tmux-install-list",
                ),
                id="conflict-panel",
            )
        )
        self.query_one("#tmux-install-list").focus()

    # -- Home screen --

    def _project_config_error(self) -> str | None:
        """Validation errors from the global config and `.fujimoto.yaml`, if any."""
        errors: list[str] = []
        try:
            load_global_config()
        except ConfigError as e:
            errors.append(str(e))
        if self._project_root is not None:
            try:
                load_project_config(self._project_root)
            except ConfigError as e:
                errors.append(str(e))
        return "\n\n".join(errors) if errors else None

    async def _show_home(self) -> None:
        await self._clear_main()
        # Back home means the flow that asked for launch options is over.
        self._launch_options_armed = False
        self._on_home = True
        self.refresh_bindings()
        self._claude_cache = None
        main = self.query_one("#main")

        if self._update_banner_version is not None:
            current = get_version()
            await main.mount(
                Container(
                    Label(
                        f"📦 fujimoto v{self._update_banner_version} is available "
                        f"(current v{current})",
                    ),
                    Label("press d to dismiss", classes="hint"),
                    id="update-banner",
                )
            )

        search = Input(
            value=self._search_query,
            placeholder="Type to search sessions...",
            id="home-search",
        )
        # The search box lives on the home screen permanently but is only
        # displayed once `/` arms it, so toggling search never remounts.
        search.display = self._searching
        await main.mount(
            Container(
                search,
                PagingListView(
                    *self._build_home_items(),
                    id="home-list",
                    classes=f"prompt-{self._prompt_mode}",
                ),
                id="home-panel",
            )
        )
        if self._searching:
            self.query_one("#home-search").focus()
        else:
            self.query_one("#home-list").focus()
        self._poll_timer = self.set_interval(3, self._poll_session_states)

    def _order_key(
        self,
        *,
        name: str,
        path: Path | None = None,
        record: session_state.SessionRecord | None = None,
    ) -> tuple[float, tuple[object, ...]]:
        """Sort key placing the most recently created session first.

        Every home-screen group is ordered by this, so a row's position means
        the same thing whether it is running, parked, stopped or recovered. The
        record's `created` stamp is the real creation order (a worktree name
        only carries the *day*); the directory's creation time covers records
        written before that field existed, and worktrees with no record at all;
        the name is the last resort, compared naturally so `direct-10` lands
        after `direct-2`.
        """
        stamp = _parse_created(record.created) if record is not None else 0.0
        if not stamp and path is not None:
            stamp = self._creation_times.get(str(path), 0.0)
        if not stamp and record is not None:
            # Last resort for a record written before `created` existed and
            # with no directory age to borrow — a direct or ad hoc session,
            # whose cwd is usually the repo root and so says nothing about when
            # the session began. `last_seen` is an upper bound rather than the
            # real thing, but it keeps a legacy row interleaved with stamped
            # ones instead of sinking the whole lot to the bottom of the group.
            # It corrects itself the first time the session is relaunched.
            stamp = _parse_created(record.last_seen)
        return (stamp, _natural_key(name))

    def _order_key_for_path(self, path: Path) -> tuple[float, tuple[object, ...]]:
        """`_order_key` for a worktree directory (used to sort them in place)."""
        return self._order_key(
            name=path.name,
            path=path,
            record=self._open_sessions.get(session_name(self._project_name, path.name)),
        )

    def _idle_records(self) -> dict[str, session_state.SessionRecord]:
        """Open records for this project with no live tmux session behind them.

        The user's own stops and parks, plus everything a restart or any other
        out-of-band kill took away. `stop_kind` is what tells the three apart.
        Ad hoc sessions are excluded because they are not project-scoped and so
        never appear on a project's home screen.
        """
        return {
            name: rec
            for name, rec in self._open_sessions.items()
            if name not in self._active_sessions and rec.project == self._project_name
        }

    def _claude_session_data(
        self,
    ) -> ClaudeData:
        """Claude transcript data for the current project, parsed at most once.

        Parsing every log under `~/.claude/projects` costs real time per file,
        and `_build_home_items` runs on every `/` keystroke — so doing the parse
        inline made the filter box visibly lag behind typing. The cache is
        cleared when the home screen is (re)entered or the project changes, and
        refreshed by the 3s state poller; a filter keystroke never invalidates
        it.
        """
        if self._claude_cache is None:
            self._claude_cache = _get_claude_sessions(
                self._project_root, self._existing_worktrees, self._chat_dirs()
            )
            self._live_claude = _live_claude()
        return self._claude_cache

    def _chat_dirs(self) -> list[Path]:
        """Directories of this project's chats outside the root and worktrees."""
        known = {self._project_root, *self._existing_worktrees}
        paths = [
            rec.path
            for rec in self._open_sessions.values()
            if rec.session_type == "chat" and rec.project == self._project_name
        ] + [meta.path for meta in self._chat_metas.values()]
        return list(dict.fromkeys(p for p in paths if p not in known))

    def _claude_for(
        self, tmux_name: str, path: Path, record_id: str | None = None
    ) -> ClaudeSession | None:
        """The conversation behind a home row, for its state and resume id.

        Keyed by directory alone, two sessions in one directory — two root
        sessions, or a chat beside a worktree's own session — would both show
        whichever transcript was written last. So prefer, in order: what
        Claude Code's registry says this tmux session's claude is writing, the
        id fujimoto recorded at launch, and only then the directory's latest.
        """
        data = self._claude_session_data()
        via = "path"
        cs: ClaudeSession | None = None
        entry = self._live_claude.get(tmux_name)
        for source, sid in (
            ("registry", entry.session_id if entry else None),
            ("record", record_id),
        ):
            if sid and (found := data.by_id.get(sid)) is not None:
                via, cs = source, found
                break
        if cs is None:
            cs = data.path_to_latest.get(str(path))
            via = "path" if cs is not None else "none"
        # A running process says what it is doing; the transcript only hints.
        status = entry.status if entry else None
        live_state = _REGISTRY_STATES.get(status or "")
        if cs is not None and live_state is not None and entry is not None:
            if entry.session_id == cs.session_id and cs.state != live_state:
                cs = replace(cs, state=live_state)
        debug.log_once(
            f"claude-for-{tmux_name}",
            "tui.claude_for",
            session=debug.rv(tmux_name),
            via=via,
            claude_session=cs.session_id if cs else "none",
            status=status or "none",
            state=cs.state.value if cs else "none",
        )
        return cs

    def _matching_worktree(self, path: Path) -> Path | None:
        """The project worktree `path` refers to, if it is one.

        Compared with `same_path` because the two sides come from different
        places: worktree paths are listed from the configured root, while a
        path reported by tmux or recorded by Claude is the physical one.
        """
        try:
            path.resolve()
        except OSError:  # pragma: no cover - resolve() rarely fails
            return None
        for wt in self._existing_worktrees:
            if same_path(wt, path):
                return wt
        return None

    def _direct_session_cwd(self, tmux_name: str) -> tuple[Path, str]:
        """The real working directory and branch behind a `direct-N` row.

        A direct row is *inferred* — any active session for the project whose
        name matches no worktree directory — so nothing records where it runs,
        and assuming the repo root was wrong: a resume can leave a `direct-N`
        session sitting in a worktree, and the row then reported the wrong
        directory, the wrong branch and the wrong Claude state. Ask tmux
        instead, falling back to the session record (ignoring a relative `cwd`,
        which older fujimotos wrote for exactly this reason) and only then to
        the project root.
        """
        cached = self._direct_cwd_cache.get(tmux_name)
        if cached is not None:
            return cached

        via = "tmux"
        path = get_session_path(tmux_name)
        if path is None:
            record = self._open_sessions.get(tmux_name)
            if record is not None and record.path.is_absolute():
                path, via = record.path, "record"
        if path is None:
            path = self._project_root or self._project_cwd or Path(".")
            via = "project-root"

        # Prefer the worktree list's spelling of the path, so the result is
        # comparable with the keys of `_claude_session_data`.
        worktree = self._matching_worktree(path)
        if worktree is not None:
            path = worktree

        branch = _session_branch(path)
        debug.log(
            "tui.direct_cwd",
            session=debug.rv(tmux_name),
            via=via,
            path=debug.rp(path),
            branch=debug.rref(branch),
            worktree=worktree is not None,
        )
        resolved = (path, branch)
        self._direct_cwd_cache[tmux_name] = resolved
        return resolved

    def _conversation_owner(
        self, project: str, conversation: str | None
    ) -> tuple[str, str] | None:
        """The not-running session (name, type) that recorded `conversation`."""
        if not conversation:
            return None
        for name, meta in self._chat_metas.items():
            if meta.claude_session_id == conversation and name not in (
                self._active_sessions
            ):
                return name, "chat"
        for name, rec in self._open_sessions.items():
            if (
                rec.claude_session_id == conversation
                and rec.project == project
                and name not in self._active_sessions
            ):
                return name, rec.session_type or "direct"
        return None

    def _resume_target(
        self,
        project: str,
        cwd: Path,
        session: SessionInfo | None = None,
        conversation: str | None = None,
    ) -> tuple[str, str]:
        """The tmux name and session type for resuming a transcript in `cwd`.

        The name has to follow the *directory*, not the row the resume started
        from. A transcript reached through search carries the worktree it ran
        in, and naming that session `session-N` cut it loose from that worktree:
        the home screen rendered it against the repo root, the worktree still
        looked idle, and resuming it a second time started another claude on
        the same transcript. So prefer the worktree's own tmux name, and fall
        back to a root-session name only when that name is genuinely occupied.

        `session` is the row the resume was started from; a worktree row names
        its own worktree even if the transcript recorded a directory that is no
        longer one of the project's.

        Before any of that: a `conversation` that a not-running chat (closed or
        stopped) or another stopped session recorded resumes as *that*
        session, under its own name — a chat found by search comes back as
        the chat, not as a new `session-N`.
        """
        owner = self._conversation_owner(project, conversation)
        if owner is not None:
            debug.log(
                "tui.resume_target",
                via="owner",
                tmux=debug.rv(owner[0]),
                session_type=owner[1],
            )
            return owner
        worktree = self._matching_worktree(cwd)
        if worktree is None and session is not None:
            if session.session_type == "worktree":
                worktree = session.path
        if worktree is not None:
            name = session_name(project, worktree.name)
            if name not in self._active_sessions:
                debug.log(
                    "tui.resume_target",
                    via="worktree",
                    tmux=debug.rv(name),
                    cwd=debug.rp(cwd),
                )
                return name, "worktree"
        name = next_session_name(
            project, "", self._taken_session_names(), fallback=DEFAULT_SESSION_TITLE
        )
        debug.log(
            "tui.resume_target",
            via="direct",
            tmux=debug.rv(name),
            cwd=debug.rp(cwd),
            in_worktree=worktree is not None,
        )
        return name, "direct"

    def _is_fork(self, worktree: Path) -> bool:
        """Memoized `_is_fork_worktree` — fork provenance never changes."""
        cached = self._fork_marker_cache.get(worktree)
        if cached is None:
            cached = _is_fork_worktree(worktree)
            self._fork_marker_cache[worktree] = cached
        return cached

    def _search_matches(self, *fields: str) -> bool:
        """Case-insensitive substring match of the search query against `fields`.

        An empty query matches everything, so callers can filter
        unconditionally.
        """
        query = self._search_query.strip().lower()
        if not query:
            return True
        return any(query in field.lower() for field in fields if field)

    def _row_prompt(self, cs: ClaudeSession | None) -> str | None:
        """The prompt line for a row backed by `cs`, in the current mode."""
        return _prompt_text(cs.first_prompt if cs else None, self._prompt_mode)

    async def action_cycle_prompt_mode(self) -> None:
        """Cycle the home rows' first-prompt line: off → line → full (`p`)."""
        if not self._on_home or not self.query("#home-list"):
            return
        self._prompt_mode = self._prompt_mode.next()
        debug.log("tui.prompt_mode", mode=self._prompt_mode)
        home_list = self.query_one("#home-list", ListView)
        home_list.set_classes(f"prompt-{self._prompt_mode}")
        await self._rebuild_home_rows_keeping_highlight()

    async def _rebuild_home_rows_keeping_highlight(self) -> None:
        """`_refresh_home_list`, then put the highlight back on the same row.

        Appending rows moves the highlight, so the row id is captured first.
        """
        home_list = self.query_one("#home-list", ListView)
        highlighted = home_list.highlighted_child
        target = highlighted.id if highlighted is not None else None
        await self._refresh_home_list()
        if target is not None:
            for index, item in enumerate(home_list.children):
                if item.id == target and not item.disabled:
                    home_list.index = index
                    break

    def _build_home_items(self) -> list[ListItem]:
        """Build the home screen rows, honouring the current search query.

        Also (re)populates `_session_map`, so it is
        the single place that decides which sessions are on screen — the live
        state poller then only touches rows that survived the filter.
        """
        searching = bool(self._search_query.strip())

        # Fetch Claude session data for state indicators
        path_to_latest, root_claude_sessions, _ = self._claude_session_data()
        claimed_claude_ids: set[str] = set()

        idle_records = self._idle_records()

        items: list[ListItem] = []
        if not searching:
            items += [
                ListItem(
                    Label("[bold]+ New worktree session[/]", markup=True),
                    id="action-create",
                ),
                ListItem(
                    Label(
                        Content.assemble(
                            ("+ New project-root session", "bold"),
                            (f"  ({BRANCH_ICON} {self._root_branch})", "dim"),
                        )
                    ),
                    id="action-direct",
                ),
                ListItem(
                    Label(
                        Content.assemble(
                            ("+ New chat", "bold"),
                            (
                                "  (talk, not work — in project-root, scratch or a worktree)",
                                "dim",
                            ),
                        )
                    ),
                    id="action-chat",
                ),
            ]

        # Build session map for all items
        self._session_map = {}

        # Collect direct sessions (active tmux sessions without matching worktrees)
        worktree_session_names = set()
        for wt in self._existing_worktrees:
            sname = session_name(self._project_name, wt.name)
            worktree_session_names.add(sname)

        direct_sessions = sorted(
            (s for s in self._active_sessions if s not in worktree_session_names),
            key=lambda s: self._order_key(name=s, record=self._open_sessions.get(s)),
            reverse=True,
        )

        # Active sessions section
        active_worktrees = [
            wt
            for wt in self._existing_worktrees
            if session_name(self._project_name, wt.name) in self._active_sessions
        ]

        # Running rows are collected with their sort key rather than appended in
        # two passes: a direct session and a worktree session are both just
        # running, so they interleave by creation like everything else.
        running: list[tuple[tuple[float, tuple[object, ...]], ListItem]] = []

        for sname in direct_sessions:
            # Any running session that is not a worktree's own: a project-root
            # session, or a chat (which only its record can tell apart).
            record = self._open_sessions.get(sname)
            kind = "chat" if record and record.session_type == "chat" else "direct"
            item_id = f"{_row_prefix(kind)}{sname.replace('/', '--')}"
            display_name = sname.split("/", 1)[1] if "/" in sname else sname
            path, branch = self._direct_session_cwd(sname)
            if not self._search_matches(
                display_name,
                sname,
                self._project_name,
                branch,
                self._location_name(kind, path),
                kind,
            ):
                continue
            record_id = record.claude_session_id if record else None
            cs = self._claude_for(sname, path, record_id)
            cs_id = cs.session_id if cs else record_id
            cs_state = cs.state if cs else None
            if cs_id:
                claimed_claude_ids.add(cs_id)
            state_suffix = _claude_state_label(cs_state) if cs_state else ""
            info = SessionInfo(
                name=display_name,
                session_type=kind,
                project=self._project_name,
                path=path,
                tmux_session=sname,
                is_active=True,
                branch=branch,
                claude_session_id=cs_id,
                claude_state=cs_state,
            )
            self._session_map[item_id] = info
            running.append(
                (
                    self._order_key(name=sname, record=self._open_sessions.get(sname)),
                    _session_row(
                        self._build_session_label(info, state_suffix),
                        item_id,
                        self._row_prompt(cs),
                    ),
                )
            )

        for wt in active_worktrees:
            sname = session_name(self._project_name, wt.name)
            item_id = f"wt-{wt.name}"
            branch = f"worktree/{wt.name}"
            if not self._search_matches(wt.name, branch, sname):
                continue
            record = self._open_sessions.get(sname)
            record_id = record.claude_session_id if record else None
            cs = self._claude_for(sname, wt, record_id)
            cs_id = cs.session_id if cs else record_id
            cs_state = cs.state if cs else None
            if cs_id:
                claimed_claude_ids.add(cs_id)
            state_suffix = _claude_state_label(cs_state) if cs_state else ""
            info = SessionInfo(
                name=wt.name,
                session_type="worktree",
                project=self._project_name,
                path=wt,
                tmux_session=sname,
                is_active=True,
                branch=branch,
                claude_session_id=cs_id,
                claude_state=cs_state,
                is_fork=self._is_fork(wt),
            )
            self._session_map[item_id] = info
            label_text = self._build_session_label(info, state_suffix)
            running.append(
                (
                    self._order_key_for_path(wt),
                    _session_row(label_text, item_id, self._row_prompt(cs)),
                )
            )

        running.sort(key=lambda entry: entry[0], reverse=True)
        active_items: list[ListItem] = [item for _, item in running]

        # Parked and stopped sessions sit in the same section as running ones:
        # the icon carries the distinction, and all three are sessions the user
        # left in a state they chose. They are collected separately only so the
        # section reads running, then parked, then stopped. Recovered sessions
        # get a section of their own, above everything, because nobody decided
        # they should be in it — they are the screen's one piece of news.
        parked_items: list[ListItem] = []
        stopped_items: list[ListItem] = []
        recovered_items: list[ListItem] = []
        for sname, rec in sorted(
            idle_records.items(),
            key=lambda item: self._order_key(
                name=item[0], path=item[1].path, record=item[1]
            ),
            reverse=True,
        ):
            display_name = sname.split("/", 1)[1] if "/" in sname else sname
            is_worktree = rec.session_type == "worktree"
            branch = rec.branch or (
                f"worktree/{display_name}" if is_worktree else self._current_branch
            )
            if not self._search_matches(
                display_name,
                sname,
                branch,
                self._location_name(rec.session_type, rec.path),
                rec.session_type,
            ):
                continue
            item_id = (
                f"wt-{display_name}"
                if is_worktree
                else f"{_row_prefix(rec.session_type)}{sname.replace('/', '--')}"
            )
            cs = self._claude_for(sname, rec.path, rec.claude_session_id)
            cs_id = cs.session_id if cs else rec.claude_session_id
            if cs_id:
                claimed_claude_ids.add(cs_id)
            info = SessionInfo(
                name=display_name,
                session_type=rec.session_type,
                project=rec.project,
                path=rec.path,
                tmux_session=sname,
                is_active=False,
                stop_kind=rec.stop_kind,
                branch=branch,
                claude_session_id=cs_id,
                claude_state=cs.state if cs else None,
                is_fork=is_worktree and self._is_fork(rec.path),
            )
            self._session_map[item_id] = info
            label_text = self._build_session_label(info, "")
            row = _session_row(label_text, item_id, self._row_prompt(cs))
            if rec.stop_kind is StopKind.RECOVERED:
                recovered_items.append(row)
            elif rec.stop_kind is StopKind.PARKED:
                parked_items.append(row)
            else:
                stopped_items.append(row)

        active_items += parked_items + stopped_items

        if recovered_items:
            items.append(
                ListItem(
                    Static(
                        "───── recovered ─────",
                        classes="separator-item",
                    ),
                    disabled=True,
                ),
            )
            items.extend(recovered_items)

        if active_items:
            items.append(
                ListItem(
                    Static(
                        "───── sessions ─────",
                        classes="separator-item",
                    ),
                    disabled=True,
                ),
            )
            items.extend(active_items)

        # Previous sessions: everything with no live session and no open
        # record — idle worktrees, closed chats and project-root conversations
        # no row claims — in one section, most recently used first. A worktree
        # or chat with an open record is stopped, parked or recovered, and was
        # rendered above.
        by_id = self._claude_session_data().by_id
        previous: list[tuple[float, ListItem]] = []

        inactive_worktrees = [
            wt
            for wt in self._existing_worktrees
            if session_name(self._project_name, wt.name) not in self._active_sessions
            and session_name(self._project_name, wt.name) not in idle_records
        ]
        for wt in inactive_worktrees:
            sname = session_name(self._project_name, wt.name)
            item_id = f"wt-{wt.name}"
            branch = f"worktree/{wt.name}"
            if not self._search_matches(wt.name, branch, sname):
                continue
            cs = path_to_latest.get(str(wt))
            cs_id = cs.session_id if cs else None
            cs_state = cs.state if cs else None
            if cs_id:
                claimed_claude_ids.add(cs_id)
            info = SessionInfo(
                name=wt.name,
                session_type="worktree",
                project=self._project_name,
                path=wt,
                tmux_session=sname,
                is_active=False,
                branch=branch,
                claude_session_id=cs_id,
                claude_state=cs_state,
                is_fork=self._is_fork(wt),
            )
            self._session_map[item_id] = info
            label_text = self._build_session_label(info, "")
            used = _last_used(cs, self._creation_times.get(str(wt), 0.0))
            previous.append(
                (used, _session_row(label_text, item_id, self._row_prompt(cs)))
            )

        for meta in self._previous_chats():
            cs = by_id.get(meta.claude_session_id or "")
            if meta.claude_session_id:
                claimed_claude_ids.add(meta.claude_session_id)
            location = self._location_name("chat", meta.path)
            if not self._search_matches(meta.slug, meta.name, location, "chat"):
                continue
            item_id = f"{_row_prefix('chat')}{meta.name.replace('/', '--')}"
            info = SessionInfo(
                name=meta.slug,
                session_type="chat",
                project=self._project_name,
                path=meta.path,
                tmux_session=meta.name,
                is_active=False,
                branch="",
                claude_session_id=meta.claude_session_id,
                claude_state=cs.state if cs else None,
            )
            self._session_map[item_id] = info
            label_text = self._build_session_label(info, "")
            used = _last_used(cs, _iso_timestamp(meta.closed or meta.created))
            previous.append(
                (used, _session_row(label_text, item_id, self._row_prompt(cs)))
            )

        # Project-root conversations no row claims, capped: there can be
        # hundreds, and `s` finds the rest.
        previous_claude = [
            cs for cs in root_claude_sessions if cs.session_id not in claimed_claude_ids
        ][:5]
        for cs in previous_claude:
            short_id = cs.session_id[:8]
            if not self._search_matches(short_id, cs.session_id, cs.git_branch or ""):
                continue
            item_id = f"cs-{cs.session_id}"
            time_label = _relative_time(cs.last_activity)
            branch_label = f"{BRANCH_ICON} {cs.git_branch}" if cs.git_branch else ""
            label_text = f"  {short_id}  [dim]{branch_label}  {time_label}[/]"
            self._session_map[item_id] = SessionInfo(
                name=short_id,
                session_type="claude",
                project=self._project_name,
                path=cs.cwd,
                tmux_session="",
                is_active=False,
                branch=cs.git_branch or "",
                claude_session_id=cs.session_id,
                claude_state=cs.state,
            )
            previous.append(
                (
                    _last_used(cs, 0.0),
                    _session_row(label_text, item_id, self._row_prompt(cs)),
                )
            )

        if previous:
            items.append(
                ListItem(
                    Static(
                        "───── previous sessions ─────",
                        classes="separator-item",
                    ),
                    disabled=True,
                ),
            )
            previous.sort(key=lambda entry: entry[0], reverse=True)
            items.extend(item for _, item in previous)

        self._log_home_inventory(path_to_latest, root_claude_sessions)

        if searching:
            if not items:
                items.append(
                    ListItem(
                        Static("no matching sessions", classes="separator-item"),
                        disabled=True,
                    ),
                )
            return items

        settings_items = self._build_settings_items()
        if self._available_projects or settings_items:
            items.append(
                ListItem(
                    Static(
                        ICON_HLINE * 29,
                        classes="separator-item",
                    ),
                    disabled=True,
                ),
            )
            items.extend(settings_items)
            if self._available_projects:
                items.append(
                    ListItem(
                        Label(
                            f"[dim]Switch project (current: {self._project_name})[/]",
                            markup=True,
                        ),
                        id="action-switch-project",
                    ),
                )

        return items

    async def action_search(self) -> None:
        """Arm the name filter (`/`): home-screen rows, or chat locations."""
        if self._on_chat_location:
            self._open_chat_filter("name")
            return
        if not self._on_home or not self.query("#home-search"):
            return
        self._searching = True
        search = self.query_one("#home-search", Input)
        search.display = True
        search.focus()

    async def _clear_search(self) -> None:
        """Drop the filter, hide the search box and return focus to the list."""
        self._searching = False
        self._search_query = ""
        if self.query("#home-search"):
            search = self.query_one("#home-search", Input)
            search.value = ""
            search.display = False
        await self._refresh_home_list()
        if self.query("#home-list"):
            self.query_one("#home-list").focus()

    async def _refresh_home_list(self) -> None:
        """Re-render the home list rows in place for the current search query."""
        if not self.query("#home-list"):
            return
        home_list = self.query_one("#home-list", ListView)
        await home_list.clear()
        for item in self._build_home_items():
            await home_list.append(item)
        home_list.index = self._first_selectable_index(home_list)

    @staticmethod
    def _first_selectable_index(home_list: ListView) -> int | None:
        """Index of the first non-separator row, so highlight never lands on one."""
        for index, item in enumerate(home_list.children):
            if not item.disabled:
                return index
        return None

    async def action_refresh(self) -> None:
        """Re-read session state and rebuild the home list (bound to `r`).

        The 3s poller only refreshes Claude state on rows that already exist,
        so a worktree created or a tmux session started outside fujimoto never
        appears until the home screen is re-entered. This re-runs the same
        discovery `_init_git_info` does at startup — tmux sessions, the open
        session store, worktrees, projects — drops the memoized transcript data
        and rebuilds the rows in place, keeping the current filter and the
        highlighted row.
        """
        if not self._on_home or not self.query("#home-list"):
            return
        self._init_git_info()
        self._load_page_step()
        debug.log(
            "tui.refresh",
            project=debug.rv(self._project_name),
            worktrees=len(self._existing_worktrees),
            active=len(self._active_sessions),
            open_records=len(self._open_sessions),
            filtered=bool(self._search_query),
        )
        await self._rebuild_home_rows_keeping_highlight()

    @on(Input.Changed, "#home-search")
    async def on_home_search_changed(self, event: Input.Changed) -> None:
        # Mounting the box with a preserved query fires Changed too; the list is
        # already built for that query, so only react to a real edit.
        if event.value == self._search_query:
            return
        self._search_query = event.value
        await self._refresh_home_list()

    @on(Input.Submitted, "#home-search")
    async def on_home_search_submitted(self, event: Input.Submitted) -> None:
        # The filter stays applied; Enter just hands focus to the filtered list.
        if self.query("#home-list"):
            self.query_one("#home-list").focus()

    # -- Transcript search (`s`) --
    #
    # The `/` filter above matches session *names* from data already in memory.
    # This searches the *contents* of every Claude transcript for the project,
    # which means reading every JSONL log — far too slow to do between
    # keystrokes. So the scan runs in a thread worker, in batches, and results
    # are appended as each batch lands. Typing stays responsive because the
    # only work on the event loop is appending rows.

    SEARCH_DEBOUNCE = 0.3
    SEARCH_MIN_QUERY = 2

    async def action_session_search(self) -> None:
        """Open the transcript search view (bound to `s` on the home screen).

        On the chat location picker `s` instead filters worktrees by what
        their transcripts say.
        """
        if self._on_chat_location:
            self._open_chat_filter("text")
            return
        if not self._on_home:
            return
        await self._show_session_search()

    async def action_show_messages(self) -> None:
        """Open the broadcast/message log (bound to `b` on the home screen)."""
        if not self._on_home:
            return
        await self._show_messages()

    async def _show_messages(self, *, restore: bool = False) -> None:
        """Mount the log of recent broadcasts and messages, newest first.

        It is the mailbox plus its receipts (`broadcast.status()`), kept for
        `broadcast.PRUNE_AFTER` past expiry. `restore` (back from one message)
        reuses the rows read on entry and puts the highlight back.
        """
        self._launch_options_armed = False
        await self._clear_main()
        self._on_messages = True
        self.refresh_bindings()
        if not restore:
            self._message_rows = broadcast.status()
            self._message_selected = None
        rows = self._message_rows
        items = [
            ListItem(Static(_message_row_content(row)), id=f"msg-{i}")
            for i, row in enumerate(rows)
        ] or [
            ListItem(
                Label(
                    "[dim]No broadcasts or messages in the last week[/]", markup=True
                ),
                disabled=True,
            )
        ]
        plural = "s" if len(rows) != 1 else ""
        await self.query_one("#main").mount(
            Container(
                Label(
                    f"Broadcasts and messages ({len(rows)} item{plural})",
                    classes="form-label",
                ),
                PagingListView(*items, id="messages-list"),
                Static(
                    "[dim]↑↓ pick · enter open · esc back[/]",
                    markup=True,
                    classes="hint",
                ),
                id="messages-panel",
            )
        )
        listing = self.query_one("#messages-list", ListView)
        if (
            restore
            and self._message_selected is not None
            and self._message_selected < len(rows)
        ):
            listing.index = self._message_selected
        listing.focus()
        debug.log("tui.messages", rows=len(rows), restore=restore)

    @on(ListView.Selected, "#messages-list")
    async def on_message_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if not item_id or not item_id.startswith("msg-"):
            return
        index = int(item_id.split("-", 1)[1])
        if index < len(self._message_rows):
            self._message_selected = index
            await self._show_message_detail(self._message_rows[index])

    async def _show_message_detail(self, row: broadcast.StatusRow) -> None:
        """One message: its full text, scope, times and per-session receipts.

        All of it is `Content`, never markup: the text is whatever the sender
        wrote, and receipt reasons and paths are arbitrary too.
        """
        await self._clear_main()
        self._on_messages = True
        self._on_message_detail = True
        self.refresh_bindings()
        widgets: list[Widget] = []
        p = row.payload
        if p is None:
            widgets.append(
                Static(
                    Content.assemble((row.entry, "bold"), ("  unreadable", "$error"))
                )
            )
        else:
            expired = datetime.now(p.expires.tzinfo) >= p.expires
            widgets += [
                Static(Content.assemble((f"{p.kind} ", "bold"), (p.id, "dim"))),
                Static(
                    Content.assemble(
                        ("To ", "dim"),
                        p.scope_label,
                        ("   signed by ", "dim"),
                        row.signer or "unknown",
                    )
                ),
                Static(
                    Content.assemble(
                        ("Sent ", "dim"),
                        p.created.astimezone().strftime("%a %d %b %H:%M"),
                        ("   expire" + ("d " if expired else "s "), "dim"),
                        p.expires.astimezone().strftime("%a %d %b %H:%M"),
                    )
                ),
                Static(Content(p.message), classes="message-body"),
            ]
        widgets.append(Label(f"Receipts ({len(row.receipts)})", classes="form-label"))
        if not row.receipts:
            widgets.append(
                Static(Content.assemble(("No session has received it.", "dim")))
            )
        for r in row.receipts:
            ok = r.outcome == "delivered"
            widgets.append(
                Static(
                    Content.assemble(
                        ("✓ " if ok else "✗ ", "$success" if ok else "$error"),
                        (f"{r.project or '-'}  ", "bold"),
                        (f"{r.session_id[:8]}  ", "dim"),
                        broadcast._short_path(r.cwd),
                        (f"  ({r.reason})" if r.reason else "", "$error"),
                    )
                )
            )
        widgets.append(
            Static("[dim]esc back to the list[/]", markup=True, classes="hint")
        )
        detail = VerticalScroll(*widgets, id="message-detail")
        await self.query_one("#main").mount(detail)
        detail.focus()
        debug.log(
            "tui.message_detail",
            kind=p.kind if p else "unreadable",
            receipts=len(row.receipts),
        )

    async def _show_session_search(self, *, restore: bool = False) -> None:
        """Mount the transcript search view.

        `restore` re-renders the hits already collected rather than starting a
        fresh scan, which is what returning from a result's actions menu wants.
        """
        self._launch_options_armed = False
        await self._clear_main()
        self._on_search = True
        self.refresh_bindings()
        if not restore:
            self._search_hits = []
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label(
                    f"Search session transcripts in {self._project_name}",
                    classes="form-label",
                ),
                Input(
                    value=self._transcript_query,
                    placeholder="Type to search every conversation...",
                    id="search-input",
                ),
                Static(self._search_status_text(), id="search-status", markup=True),
                PagingListView(*self._build_search_result_items(), id="search-results"),
                Static(
                    "[dim]ctrl+r regex · ctrl+t raw/text · ctrl+i case · "
                    "↑↓ pick · enter open · esc back[/]",
                    markup=True,
                    classes="hint",
                ),
                id="search-panel",
            )
        )
        if restore and self._search_hits:
            count = len(self._search_hits)
            plural = "s" if count != 1 else ""
            self._set_search_status(f"[dim]{count} session{plural} matched[/]")
            # Coming back from a result's actions menu, put the highlight back
            # on that result and focus the list — otherwise walking a set of
            # results means being dropped at the top of it every time.
            results = self.query_one("#search-results", ListView)
            if (
                self._search_selected_index is not None
                and self._search_selected_index < len(results)
            ):
                results.index = self._search_selected_index
            results.focus()
            debug.log(
                "search.restored",
                hits=count,
                index=self._search_selected_index
                if self._search_selected_index is not None
                else "none",
            )
        else:
            self.query_one("#search-input", Input).focus()

    def _search_status_text(self, detail: str = "") -> str:
        """The mode line above the results, plus an optional progress detail."""
        pattern = "regex" if self._transcript_regex else "literal"
        case = "match case" if self._transcript_case_sensitive else "ignore case"
        mode = f"[b]{pattern}[/] · [b]{self._transcript_mode.label}[/] · [b]{case}[/]"
        return f"{mode}  {detail}" if detail else mode

    def _set_search_status(self, detail: str) -> None:
        if self.query("#search-status"):
            self.query_one("#search-status", Static).update(
                self._search_status_text(detail)
            )

    def _build_search_result_items(self) -> list[ListItem]:
        """Rows for the hits collected so far, newest transcript first."""
        self._search_result_map = {}
        if not self._search_hits:
            return []

        # List padding (2 each side) + panel border and padding.
        max_width = max(20, self.size.width - 12)
        items: list[ListItem] = []
        for index, hit in enumerate(self._search_hits):
            items.append(self._build_search_result_item(index, hit, max_width))
        return items

    def _build_search_result_item(
        self, index: int, hit: SearchHit, max_width: int
    ) -> ListItem:
        cs = hit.session
        item_id = f"sr-{index}"
        plural = "es" if hit.match_count != 1 else ""
        branch = f"{BRANCH_ICON} {cs.git_branch}  " if cs.git_branch else ""
        heading = (
            f"{escape(cs.cwd.name or str(cs.cwd))}"
            f"  [dim]{branch}{_relative_time(cs.last_activity)}"
            f"  ·  {hit.match_count} match{plural}[/]"
        )
        labels = [Label(heading, markup=True)]
        for snippet in hit.snippets:
            labels.append(Label(_render_snippet(snippet, max_width)))
        self._search_result_map[item_id] = SessionInfo(
            name=cs.session_id[:8],
            session_type="claude",
            project=self._project_name,
            path=cs.cwd,
            tmux_session="",
            is_active=False,
            branch=cs.git_branch or "",
            claude_session_id=cs.session_id,
            claude_state=cs.state,
        )
        return ListItem(*labels, id=item_id)

    async def action_toggle_search_regex(self) -> None:
        """Flip literal/regex matching and rerun the scan (bound to ctrl+r).

        Shared with the log viewer's `/` search, which keeps its own flag: the
        two views are used differently and a choice in one shouldn't surprise
        the other.
        """
        if self._on_log:
            self._log_regex = not self._log_regex
            self._set_log_status()
            self._start_log_search()
            return
        if not self._on_search:
            return
        self._transcript_regex = not self._transcript_regex
        await self._restart_transcript_search()

    async def action_toggle_search_mode(self) -> None:
        """Flip message-text/raw matching and rerun the scan (bound to ctrl+t)."""
        if not self._on_search:
            return
        self._transcript_mode = self._transcript_mode.toggled()
        await self._restart_transcript_search()

    async def action_toggle_search_case(self) -> None:
        """Flip case sensitivity and rerun (bound to ctrl+i, log viewer too)."""
        if self._on_log:
            self._log_case_sensitive = not self._log_case_sensitive
            self._set_log_status()
            self._start_log_search()
            return
        if not self._on_search:
            return
        self._transcript_case_sensitive = not self._transcript_case_sensitive
        await self._restart_transcript_search()

    async def _restart_transcript_search(self) -> None:
        """Re-render the mode line and rescan under the new settings."""
        self._set_search_status("")
        await self._clear_search_results()
        self._start_transcript_search()

    @on(Input.Changed, "#search-input")
    def on_transcript_search_changed(self, event: Input.Changed) -> None:
        # Mounting the box with a preserved query fires Changed too; when the
        # results for it are already on screen (returning from a result's
        # actions menu) there is nothing to redo.
        if event.value == self._transcript_query and self._search_hits:
            return
        # Debounced: a scan touches every transcript, so restarting it on each
        # keystroke would spend most of its time being cancelled.
        self._transcript_query = event.value
        if self._search_debounce is not None:
            self._search_debounce.stop()
        self._search_debounce = self.set_timer(
            self.SEARCH_DEBOUNCE, self._debounced_transcript_search
        )

    async def _debounced_transcript_search(self) -> None:
        self._search_debounce = None
        await self._clear_search_results()
        self._start_transcript_search()

    @on(Input.Submitted, "#search-input")
    def on_transcript_search_submitted(self, event: Input.Submitted) -> None:
        # Enter hands focus to the results; the scan keeps running.
        if self.query("#search-results"):
            self.query_one("#search-results").focus()

    async def _clear_search_results(self) -> None:
        """Drop the collected hits and empty the results list.

        The token is bumped (and the scan cancelled) *before* awaiting the
        clear, not after: `ListView.clear()` yields to the event loop, and a
        batch the outgoing scan had already handed over with
        `call_from_thread` is applied during that await if its token still
        looks current — appending `sr-0` to the list the fresh scan is about
        to append its own `sr-0` to, which Textual rejects as a duplicate id.
        """
        self._search_token += 1
        self.workers.cancel_group(self, "transcript-search")
        self._search_hits = []
        self._search_selected_index = None
        if self.query("#search-results"):
            await self.query_one("#search-results", ListView).clear()
        self._search_result_map = {}

    def _start_transcript_search(self) -> None:
        """Kick off a scan, cancelling whatever was running."""
        # Bumping the token first means in-flight batches from the previous
        # scan are recognised as stale even before the worker notices it has
        # been cancelled.
        self._search_token += 1
        self.workers.cancel_group(self, "transcript-search")
        query = self._transcript_query.strip()
        if len(query) < self.SEARCH_MIN_QUERY:
            detail = (
                f"[dim]type at least {self.SEARCH_MIN_QUERY} characters[/]"
                if query
                else ""
            )
            self._set_search_status(detail)
            return
        self._set_search_status("[dim]searching…[/]")
        self._run_transcript_search(
            query,
            self._transcript_regex,
            self._transcript_mode,
            self._transcript_case_sensitive,
            self._search_token,
        )

    @work(thread=True, exclusive=True, group="transcript-search")
    def _run_transcript_search(
        self,
        query: str,
        regex: bool,
        mode: ContentMode,
        case_sensitive: bool,
        token: int,
    ) -> None:
        """Scan every transcript for the project in a background thread.

        Results are handed back a batch at a time via `call_from_thread`, so the
        UI fills in progressively instead of waiting for the whole scan.
        """
        worker = get_current_worker()
        try:
            matcher = claude_search.compile_matcher(
                query, regex=regex, mode=mode, case_sensitive=case_sensitive
            )
        except SearchError as e:
            self.call_from_thread(self._search_failed, token, str(e))
            return

        # Chats outside the root and worktrees (the shared scratch directory)
        # are the project's conversations too.
        logs = claude_search.list_session_logs(
            self._project_root, [*self._existing_worktrees, *self._chat_dirs()]
        )
        total = len(logs)
        try:
            for scanned, hits in claude_search.iter_hits(
                logs, matcher, is_cancelled=lambda: worker.is_cancelled
            ):
                # Re-checked after the batch: the scan may have been
                # superseded while this batch was being collected. Racy by
                # nature, so `_apply_search_batch`'s token check is the
                # guarantee and this is only an early out.
                if worker.is_cancelled:  # pragma: no cover
                    return
                self.call_from_thread(
                    self._apply_search_batch, token, scanned, total, hits
                )
        except RuntimeError:  # pragma: no cover - app shut down mid-scan
            return

    def _apply_search_batch(
        self,
        token: int,
        scanned: int,
        total: int,
        hits: tuple[SearchHit, ...],
    ) -> None:
        """Append a batch of hits and update the progress line."""
        # A batch from a superseded scan would interleave results for a query
        # the user has already moved on from.
        if token != self._search_token or not self._on_search:
            return
        if not self.query("#search-results"):
            return
        results = self.query_one("#search-results", ListView)
        max_width = max(20, self.size.width - 12)
        for hit in hits:
            index = len(self._search_hits)
            try:
                results.append(self._build_search_result_item(index, hit, max_width))
            except Exception as e:
                # Whatever is wrong with one row — arbitrary transcript bytes
                # reaching a widget, or an id Textual won't take — costs that
                # result, not the whole session. `_search_hits` is appended to
                # only after the row is mounted, so the ids stay in step with
                # it and a later restore still resolves.
                self._search_result_map.pop(f"sr-{index}", None)
                debug.log_exception("tui.search_row_failed", e)
                debug.log(
                    "tui.search_row_dropped",
                    index=index,
                    session=debug.rid(hit.session.session_id),
                    error=type(e).__name__,
                )
                continue
            self._search_hits.append(hit)
        if results.index is None and len(results) > 0:
            results.index = 0

        found = len(self._search_hits)
        if scanned >= total:
            if total == 0:
                detail = "[dim]no transcripts for this project[/]"
            else:
                plural = "s" if found != 1 else ""
                detail = f"[dim]{found} session{plural} of {total} matched[/]"
        else:
            detail = f"[dim]searching… {scanned}/{total}  ·  {found} found[/]"
        self._set_search_status(detail)

    def _search_failed(self, token: int, message: str) -> None:
        if token != self._search_token or not self._on_search:
            return
        self._set_search_status(f"[red]{escape(message)}[/]")

    @on(ListView.Selected, "#search-results")
    async def on_search_result_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if item_id and item_id in self._search_result_map:
            # Row ids are `sr-{index}` into `_search_hits`, so the index alone
            # is enough to restore the highlight when the menu is backed out of.
            self._search_selected_index = int(item_id.split("-", 1)[1])
            await self._show_session_actions(
                self._search_result_map[item_id], from_search=True
            )

    def _log_home_inventory(
        self,
        path_to_latest: dict[str, ClaudeSession],
        root_claude_sessions: list[ClaudeSession],
    ) -> None:
        """Record what the home screen resolved, for --debug diagnosis."""
        if not debug.is_enabled():
            return
        debug.log_once(
            "tui-home",
            "tui.home",
            items=len(self._session_map),
            worktrees=len(self._existing_worktrees),
            active_sessions=len(self._active_sessions),
            claude_paths=len(path_to_latest),
            root_claude_sessions=len(root_claude_sessions),
            resume_offered=len(self._resume_sessions),
            # Recovered rows are the ones nobody asked for, so they are worth
            # counting on their own in a support log.
            recovered=sum(
                i.stop_kind is StopKind.RECOVERED for i in self._session_map.values()
            ),
        )
        # `_existing_worktrees` is newest-first, so a cap keeps the worktrees
        # someone is plausibly working in and counts the long tail.
        skipped_worktrees = 0
        skipped_with_session = 0
        for path in self._existing_worktrees:
            has_session = str(path) in path_to_latest
            logged = debug.log_capped(
                "tui.worktree",
                "tui.worktree",
                dedupe_key=f"tui-worktree-{path}",
                path=debug.rp(path),
                has_claude_session=has_session,
            )
            if not logged:
                skipped_worktrees += 1
                skipped_with_session += has_session
        if skipped_worktrees:
            debug.log_once(
                "tui-worktree-summary",
                "tui.worktree_summary",
                not_logged=skipped_worktrees,
                with_claude_session=skipped_with_session,
                without=skipped_worktrees - skipped_with_session,
            )

        # Running sessions first: they are what a report is usually about.
        items = sorted(
            self._session_map.items(),
            key=lambda kv: (not kv[1].is_active, kv[0]),
        )
        skipped_types: dict[str, int] = {}
        skipped_states: dict[str, int] = {}
        for item_id, info in items:
            logged = debug.log_capped(
                "tui.item",
                "tui.item",
                dedupe_key=f"tui-item-{item_id}",
                id=debug.rid(item_id),
                type=info.session_type,
                name=debug.rv(info.name),
                path=debug.rp(info.path),
                tmux=debug.rv(info.tmux_session),
                active=info.is_active,
                stop_kind=info.stop_kind.value if info.stop_kind else "none",
                branch=debug.rref(info.branch),
                claude_session=info.claude_session_id or "none",
                claude_state=info.claude_state,
            )
            if not logged:
                skipped_types[info.session_type] = (
                    skipped_types.get(info.session_type, 0) + 1
                )
                state = str(info.claude_state or "unknown")
                skipped_states[state] = skipped_states.get(state, 0) + 1
        if skipped_types:
            debug.log_once(
                "tui-item-summary",
                "tui.item_summary",
                not_logged=sum(skipped_types.values()),
                types=",".join(f"{k}={v}" for k, v in sorted(skipped_types.items())),
                claude_states=",".join(
                    f"{k}={v}" for k, v in sorted(skipped_states.items())
                ),
            )

    def _build_settings_items(self) -> list[ListItem]:
        key = quick_terminal_key()
        if not key:
            label_text = "[dim]Quick terminal shortcut: disabled (env)[/]"
        else:
            enabled = load_settings().quick_terminal_enabled is True
            state = "on" if enabled else "off"
            label_text = (
                f"[dim]Quick terminal shortcut: {state}  "
                f"({_friendly_key_label(key)})[/]"
            )
        return [
            ListItem(
                Label(label_text, markup=True),
                id="action-toggle-quick-terminal",
            )
        ]

    async def _poll_session_states(self) -> None:
        """Poll for Claude session state changes and update labels in-place."""
        if not self.query("#home-list"):
            return

        # Refresh (rather than bypass) the render cache, so the next filter
        # keystroke renders from freshly polled data without re-parsing.
        self._claude_cache = _get_claude_sessions(
            self._project_root, self._existing_worktrees, self._chat_dirs()
        )
        self._live_claude = _live_claude()

        # Update labels in-place for sessions with changed Claude state
        for item_id, session in self._session_map.items():
            if session.session_type == "claude":
                continue  # Previous sessions don't need live updates
            # The row's own conversation where it is known (see
            # `_claude_for`), else its directory's latest — for a direct
            # session, where tmux says it runs, not an assumed project root.
            record = self._open_sessions.get(session.tmux_session)
            new_cs = self._claude_for(
                session.tmux_session,
                session.path,
                record.claude_session_id if record else None,
            )
            new_state = new_cs.state if new_cs else None
            new_id = new_cs.session_id if new_cs else None
            if new_id is None and record is not None:
                new_id = record.claude_session_id
            if (new_id, new_state) == (session.claude_session_id, session.claude_state):
                continue
            # State changed — update the session and its label
            session.claude_state = new_state
            session.claude_session_id = new_id
            state_suffix = (
                _claude_state_label(new_state)
                if new_state and session.is_active
                else ""
            )
            label_text = self._build_session_label(session, state_suffix)
            try:
                item = self.query_one(f"#{item_id}")
                label = item.query_one(Label)
                label.update(label_text)
            except Exception:  # pragma: no cover
                continue
            # A changed id is a different conversation, with its own first
            # prompt.
            await self._update_row_prompt(item, self._row_prompt(new_cs))

    @staticmethod
    async def _update_row_prompt(item: Widget, prompt: str | None) -> None:
        """Make `item`'s prompt line show `prompt`, adding or removing it."""
        existing = item.query(".session-prompt")
        if prompt is None:
            await existing.remove()
        elif existing:
            existing.first(Static).update(Content(prompt))
        else:
            await item.mount(Static(Content(prompt), classes="session-prompt"))

    def _build_session_label(self, session: SessionInfo, state_suffix: str) -> str:
        """Build the display label for a session item.

        Single source of truth for session rows: `_show_home` renders with it
        and `_poll_session_states` updates in place with it, so the two can't
        drift apart.
        """
        fork = f" {ICON_FORK}" if session.is_fork else ""
        if session.session_type == "chat":
            # A chat is not on a branch in any sense that matters; where it
            # runs is the whole story.
            location = self._location_name("chat", session.path)
            detail = f"[dim]({ICON_CHAT} {location})[/]"
        else:
            location = self._row_location(session)
            detail = f"[dim]({location}{BRANCH_ICON} {session.branch})[/]"
        if session.is_active:
            icon = ICON_GREEN_CIRCLE
        elif session.stop_kind is StopKind.RECOVERED:
            icon = ICON_RECOVERED
        elif session.stop_kind is StopKind.PARKED:
            icon = ICON_PARKED
        elif session.is_stopped:
            icon = ICON_ORANGE_CIRCLE
        else:
            icon = ICON_BLACK_CIRCLE
        suffix = state_suffix if session.is_active else ""
        return f"{icon} {session.name}{fork}  {detail}{suffix}"

    def _location_name(self, session_type: str, path: Path) -> str:
        """Where a chat or root session runs: project-root, a worktree, or scratch.

        Memoized: it runs per row on every `/` keystroke, and matching a
        worktree resolves paths on disk.
        """
        if session_type not in ("chat", "direct"):
            return ""
        key = (session_type, path)
        cached = self._location_cache.get(key)
        if cached is not None:
            return cached
        if self._project_root and path == self._project_root:
            name = ROOT_LOCATION
        elif (worktree := self._matching_worktree(path)) is not None:
            name = worktree.name
        else:
            name = SCRATCH_LOCATION if session_type == "chat" else path.name
        self._location_cache[key] = name
        return name

    def _row_location(self, session: SessionInfo) -> str:
        """Where a non-worktree row runs, as a label prefix (or "").

        A worktree row's name *is* its location. A root session usually runs
        in the project root, but a resume can leave one sitting in a worktree,
        so name that directory rather than implying the root.
        """
        if session.session_type != "direct":
            return ""
        if self._project_root and session.path != self._project_root:
            return f"{session.path.name} "
        return f"{ROOT_LOCATION} "

    # -- Stopping and terminating --

    async def _end_session(
        self, session: SessionInfo, *, terminate: bool, park: bool = False
    ) -> None:
        """Kill a session's tmux session, and set its intent.

        The single handler behind every menu item and every outcome of the
        `Ctrl-A x` prompt. Stopping and parking both leave the record open, and
        differ only in what they say about the user's intention — and so in
        which icon the session comes back wearing. Terminating forgets the
        record, which is the only way a session stops being open.

        Either way the stop is *recorded*, which is what stops a session the
        user ended deliberately being mistaken for one a crash took away.
        """
        # Which conversation a chat is, decided before anything is killed or
        # deleted: the registry only knows while claude runs, and the record
        # goes with a terminate. The `Ctrl-A x` prompt's row carries no id.
        conversation = (
            self._chat_conversation(session) if session.session_type == "chat" else None
        )
        try:
            if session.is_active:
                try:
                    kill_session(session.tmux_session)
                except TmuxError:
                    # A session that died between listing it and acting on it
                    # is already in the state we wanted. Anything else means it
                    # is still running, and silently marking it closed would
                    # hide a live session.
                    if session_exists(session.tmux_session):
                        raise
                self._active_sessions.discard(session.tmux_session)
            if terminate:
                self._keep_launch_options(session)
                session_state.mark_closed(session.tmux_session)
                if session.session_type == "chat":
                    self._close_chat(session, conversation)
            else:
                session_state.mark_stopped(
                    session.tmux_session,
                    session.claude_session_id,
                    kind=StopKind.PARKED if park else StopKind.STOPPED,
                )
            self._init_git_info()
            await self._show_home()
        except (TmuxError, ConfigError, GitError) as e:
            await self._show_error(str(e))

    def _chat_conversation(self, session: SessionInfo) -> str | None:
        """A chat's current conversation id, from the best source available.

        Claude Code's registry first (it follows `/clear`), then the row, the
        session record, and the chat's own file — whichever knows.
        """
        record = session_state.load_state().get(session.tmux_session)
        meta = chats.get(session.tmux_session, session.project)
        entry = _live_claude().get(session.tmux_session)
        for via, conversation in (
            ("registry", entry.session_id if entry else None),
            ("row", session.claude_session_id),
            ("record", record.claude_session_id if record else None),
            ("chat-file", meta.claude_session_id if meta else None),
        ):
            if conversation:
                debug.log(
                    "tui.chat_conversation",
                    chat=debug.rv(session.tmux_session),
                    via=via,
                )
                return conversation
        debug.log(
            "tui.chat_conversation", chat=debug.rv(session.tmux_session), via="none"
        )
        return None

    def _close_chat(self, session: SessionInfo, conversation: str | None) -> None:
        """A terminated chat moves to *previous sessions*, if it said anything.

        One that never received a message has no transcript to resume, so it
        is forgotten outright rather than listed as an empty row.
        """
        spoke = bool(conversation) and any(
            cs.session_id == conversation for cs in get_sessions_for_path(session.path)
        )
        debug.log(
            "tui.chat_closed",
            chat=debug.rv(session.tmux_session),
            kept=spoke,
            conversation=conversation or "none",
        )
        if spoke:
            chats.mark_closed(session.tmux_session, session.project, conversation)
        else:
            self._forget_chat(session)

    def _forget_chat(self, session: SessionInfo) -> str | None:
        """Drop a chat's entry, and its scratch sub-directory if empty.

        Returns the sub-directory when it holds files and so was kept.
        """
        chats.remove(session.tmux_session, session.project)
        scratch = get_chat_scratch_dir(session.project, create=False)
        if session.path != scratch:
            return None
        files = chat_files_dir(scratch, session.tmux_session)
        try:
            files.rmdir()
        except FileNotFoundError:
            return None
        except OSError:
            debug.log("tui.chat_files_kept", path=debug.rp(files))
            return str(files)
        return None

    async def _remove_chat(self, session: SessionInfo) -> None:
        """`Remove from list` on a previous chat. Its transcript stays."""
        kept = self._forget_chat(session)
        if kept:
            self.notify(f"Chat removed; its files are still in {kept}")
        self._init_git_info()
        await self._show_home()

    def _keep_launch_options(self, session: SessionInfo) -> None:
        """Carry a terminated session's launch options over to its transcript.

        A worktree's options live in its `meta.json` and survive a terminate on
        their own. Anything else keeps them on the session record, which a
        terminate deletes — so key them by the Claude conversation instead,
        and resuming that transcript later brings them back.
        """
        record = session_state.load_state().get(session.tmux_session)
        if record is None or record.claude_args is None:
            return
        conversation = record.claude_session_id or session.claude_session_id
        if conversation:
            launch_options.remember_for_conversation(
                conversation, tuple(record.claude_args)
            )

    async def _open_pending_close(self) -> None:
        """Ask what `Ctrl-A x` should do, for a session that just detached."""
        target = self._pending_close
        self._pending_close = None
        if target is None or target.tmux_name is None:
            return
        await self._show_terminate_prompt(target)

    async def _show_terminate_prompt(self, target: LaunchTarget) -> None:
        """Terminate / park / stop / cancel, defaulting to terminate.

        More than two options: the `confirm-before` this replaces could be
        answered `n`, and losing that would be a regression. Cancel re-attaches
        immediately rather than dropping the user on the home screen, so it is
        a true no-op.
        """
        self._pending_close_target = target
        await self._clear_main()
        main = self.query_one("#main")
        name = target.tmux_name or ""
        display_name = name.split("/", 1)[1] if "/" in name else name
        await main.mount(
            Container(
                Label(f"Terminate {display_name}?", classes="form-label"),
                Static(str(target.working_dir), classes="session-info"),
                PagingListView(
                    ListItem(
                        Label(
                            "Terminate  [dim]— close it and mark it done[/]",
                            markup=True,
                        ),
                        id="tp-terminate",
                    ),
                    ListItem(
                        Label(
                            f"Park  [dim]— set it aside for later "
                            f"{ICON_PARKED}, history preserved[/]",
                            markup=True,
                        ),
                        id="tp-park",
                    ),
                    ListItem(
                        Label(
                            f"Stop  [dim]— done for now "
                            f"{ICON_ORANGE_CIRCLE}, history preserved[/]",
                            markup=True,
                        ),
                        id="tp-stop",
                    ),
                    ListItem(
                        Label("[dim]Cancel — go back to the session[/]", markup=True),
                        id="tp-cancel",
                    ),
                    id="terminate-prompt",
                ),
                Static(
                    f"[dim]Tip: {_friendly_key_label(meta_key())} s stops "
                    f"without asking.[/]"
                    if meta_key()
                    else "",
                    markup=True,
                    classes="hint",
                ),
                id="actions-panel",
            )
        )
        self.query_one("#terminate-prompt").focus()

    @on(ListView.Selected, "#terminate-prompt")
    async def on_terminate_prompt_selected(self, event: ListView.Selected) -> None:
        target = self._pending_close_target
        if target is None or target.tmux_name is None:
            return  # pragma: no cover
        if event.item.id == "tp-cancel":
            # Re-attach rather than returning home, so cancelling costs nothing.
            self._launch_target = target
            self.exit()
            return
        session = SessionInfo(
            name=target.tmux_name,
            session_type=target.session_type,
            project=target.project,
            path=target.working_dir,
            tmux_session=target.tmux_name,
            is_active=True,
            branch="",
        )
        self._pending_close_target = None
        await self._end_session(
            session,
            terminate=event.item.id == "tp-terminate",
            park=event.item.id == "tp-park",
        )

    # -- Session actions submenu --

    async def _show_session_actions(
        self, session: SessionInfo, *, from_search: bool = False
    ) -> None:
        self._selected_session = session
        # Remembered so Cancel/Escape returns to the search results rather than
        # discarding a scan the user may still want to pick through.
        self._actions_from_search = from_search
        await self._clear_main()
        main = self.query_one("#main")

        items: list[ListItem] = []

        if session.session_type == "claude":
            items.append(ListItem(Label("Resume"), id="sa-resume"))
            items.append(ListItem(Label("View session log"), id="sa-viewlog"))
        elif session.session_type == "chat":
            # A chat is one conversation, so it resumes that, not a pick of
            # every transcript in its directory (which may be a busy worktree's
            # or the project root's). No fork: forking is how work starts, and
            # `Ctrl-A f` still offers it from inside.
            if session.is_active:
                items.append(ListItem(Label("Connect"), id="sa-connect"))
            else:
                if session.claude_session_id:
                    items.append(ListItem(Label("Resume chat"), id="sa-resume-chat"))
                items.append(ListItem(Label("New conversation"), id="sa-launch"))
            if session.claude_session_id:
                items.append(ListItem(Label("View session log"), id="sa-viewlog"))
        else:
            has_previous = bool(get_sessions_for_path(session.path))
            if session.is_active:
                items.append(ListItem(Label("Connect"), id="sa-connect"))
                if has_previous:
                    items.append(
                        ListItem(
                            Label("Resume previous session"), id="sa-resume-picker"
                        )
                    )
            else:
                if has_previous:
                    items.append(
                        ListItem(
                            Label("Resume previous session"), id="sa-resume-picker"
                        )
                    )
                items.append(ListItem(Label("Launch"), id="sa-launch"))

            # Forking needs a conversation to fork and a git branch to base the
            # new worktree on, so it is offered for worktree/direct sessions
            # that have at least one previous Claude session.
            if has_previous and session.session_type in ("worktree", "direct"):
                items.insert(1, ListItem(Label("Fork session"), id="sa-fork"))

            # Reading a transcript back needs no live session, so it is offered
            # whenever the path has one.
            if has_previous:
                items.append(ListItem(Label("View session log"), id="sa-viewlog"))

        items.append(ListItem(Label("Open terminal"), id="sa-terminal"))
        items.append(ListItem(Label("Open in VS Code"), id="sa-vscode"))

        # A previous chat has no tmux session to rename.
        if session.session_type != "claude" and (
            session.session_type != "chat" or session.is_active or session.is_stopped
        ):
            items.append(ListItem(Label("Rename"), id="sa-rename"))

        if self._can_edit_launch_options(session):
            items.append(
                ListItem(Label(self._launch_options_label(session)), id="sa-options")
            )

        # Park and Stop both keep the session's record open and resumable, and
        # say different things about whether you mean to come back; terminate
        # forgets it. Separate items rather than one item plus a prompt: a menu
        # is already a choice. All land in one handler, as the tmux prompt does.
        if session.session_type != "claude":
            if session.is_active:
                items.append(ListItem(Label("Park session"), id="sa-park"))
                items.append(ListItem(Label("Stop session"), id="sa-stop"))
            if session.is_active or session.is_stopped:
                items.append(ListItem(Label("Terminate session"), id="sa-terminate"))

        if session.session_type == "worktree":
            items.append(ListItem(Label("Finish (cleanup/merge)"), id="sa-finish"))
        if (
            session.session_type == "chat"
            and not session.is_active
            and not session.is_stopped
        ):
            items.append(ListItem(Label("Remove from list"), id="sa-remove-chat"))

        items.append(ListItem(Label("[dim]Cancel[/]", markup=True), id="sa-cancel"))

        if session.session_type == "claude":
            type_label = "claude session"
            status_label = (
                _claude_state_label(session.claude_state).strip()
                if session.claude_state
                else "unknown"
            )
            # Strip markup tags for plain text info line
            status_label = status_label.replace("[dim]", "").replace("[/]", "")
        else:
            type_label = {"direct": ROOT_LOCATION, "chat": "chat"}.get(
                session.session_type, "worktree"
            )
            if session.is_active:
                status_label = "active"
            elif session.stop_kind is not None:
                status_label = session.stop_kind.value
            else:
                status_label = "inactive"
        if session.session_type == "chat":
            where = f"{ICON_CHAT} {self._location_name('chat', session.path)}"
        else:
            where = f"{BRANCH_ICON} {session.branch}"
        info_text = f"{type_label} | {status_label} | {where}"

        await main.mount(
            Container(
                Label(session.name, classes="form-label"),
                Static(info_text, classes="session-info"),
                PagingListView(*items, id="session-actions"),
                id="actions-panel",
            )
        )
        self.query_one("#session-actions").focus()

    # -- Launch options (menu) --

    @staticmethod
    def _can_edit_launch_options(session: SessionInfo) -> bool:
        """Whether a menu edit of this session's options has somewhere to go.

        A worktree keeps them in its meta and a Claude row by conversation id,
        whatever state they are in. A direct or ad hoc session keeps them on
        its open record, which only exists while it is running or stopped.
        """
        if session.session_type in ("worktree", "claude"):
            return True
        return session.is_active or session.is_stopped

    @staticmethod
    def _options_conversation(session: SessionInfo) -> str | None:
        # Only a Claude row names one conversation; a direct row's
        # `claude_session_id` is a guess at the latest one in its directory.
        return session.claude_session_id if session.session_type == "claude" else None

    def _resolve_session_options(self, session: SessionInfo) -> launch_options.Resolved:
        return launch_options.resolve(
            session.path,
            session.tmux_session,
            self._options_conversation(session),
        )

    def _default_model_for(self, working_dir: Path) -> launch_options.DefaultModel:
        """The default model for a launch in `working_dir`.

        A worktree about to be created has no directory yet, so its project
        config is found through the project root instead.
        """
        if not working_dir.exists() and self._project_root is not None:
            working_dir = self._project_root
        return launch_options.default_model(working_dir)

    def _launch_options_label(self, session: SessionInfo) -> Content:
        resolved = self._resolve_session_options(session)
        summary = launch_options.render(resolved.args) if resolved.args else "none"
        if len(summary) > 50:
            summary = summary[:49] + "…"
        suffix = (
            f" · {resolved.source.label}"
            if resolved.source is not launch_options.Source.NONE
            else ""
        )
        if not launch_options.has_model_flag(resolved.args):
            default = self._default_model_for(session.path)
            if default.model is not None:
                suffix += f" · model {default.model} ({default.source.label})"
        # Content, not markup: the options are whatever the user typed.
        return Content.assemble("Launch options  ", (f"({summary}{suffix})", "dim"))

    def _edit_launch_options(self, session: SessionInfo) -> None:
        """Edit a session's saved launch options without launching it."""
        # Shift+Enter on this item means the same as Enter: nothing launches.
        self._launch_options_armed = False
        resolved = self._resolve_session_options(session)

        async def chosen(args: tuple[str, ...] | None) -> None:
            if args is None:
                debug.log("tui.launch_options_edit", outcome="cancelled")
                return
            launch_options.save(
                session.path,
                session.tmux_session,
                self._options_conversation(session),
                args,
            )
            debug.log("tui.launch_options_edit", outcome="saved", count=len(args))
            self.notify(
                "Launch options saved — they apply the next time the session starts."
                if session.is_active
                else "Launch options saved."
            )
            await self._show_session_actions(
                session, from_search=self._actions_from_search
            )
            actions = self.query_one("#session-actions", ListView)
            actions.index = [i.id for i in actions.children].index("sa-options")

        self.push_screen(
            LaunchOptionsDialog(
                session.name,
                resolved,
                editing=True,
                default_model=self._default_model_for(session.path),
            ),
            chosen,
        )

    # -- Resume session picker --

    def _launch_resume(self, session: SessionInfo, cs: ClaudeSession) -> None:
        tmux_name, session_type = self._resume_target(
            session.project, cs.cwd, session, cs.session_id
        )
        self._launch(
            LaunchTarget(
                session.project,
                cs.cwd,  # authoritative original directory from the session log
                tmux_name,
                session_type,
                cs.session_id,
            )
        )

    async def _show_resume_session_picker(self, session: SessionInfo) -> None:
        self._selected_session = session
        sessions = get_sessions_for_path(session.path)
        self._resume_sessions = sessions

        if len(sessions) == 1:
            self._launch_resume(session, sessions[0])
            return

        await self._clear_main()
        main = self.query_one("#main")

        items = self._build_claude_session_items(sessions, "rp")

        await main.mount(
            Container(
                Label(session.name, classes="form-label"),
                Static("Resume previous session", classes="session-info"),
                PagingListView(*items, id="resume-picker"),
                id="actions-panel",
            )
        )
        self.query_one("#resume-picker").focus()

    def _build_claude_session_items(
        self, sessions: list[ClaudeSession], prefix: str
    ) -> list[ListItem]:
        """Build picker rows for a list of Claude sessions.

        Shared by the resume and fork pickers; `prefix` namespaces the widget
        ids (`rp-*` vs `fp-*`) so each picker's handler owns its own rows.
        """
        # Reserve space for list padding (2 chars each side) + container margin
        max_width = max(20, self.size.width - 8)

        if not sessions:
            return [
                ListItem(
                    Label("[dim]No previous sessions found[/]", markup=True),
                    id=f"{prefix}-empty",
                ),
                ListItem(Label("[dim]Cancel[/]", markup=True), id=f"{prefix}-cancel"),
            ]

        items: list[ListItem] = []
        for i, cs in enumerate(sessions):
            time_text = _relative_time(cs.last_activity)
            # Assembled, not markup: a session title is model-written text and
            # a stray `[` in it would otherwise be parsed as a console tag.
            meta = (
                Content.assemble(cs.title, "  ", (time_text, "dim"))
                if cs.title
                else Content.assemble((time_text, "dim"))
            )
            if cs.first_prompt:
                prompt_lines = _format_prompt_lines(cs.first_prompt, max_width)
                item = ListItem(
                    *[Label(Content(ln)) for ln in prompt_lines],
                    Label(meta),
                    id=f"{prefix}-{i}",
                )
            else:
                item = ListItem(Label(meta), id=f"{prefix}-{i}")
            items.append(item)
        items.append(
            ListItem(Label("[dim]Cancel[/]", markup=True), id=f"{prefix}-cancel")
        )
        return items

    # -- Session log viewer --

    async def _show_log_picker(self, session: SessionInfo) -> None:
        """Choose which transcript to read, or open it straight away.

        A `claude` row already names one transcript, and a path with a single
        transcript needs no choice — both skip the picker.
        """
        self._selected_session = session
        sessions = get_sessions_for_path(session.path)

        if session.session_type == "chat" and session.claude_session_id:
            # A chat names its conversation, like a `claude` row — and its
            # directory may hold other sessions' transcripts.
            match = next(
                (c for c in sessions if c.session_id == session.claude_session_id),
                None,
            )
            if match is not None:
                await self._show_session_log(match)
                return

        if session.session_type == "claude":
            match = next(
                (c for c in sessions if c.session_id == session.claude_session_id),
                None,
            )
            if match is None:
                await self._show_error("Session log not found.")
                return
            await self._show_session_log(match)
            return

        self._log_sessions = sessions

        if len(sessions) == 1:
            await self._show_session_log(sessions[0])
            return

        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label(session.name, classes="form-label"),
                Static("View which session log?", classes="session-info"),
                PagingListView(
                    *self._build_claude_session_items(sessions, "lp"), id="log-picker"
                ),
                id="actions-panel",
            )
        )
        self.query_one("#log-picker").focus()

    async def _show_session_log(self, cs: ClaudeSession) -> None:
        """Open a Claude transcript read-only, without launching Claude.

        A log the parser cannot structure falls back to its raw lines with a
        banner saying so, rather than an error screen: Claude's entry shapes
        evolve, and a transcript you can still read and search beats one you
        cannot open at all. A file that cannot be *read* is a real error —
        there is nothing to fall back to.
        """
        messages: list[TranscriptMessage] = []
        raw_lines: list[str] = []
        parse_error: str | None = None
        try:
            messages = read_transcript(cs.jsonl_path)
        except ClaudeLogError as e:
            await self._show_error(str(e))
            return
        except Exception as e:
            # The traceback is the report: a shape the parser doesn't know is a
            # bug to fix, not just a view to degrade.
            debug.log_exception("claude.transcript_unparsed", e)
            debug.log(
                "tui.log_raw_fallback",
                log=debug.rp(cs.jsonl_path),
                session=debug.rid(cs.session_id),
                error=type(e).__name__,
            )
            try:
                raw_lines = read_raw_transcript(cs.jsonl_path)
            except ClaudeLogError as read_error:
                await self._show_error(str(read_error))
                return
            parse_error = f"{type(e).__name__}: {e}"

        # A fresh transcript starts unsearched; the regex/case choices persist,
        # like the transcript-search toggles do.
        self._log_session = cs
        self._log_messages = messages
        self._log_raw_lines = raw_lines
        self._log_parse_error = parse_error
        self._log_searching = False
        self._log_query = ""
        self._log_error = None
        try:
            await self._render_log_view()
        except Exception as e:
            # Rendering is the other half of the same risk: a transcript can
            # parse cleanly and still carry text that a widget refuses (a
            # `Collapsible` title is parsed as markup, for one). The raw view
            # builds nothing but `Static`s, so it is the floor to fall to.
            debug.log_exception("tui.log_render_failed", e)
            if parse_error is not None:
                # Already the raw view — there is no simpler thing to draw.
                await self._show_error(f"Could not display this log: {e}")
                return
            try:
                raw_lines = read_raw_transcript(cs.jsonl_path)
            except ClaudeLogError as read_error:
                await self._show_error(str(read_error))
                return
            self._log_messages = []
            self._log_raw_lines = raw_lines
            self._log_parse_error = f"{type(e).__name__}: {e}"
            await self._render_log_view()

    async def _render_log_view(self) -> None:
        """Mount the log viewer for `_log_session`, unhighlighted.

        This runs once per transcript. On a real log building these widgets
        costs about half a second, which is why searching never comes back
        here: `_apply_log_search` updates the bodies that are already mounted.

        Deliberately no `.hint` row, unlike the other views: everything one
        would say is already in the app footer, and a grey strip under a full
        screen of transcript reads as a second footer.
        """
        cs = self._log_session
        if cs is None:  # pragma: no cover - only reachable via _show_session_log
            return
        messages = self._log_messages

        await self._clear_main()
        self._on_log = True
        main = self.query_one("#main")

        # Widget, not Static: `_render_transcript` mixes in Collapsibles.
        body: list[Widget]
        if self._log_parse_error is not None:
            # Raw fallback: one row per line, still built through `_log_body`
            # so `/` highlighting and `n`/`N` work exactly as they do above.
            self._log_bodies = [_log_body(line) for line in self._log_raw_lines]
            body = [b.widget for b in self._log_bodies]
        elif messages:
            body, self._log_bodies = _render_transcript(messages)
        else:
            self._log_bodies = []
            body = [Static("[dim]This log has no messages.[/]", markup=True)]

        search = Input(
            value=self._log_query,
            placeholder="Search this transcript...",
            id="log-search",
            # Textual selects an Input's whole value on focus by default, which
            # would eat the query the first time focus came back to the box.
            select_on_focus=False,
        )
        status = Static(self._log_status_text(), id="log-search-status", markup=True)
        # Mounted always, shown only once `/` arms them, so the header and the
        # message pane don't shuffle when the box appears.
        search.display = self._log_searching
        status.display = self._log_searching

        header = cs.title or cs.first_prompt or cs.session_id
        banner: list[Widget] = []
        if self._log_parse_error is not None:
            banner.append(
                Static(
                    Content.assemble(
                        ("⚠ Could not read this transcript's structure — ", "b"),
                        "showing the raw log. ",
                        (self._log_parse_error, "dim"),
                    ),
                    id="log-raw-warning",
                )
            )

        await main.mount(
            Container(
                # Content, not markup: a title or first prompt is arbitrary
                # transcript text and a stray `[` would be parsed as a tag.
                Label(Content(_first_line(header, 80)), classes="form-label"),
                Static(
                    f"{cs.session_id}  ·  {_relative_time(cs.last_activity)}",
                    classes="session-info",
                ),
                *banner,
                search,
                status,
                # No hint row: the app footer already carries `/` and Escape,
                # and a second strip of grey text under a wall of transcript
                # reads as a second footer. Expanding a tool row is a Tab and
                # an Enter, which the fold's own ▶ marker gives away.
                VerticalScroll(*body, id="log-messages"),
                id="log-panel",
            )
        )

        self._log_spans = []
        self._log_matches = []
        self._log_match_index = -1
        self.refresh_bindings()
        self.query_one("#log-messages", VerticalScroll).focus()
        debug.log(
            "tui.log_view",
            session=debug.rid(cs.session_id),
            log=debug.rp(cs.jsonl_path),
            messages=len(messages),
            widgets=len(body),
            bodies=len(self._log_bodies),
            raw="yes" if self._log_parse_error is not None else "no",
        )

    def _log_matcher(self) -> Matcher | None:
        """Compile the viewer's query, recording a bad regex rather than raising.

        `ContentMode` doesn't apply here: the transcript has already been parsed
        into messages, so there is no raw JSON left to scan.
        """
        self._log_error = None
        query = self._log_query.strip()
        if not query:
            return None
        try:
            return claude_search.compile_matcher(
                query,
                regex=self._log_regex,
                mode=ContentMode.RAW,
                case_sensitive=self._log_case_sensitive,
            )
        except SearchError as e:
            self._log_error = str(e)
            return None

    def _start_log_search(self) -> None:
        """Scan the open transcript for the current query, off the event loop.

        Only the *matching* is threaded — applying the result touches mounted
        widgets and so has to happen on the event loop. That split is what keeps
        the search box from stuttering: nothing is unmounted, and the scan of a
        large transcript never blocks a keystroke.

        An empty or malformed query still runs a scan, with a `None` matcher: it
        is what clears the previous query's highlights.
        """
        self._log_search_token += 1
        self.workers.cancel_group(self, "log-search")
        matcher = self._log_matcher()
        debug.log(
            "log_search.start",
            query=debug.rv(self._log_query),
            chars=len(self._log_query),
            regex=self._log_regex,
            case_sensitive=self._log_case_sensitive,
            bodies=len(self._log_bodies),
            token=self._log_search_token,
            error=self._log_error or "none",
        )
        self._run_log_search(
            [body.text for body in self._log_bodies], matcher, self._log_search_token
        )

    @work(thread=True, exclusive=True, group="log-search")
    def _run_log_search(
        self, texts: list[str], matcher: Matcher | None, token: int
    ) -> None:
        spans = [_match_spans(text, matcher) for text in texts]
        self.call_from_thread(self._apply_log_search, token, spans)

    def _apply_log_search(self, token: int, spans: list[Spans]) -> None:
        """Repaint the bodies for a completed scan, if it is still the current one.

        As with the transcript search, the token — not worker cancellation — is
        the correctness mechanism: a result can already be queued on the event
        loop when the query changes again.
        """
        if token != self._log_search_token or not self._on_log:
            debug.log(
                "log_search.dropped",
                token=token,
                current=self._log_search_token,
                on_log=self._on_log,
            )
            return
        if len(spans) != len(self._log_bodies):  # pragma: no cover - guarded by token
            debug.log(
                "log_search.dropped",
                token=token,
                reason="body-count-changed",
                spans=len(spans),
                bodies=len(self._log_bodies),
            )
            return

        matches: list[Static] = []
        # Every mounted body is *checked*, but only the ones whose matches
        # actually moved are repainted: `Static.update` forces a layout refresh,
        # and a transcript has hundreds of bodies that a given query never
        # touches. Bodies start unhighlighted, so an absent previous entry is ().
        previous = self._log_spans
        # A fold opens if *any* body inside it matched, so the decision has to
        # be accumulated across bodies before it is applied — a run holding one
        # hit and nine misses would otherwise be closed again by the misses.
        # Keyed by id() because a widget's equality is not identity.
        folds: dict[int, tuple[Collapsible, bool]] = {}
        for index, (body, body_spans) in enumerate(zip(self._log_bodies, spans)):
            hit = bool(body_spans)
            was = previous[index] if index < len(previous) else ()
            if body_spans != was:
                body.widget.update(_highlight(body.text, body_spans))
                body.widget.set_class(hit, "log-match")
            if hit:
                matches.append(body.widget)
            for fold in body.folds:
                known = folds.get(id(fold))
                folds[id(fold)] = (fold, hit or (known is not None and known[1]))

        for fold, hit in folds.values():
            # A match opens its way out; everything else folds back up, so a new
            # query starts from the same view every time. Assigned only on a
            # change, since each one costs a refresh.
            if fold.collapsed is hit:
                fold.collapsed = not hit

        # Guarded: these tallies walk every body, and the whole point of the
        # in-place update is not to do per-body work on a keystroke.
        if debug.is_enabled():
            debug.log(
                "log_search.done",
                query=debug.rv(self._log_query),
                token=token,
                bodies=len(self._log_bodies),
                matching_bodies=len(matches),
                matches=sum(len(body_spans) for body_spans in spans),
                repainted=sum(
                    1
                    for index, body_spans in enumerate(spans)
                    if body_spans != (previous[index] if index < len(previous) else ())
                ),
                folds_open=sum(1 for _, hit in folds.values() if hit),
            )
        self._log_spans = spans
        self._log_matches = matches
        self._log_match_index = -1
        self.refresh_bindings()
        if matches:
            self._step_log_match(1)
        else:
            self._set_log_status()

    async def action_log_search(self) -> None:
        """Search the transcript on screen (bound to `/` in the log viewer)."""
        if not self._on_log:
            return
        await self._arm_log_search()

    async def _arm_log_search(self) -> None:
        """Reveal and focus the viewer's query box."""
        if not self.query("#log-search"):
            return  # pragma: no cover - the box is mounted with the viewer
        self._log_searching = True
        search = self.query_one("#log-search", Input)
        search.display = True
        self.query_one("#log-search-status", Static).display = True
        search.focus()

    async def _clear_log_search(self) -> None:
        """Drop the query, hide the box and clear the highlights."""
        self._log_searching = False
        self._log_query = ""
        if self.query("#log-search"):
            box = self.query_one("#log-search", Input)
            box.value = ""
            box.display = False
            self.query_one("#log-search-status", Static).display = False
        if self._log_debounce is not None:
            self._log_debounce.stop()
            self._log_debounce = None
        self._start_log_search()
        if self.query("#log-messages"):
            self.query_one("#log-messages", VerticalScroll).focus()

    @on(Input.Changed, "#log-search")
    def on_log_search_changed(self, event: Input.Changed) -> None:
        if event.value == self._log_query:
            return
        self._log_query = event.value
        if self._log_debounce is not None:
            self._log_debounce.stop()
        self._log_debounce = self.set_timer(
            self.SEARCH_DEBOUNCE, self._debounced_log_search
        )

    def _debounced_log_search(self) -> None:
        self._log_debounce = None
        self._start_log_search()

    @on(Input.Submitted, "#log-search")
    def on_log_search_submitted(self, event: Input.Submitted) -> None:
        """Hand focus to the messages, where `n`/`N` and the arrows work."""
        if self.query("#log-messages"):
            self.query_one("#log-messages", VerticalScroll).focus()

    def _log_status_text(self) -> str:
        """Mode line above the transcript, plus where `n`/`N` currently sits."""
        pattern = "regex" if self._log_regex else "literal"
        case = "match case" if self._log_case_sensitive else "ignore case"
        mode = f"[b]{pattern}[/] · [b]{case}[/]"
        if self._log_error is not None:
            return f"{mode}  [red]{escape(self._log_error)}[/]"
        if not self._log_query.strip():
            return mode
        total = len(self._log_matches)
        if not total:
            return f"{mode}  [dim]no matches[/]"
        position = self._log_match_index + 1 if self._log_match_index >= 0 else 1
        plural = "s" if total != 1 else ""
        return f"{mode}  [dim]{position} of {total} matching message{plural}[/]"

    def _set_log_status(self) -> None:
        if self.query("#log-search-status"):
            self.query_one("#log-search-status", Static).update(self._log_status_text())

    async def action_log_next_match(self) -> None:
        """Scroll to the next `/` match in the log viewer (bound to `n`)."""
        self._step_log_match(1)

    async def action_log_prev_match(self) -> None:
        """Scroll to the previous `/` match (bound to `N`)."""
        self._step_log_match(-1)

    def _step_log_match(self, step: int) -> None:
        """Move the current-match marker by `step`, wrapping at either end.

        Starting from -1 means the first `n` lands on the first match and the
        first `N` on the last, which is what a fresh search wants either way.
        """
        if not self._on_log or not self._log_matches:
            return
        if not self.query("#log-messages"):
            return  # pragma: no cover - the pane outlives the match list
        if 0 <= self._log_match_index < len(self._log_matches):
            self._log_matches[self._log_match_index].remove_class("log-match-current")
        self._log_match_index = (self._log_match_index + step) % len(self._log_matches)
        current = self._log_matches[self._log_match_index]
        current.add_class("log-match-current")
        self.query_one("#log-messages", VerticalScroll).scroll_to_widget(
            current, top=True
        )
        self._set_log_status()

    @on(ListView.Selected, "#log-picker")
    async def on_log_picker_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if item_id is None:  # pragma: no cover - ListItems always carry ids here
            return
        if item_id in ("lp-cancel", "lp-empty"):
            session = self._selected_session
            if session is None:  # pragma: no cover
                return
            # Preserve where the actions menu came from, so backing out of it
            # still returns to the search results rather than the home screen.
            await self._show_session_actions(
                session, from_search=self._actions_from_search
            )
            return
        await self._show_session_log(self._log_sessions[int(item_id.split("-", 1)[1])])

    # -- Fork flow --

    async def _open_pending_fork(self) -> None:
        """Enter the fork flow for a session that requested it via `Ctrl-A f`.

        The requesting session has just detached but is still alive, so it is
        listed on the home screen and present in `_session_map`; match it by
        path. If it can't be found we simply stay on the home screen rather
        than guessing.
        """
        target = self._pending_fork
        self._pending_fork = None
        if target is None:
            return
        resolved = target.resolve()
        for session in self._session_map.values():
            if session.path.resolve() != resolved:
                continue
            if not get_sessions_for_path(session.path):
                await self._show_error(
                    f"No Claude session found in {session.path} to fork."
                )
                return
            await self._show_fork_title_form(session)
            return

    async def _show_fork_title_form(self, session: SessionInfo) -> None:
        """Ask for the forked worktree's name."""
        self._selected_session = session
        self._forking = True
        self._fork_parent_path = session.path
        self._fork_source = None
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label("Fork Session", classes="form-label"),
                Static(
                    f"forking {session.name} ({BRANCH_ICON} {session.branch})",
                    classes="session-info",
                ),
                Label("Title:"),
                Input(placeholder="e.g. try-alternative", id="fork-title-input"),
                Static("[dim]Press Enter to continue[/]", markup=True, classes="hint"),
                id="create-panel",
            )
        )
        self.query_one("#fork-title-input").focus()

    async def _show_fork_branch_select(self) -> None:
        """Pick the base branch for the fork, defaulting to the parent's."""
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        await self._clear_main()
        main = self.query_one("#main")

        meta = read_session_meta(session.path)
        parent_base = meta.get("base_branch") or self._default_branch

        items = [
            ListItem(
                Label(f"Parent branch ({session.branch})"),
                id="fork-branch-parent",
            ),
            ListItem(
                Label(f"Parent's base ({parent_base})"),
                id="fork-branch-base",
            ),
            ListItem(Label("Another branch…"), id="fork-branch-other"),
        ]

        await main.mount(
            Container(
                Label("Select Base Branch", classes="form-label"),
                Static(
                    "the fork inherits this branch's commits",
                    classes="session-info",
                ),
                PagingListView(*items, id="fork-branch-list"),
                id="create-panel",
            )
        )
        self.query_one("#fork-branch-list").focus()

    async def _choose_fork_source(self) -> None:
        """Pick which conversation to fork, then create the worktree.

        A directory accumulates one Claude session per `claude` invocation, so
        there can be several candidates; with exactly one there is nothing to
        ask, matching the resume flow.
        """
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        sessions = get_sessions_for_path(session.path)
        self._fork_sessions = sessions

        if len(sessions) == 1:
            self._fork_source = sessions[0]
            await self._finalize_create()
            return

        await self._clear_main()
        main = self.query_one("#main")
        items = self._build_claude_session_items(sessions, "fp")
        await main.mount(
            Container(
                Label(session.name, classes="form-label"),
                Static("Fork which session?", classes="session-info"),
                PagingListView(*items, id="fork-picker"),
                id="actions-panel",
            )
        )
        self.query_one("#fork-picker").focus()

    # -- Rename flow --

    async def _show_rename(self, session: SessionInfo) -> None:
        self._selected_session = session
        await self._clear_main()
        main = self.query_one("#main")

        current_suffix = (
            session.tmux_session.split("/", 1)[1]
            if "/" in session.tmux_session
            else session.tmux_session
        )

        await main.mount(
            Container(
                Label(f"Rename: {session.name}", classes="form-label"),
                Static(""),
                Label("New name:"),
                Input(value=current_suffix, id="rename-input"),
                Static("[dim]Press Enter to rename[/]", markup=True, classes="hint"),
                id="create-panel",
            )
        )
        rename_input = self.query_one("#rename-input", Input)
        rename_input.focus()
        rename_input.cursor_position = len(rename_input.value)

    # -- Finish flow --

    async def _show_finish(self, session: SessionInfo) -> None:
        self._selected_session = session
        await self._clear_main()
        main = self.query_one("#main")

        branch = session.branch
        meta = read_session_meta(session.path)
        base = meta.get("base_branch", self._default_branch)

        # Check branch status
        try:
            unpushed = get_unpushed_commits(branch, cwd=self._project_cwd)
            merged = is_branch_merged(branch, base, cwd=self._project_cwd)
            has_remote = has_remote_branch(branch, cwd=self._project_cwd)
        except GitError:
            unpushed = []
            merged = False
            has_remote = False

        items: list[ListItem] = []

        if merged:
            status_text = f"Branch {branch} has been merged into {base}."
            items.append(ListItem(Label("Delete worktree"), id="finish-delete"))
            if has_remote:
                items.append(
                    ListItem(
                        Label("Delete worktree + remote branch"),
                        id="finish-delete-remote",
                    )
                )
        else:
            commit_count = len(unpushed)
            if commit_count > 0 and not has_remote:
                status_text = (
                    f"Branch {branch} has {commit_count} commit(s) "
                    f"not pushed to any remote."
                )
            elif commit_count > 0:
                status_text = f"Branch {branch} has {commit_count} unpushed commit(s)."
            else:
                status_text = f"Branch {branch} is up to date with origin."

            items.append(ListItem(Label("Push & Create PR"), id="finish-pr"))
            items.append(
                ListItem(
                    Label(f"Cherry-pick to {base}"),
                    id="finish-cherry-pick",
                )
            )
            items.append(ListItem(Label("Discard & Delete"), id="finish-discard"))

        items.append(ListItem(Label("[dim]Cancel[/]", markup=True), id="finish-cancel"))

        await main.mount(
            Container(
                Label(f"Finish: {session.name}", classes="form-label"),
                Static(status_text, classes="branch-status"),
                PagingListView(*items, id="finish-list"),
                id="finish-panel",
            )
        )
        self.query_one("#finish-list").focus()

    # -- Open terminal sub-menu --

    async def _show_terminal_mode(self, session: SessionInfo) -> None:
        self._selected_session = session
        await self._clear_main()
        main = self.query_one("#main")

        items = [
            ListItem(Label("This window (drop into shell)"), id="term-this"),
            ListItem(Label("New window"), id="term-window"),
            ListItem(Label("[dim]Cancel[/]", markup=True), id="term-cancel"),
        ]

        await main.mount(
            Container(
                Label(f"Open terminal: {session.name}", classes="form-label"),
                Static(str(session.path), classes="session-info"),
                PagingListView(*items, id="terminal-mode-list"),
                id="terminal-mode-panel",
            )
        )
        self.query_one("#terminal-mode-list").focus()

    @on(ListView.Selected, "#terminal-mode-list")
    async def on_terminal_mode_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        action = event.item.id

        if action == "term-window":
            try:
                open_terminal(session.path)
            except OSError as e:
                await self._show_error(str(e))
                return
            await self._show_session_actions(session)
        elif action == "term-this":
            shell = os.environ.get("SHELL", "/bin/sh")
            try:
                with self.suspend():
                    subprocess.run([shell], cwd=session.path, check=False)
            except OSError as e:
                await self._show_error(f"Failed to launch shell {shell!r}: {e}")
                return
            await self._show_session_actions(session)
        elif action == "term-cancel":
            await self._show_session_actions(session)

    # -- Confirmation dialog --

    async def _show_confirm_discard(self, session: SessionInfo) -> None:
        self._selected_session = session
        await self._clear_main()
        main = self.query_one("#main")

        branch = session.branch
        try:
            unpushed = get_unpushed_commits(branch, cwd=self._project_cwd)
        except GitError:
            unpushed = []

        if unpushed:
            warning = (
                f"{len(unpushed)} commit(s) will be lost.\n"
                "The branch will be deleted and cannot be recovered."
            )
        else:
            warning = "The worktree directory and branch will be removed."

        await main.mount(
            Container(
                Label(
                    f"Delete worktree {session.name}?",
                    classes="form-label",
                ),
                Static(warning, classes="warning-text"),
                PagingListView(
                    ListItem(Label("Delete"), id="confirm-yes"),
                    ListItem(Label("Cancel"), id="confirm-no"),
                    id="confirm-list",
                ),
                id="confirm-panel",
            )
        )
        self.query_one("#confirm-list").focus()

    # -- Create worktree flow --

    async def _show_create_form(self) -> None:
        # Plain create: make sure no leftover fork state turns this into a fork.
        self._forking = False
        self._fork_source = None
        self._fork_parent_path = None
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label("Create New Worktree", classes="form-label"),
                Static(""),
                Label("Title:"),
                Input(placeholder="e.g. fix-unit-tests", id="title-input"),
                Static("[dim]Press Enter to continue[/]", markup=True, classes="hint"),
                id="create-panel",
            )
        )
        self.query_one("#title-input").focus()

    async def _show_branch_select(self) -> None:
        await self._clear_main()
        main = self.query_one("#main")

        items: list[ListItem] = [
            ListItem(
                Label(f"Default branch ({self._default_branch}) — fetch & rebase"),
                id="branch-default",
            ),
            ListItem(
                Label(f"Current branch ({self._current_branch})"),
                id="branch-current",
            ),
        ]

        items.append(
            ListItem(
                Label("Another branch…"),
                id="branch-other",
            ),
        )

        await main.mount(
            Container(
                Label("Select Base Branch", classes="form-label"),
                PagingListView(*items, id="branch-list"),
                id="create-panel",
            )
        )
        self.query_one("#branch-list").focus()

    async def _show_branch_picker(self) -> None:
        """Show a filterable list of all local branches."""
        await self._clear_main()
        main = self.query_one("#main")

        try:
            branches = list_branches(cwd=self._project_cwd)
            if not self._forking:
                # Worktree branches are hidden as base-branch candidates for a
                # plain create, but they are exactly what a fork wants.
                branches = [b for b in branches if not b.startswith("worktree/")]
        except GitError:
            branches = []

        self._branch_picker_names: dict[str, str] = {}
        items: list[ListItem] = []
        for i, branch in enumerate(branches):
            item_id = f"bp-{i}"
            self._branch_picker_names[item_id] = branch
            items.append(ListItem(Label(branch), id=item_id))

        await main.mount(
            Container(
                Label("Select Branch", classes="form-label"),
                Input(placeholder="Type to filter...", id="branch-filter"),
                PagingListView(*items, id="branch-picker-list"),
                id="create-panel",
            )
        )
        self.query_one("#branch-filter").focus()

    async def _finalize_create(self) -> None:
        try:
            self._worktree_path = build_worktree_path(
                self._project_name, self._title_value, self._project_root
            )
        except ConfigError as e:
            await self._show_error(str(e))
            return

        if self._worktree_path.exists():
            await self._show_conflict()
            return

        await self._do_create_and_launch()

    async def _show_conflict(self) -> None:
        assert self._worktree_path is not None
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label(
                    f"Worktree already exists: {self._worktree_path.name}",
                    classes="form-label",
                ),
                Static(""),
                PagingListView(
                    ListItem(
                        Label("Connect to existing worktree"), id="conflict-connect"
                    ),
                    ListItem(
                        Label("Create new with numeric suffix"), id="conflict-suffix"
                    ),
                    id="conflict-list",
                ),
                id="conflict-panel",
            )
        )
        self.query_one("#conflict-list").focus()

    async def _do_create_and_launch(self) -> None:
        """Create the worktree and hand off to main() to launch it.

        Shared by the plain create flow and the fork flow — a non-None
        `_fork_source` is the only difference.
        """
        assert self._worktree_path is not None
        assert self._project_root is not None
        fork_id = self._fork_source.session_id if self._fork_source else None
        new_branch = f"worktree/{self._worktree_path.name}"
        try:
            create_worktree(
                self._worktree_path,
                self._start_point or self._base_branch,
                new_branch,
                cwd=self._project_cwd,
            )
            store_session_meta(
                self._worktree_path,
                self._base_branch,
                source_root=self._project_root,
                forked_from_session_id=fork_id,
                forked_from_worktree=self._fork_parent_path if fork_id else None,
            )
        except GitError as e:
            await self._show_error(str(e))
            return
        # Project config (copy/link/init) is applied in main() before launch,
        # uniformly across all connection modes.
        self._launch(
            LaunchTarget(
                self._project_name,
                self._worktree_path,
                None,
                "worktree",
                forked_from_session_id=fork_id,
                forked_from_worktree=self._fork_parent_path if fork_id else None,
            )
        )

    # -- Project switcher --

    def _build_project_items(self, filter_text: str = "") -> list[ListItem]:
        self._project_dir_paths = {}
        items: list[ListItem] = []
        query = filter_text.lower()
        for proj in self._available_projects:
            if query and query not in proj.name.lower():
                continue
            item_id = f"proj-{proj.name}"
            self._project_dir_paths[item_id] = proj
            if proj.name == self._project_name:
                label_text = f"{ICON_GREEN_CIRCLE} {proj.name}"
            else:
                label_text = f"   {proj.name}"
            items.append(ListItem(Label(label_text), id=item_id))
        return items

    async def _show_project_select(self) -> None:
        await self._clear_main()
        main = self.query_one("#main")

        items = self._build_project_items()

        await main.mount(
            Container(
                Label("Switch Project", classes="form-label"),
                Input(placeholder="Type to filter...", id="project-filter"),
                PagingListView(*items, id="project-list"),
                id="project-panel",
            )
        )
        self.query_one("#project-filter").focus()

    def _update_project_suggestion(self) -> None:
        """Set ghost text on the filter input based on the highlighted list item."""
        filter_input = self.query_one("#project-filter", Input)
        project_list = self.query_one("#project-list", ListView)
        typed = filter_input.value
        if len(project_list) > 0 and project_list.index is not None:
            item = project_list.children[project_list.index]
            if item.id and item.id in self._project_dir_paths:
                name = self._project_dir_paths[item.id].name
                if name.lower().startswith(typed.lower()):
                    filter_input._suggestion = typed + name[len(typed) :]
                    return
        filter_input._suggestion = ""

    # -- Event handlers --

    @on(Input.Changed, "#project-filter")
    async def on_project_filter_changed(self, event: Input.Changed) -> None:
        project_list = self.query_one("#project-list", ListView)
        await project_list.clear()
        for item in self._build_project_items(event.value):
            await project_list.append(item)
        if len(project_list) > 0:
            project_list.index = 0
        self._update_project_suggestion()

    @on(Input.Submitted, "#project-filter")
    async def on_project_filter_submitted(self, event: Input.Submitted) -> None:
        await self._select_highlighted_project()

    async def _select_highlighted_project(self) -> None:
        """Select whichever project is currently highlighted in the list."""
        project_list = self.query_one("#project-list", ListView)
        if len(project_list) == 0 or project_list.index is None:
            return
        item = project_list.children[project_list.index]
        item_id = item.id
        if item_id and item_id in self._project_dir_paths:
            self._project_cwd = self._project_dir_paths[item_id]
            self._searching = False
            self._search_query = ""
            try:
                self._init_git_info()
                await self._show_home()
            except (ConfigError, GitError) as e:
                await self._show_error(str(e))

    @on(ListView.Selected, "#project-list")
    async def on_project_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if item_id and item_id in self._project_dir_paths:
            self._project_cwd = self._project_dir_paths[item_id]
            try:
                self._init_git_info()
                await self._show_home()
            except (ConfigError, GitError) as e:
                await self._show_error(str(e))

    async def _on_key(self, event: events.Key) -> None:
        """Handle arrow keys and tab for filter autocomplete."""
        if not self.focused:
            return

        if self.focused.id == "log-search":
            if event.key == "escape":
                event.prevent_default()
                event.stop()
                await self._clear_log_search()
            return

        if self.focused.id == "chat-location-filter":
            if event.key == "escape":
                event.prevent_default()
                event.stop()
                await self._clear_chat_filter()
                return
            if event.key in ("down", "up") and self.query("#chat-location-list"):
                event.prevent_default()
                event.stop()
                listing = self.query_one("#chat-location-list", ListView)
                if event.key == "down":
                    listing.action_cursor_down()
                else:
                    listing.action_cursor_up()
            return

        if self.focused.id == "home-search":
            if event.key == "escape":
                event.prevent_default()
                event.stop()
                await self._clear_search()
                return
            if event.key in ("down", "up") and self.query("#home-list"):
                event.prevent_default()
                event.stop()
                home_list = self.query_one("#home-list", ListView)
                if len(home_list) == 0:
                    return
                step = 1 if event.key == "down" else -1
                idx = home_list.index or 0
                # Skip separator rows so the highlight always lands on a session.
                candidate = idx + step
                while 0 <= candidate < len(home_list):
                    if not home_list.children[candidate].disabled:
                        home_list.index = candidate
                        return
                    candidate += step
            return

        if self.focused.id == "branch-filter":
            branch_list_nodes = self.query("#branch-picker-list")
            if not branch_list_nodes:
                return
            branch_list = self.query_one("#branch-picker-list", ListView)

            if event.key in ("down", "up"):
                event.prevent_default()
                event.stop()
                if len(branch_list) == 0:
                    return
                idx = branch_list.index or 0
                if event.key == "down":
                    idx = min(idx + 1, len(branch_list) - 1)
                else:
                    idx = max(idx - 1, 0)
                branch_list.index = idx
            return

        if self.focused.id != "project-filter":
            return

        project_list_nodes = self.query("#project-list")
        if not project_list_nodes:
            return
        project_list = self.query_one("#project-list", ListView)

        if event.key in ("down", "up"):
            event.prevent_default()
            event.stop()
            if len(project_list) == 0:
                return
            idx = project_list.index or 0
            if event.key == "down":
                idx = min(idx + 1, len(project_list) - 1)
            else:
                idx = max(idx - 1, 0)
            project_list.index = idx
            self._update_project_suggestion()

        elif event.key == "tab":
            event.prevent_default()
            event.stop()
            filter_input = self.query_one("#project-filter", Input)
            if filter_input._suggestion:
                filter_input.value = filter_input._suggestion
                filter_input.cursor_position = len(filter_input.value)
                filter_input._suggestion = ""

    @on(ListView.Selected, "#home-list")
    async def on_home_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        debug.log("tui.selected", list="home", id=debug.rid(item_id))
        if item_id == "action-create":
            await self._show_create_form()
        elif item_id == "action-direct":
            await self._launch_direct_session()
        elif item_id == "action-chat":
            await self._show_chat_title_form()
        elif item_id == "action-switch-project":
            await self._show_project_select()
        elif item_id == "action-toggle-quick-terminal":
            await self._toggle_quick_terminal()
        elif item_id and item_id in self._session_map:
            await self._show_session_actions(self._session_map[item_id])

    async def _toggle_quick_terminal(self) -> None:
        if not quick_terminal_key():
            return
        current = load_settings().quick_terminal_enabled is True
        new_value = not current
        save_settings(Settings(quick_terminal_enabled=new_value))
        if new_value:
            enable_quick_terminal_binding()
        else:
            disable_quick_terminal_binding()
        await self._show_home()

    async def _launch_direct_session(self) -> None:
        await self._show_direct_title_form()

    async def _show_direct_title_form(self) -> None:
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label("New Project-Root Session", classes="form-label"),
                Static(
                    Content.assemble(
                        (f"Runs in {self._project_root}", "dim"),
                        (f"  ({BRANCH_ICON} {self._root_branch})", "dim"),
                    )
                ),
                Static(""),
                Label("Title (optional):"),
                Input(placeholder="e.g. fix-unit-tests", id="direct-title-input"),
                Static("[dim]Press Enter to launch[/]", markup=True, classes="hint"),
                id="create-panel",
            )
        )
        self.query_one("#direct-title-input", Input).focus()

    def _taken_session_names(self) -> set[str]:
        """Session names a new session must not reuse.

        Running sessions, open records (a stopped or parked session still
        owns its name — reusing it would overwrite the record) and every
        worktree's own name, live or not.
        """
        return (
            self._active_sessions
            | set(self._open_sessions)
            | {
                session_name(self._project_name, wt.name)
                for wt in self._existing_worktrees
            }
            # A closed chat is resumable under its name, so it keeps it.
            | set(self._chat_metas)
        )

    def _previous_chats(self) -> list[chats.ChatMeta]:
        """This project's chats with neither a tmux session nor an open record."""
        return [
            meta
            for name, meta in self._chat_metas.items()
            if name not in self._active_sessions and name not in self._open_sessions
        ]

    # -- New chat --

    async def _show_chat_title_form(self) -> None:
        await self._clear_main()
        main = self.query_one("#main")
        await main.mount(
            Container(
                Label("New Chat", classes="form-label"),
                Static(
                    "[dim]For questions and conversation rather than work. "
                    "Next: choose where it runs.[/]",
                    markup=True,
                ),
                Static(""),
                Label("Title (optional):"),
                Input(placeholder="e.g. fix-unit-tests", id="chat-title-input"),
                Static("[dim]Press Enter to continue[/]", markup=True, classes="hint"),
                id="create-panel",
            )
        )
        self.query_one("#chat-title-input", Input).focus()

    @on(Input.Submitted, "#chat-title-input")
    async def on_chat_title_submitted(self, event: Input.Submitted) -> None:
        self._chat_title = event.value.strip()
        self._chat_filter_mode = "name"
        self._chat_filter_query = ""
        self._chat_text_matches = None
        await self._show_chat_location()

    def _chat_worktrees_by_recency(self) -> list[Path]:
        """Worktrees, most recently *used* first — the likeliest place to ask.

        Use is the newest transcript's activity; a worktree with none falls back
        to its creation time.
        """
        latest = self._claude_session_data().path_to_latest

        def key(wt: Path) -> float:
            cs = latest.get(str(wt))
            if cs is not None and cs.last_activity is not None:
                return cs.last_activity.timestamp()
            return self._creation_times.get(str(wt), 0.0)

        return sorted(self._existing_worktrees, key=key, reverse=True)

    async def _show_chat_location(self) -> None:
        await self._clear_main()
        self._on_chat_location = True
        preview = next_session_name(
            self._project_name,
            self._chat_title,
            self._taken_session_names(),
            fallback=DEFAULT_CHAT_TITLE,
        ).split("/", 1)[1]
        main = self.query_one("#main")
        search = Input(id="chat-location-filter", select_on_focus=False)
        search.display = False
        await main.mount(
            Container(
                Label(
                    Content.assemble(
                        (f"New chat: {preview}", "bold"),
                        ("  — where should it run?", "dim"),
                    ),
                    classes="form-label",
                ),
                search,
                Static("", id="chat-location-status"),
                PagingListView(id="chat-location-list"),
                Static(
                    "[dim]Enter start · / filter worktrees by name · "
                    "s filter by transcript text · Esc back[/]",
                    markup=True,
                    classes="hint",
                ),
                id="chat-location-panel",
            )
        )
        await self._refresh_chat_locations()
        self.query_one("#chat-location-list", ListView).focus()
        self.refresh_bindings()

    def _queue_chat_refresh(self) -> None:
        """Rebuild the location rows soon, after any rebuild already running.

        Not `exclusive=True`: that cancels a running rebuild, which can stop
        it between clearing the list and appending its rows, or part-way
        through appending — leaving a half-built list, or rows whose ids the
        next rebuild then mounts again. Each rebuild reads the current
        filter, so running them in turn is always right.
        """
        self.run_worker(self._refresh_chat_locations(), group="chat-loc")

    async def _refresh_chat_locations(self) -> None:
        """Rebuild the location rows for the current filter.

        project-root and scratch are always offered; the filter only narrows the
        worktrees, which is where there are too many to scan by eye.
        Serialised by `_chat_refresh_lock` (see `_queue_chat_refresh`).
        """
        async with self._chat_refresh_lock:
            await self._rebuild_chat_locations()

    async def _rebuild_chat_locations(self) -> None:
        if not self.query("#chat-location-list"):
            return
        listing = self.query_one("#chat-location-list", ListView)
        await listing.clear()
        self._chat_locations = {"cl-root": self._project_root, "cl-scratch": None}
        items = [
            ListItem(
                Label(
                    Content.assemble(
                        (ROOT_LOCATION, "bold"),
                        (f"  ({BRANCH_ICON} {self._root_branch})", "dim"),
                    )
                ),
                id="cl-root",
            ),
            ListItem(
                Label(
                    Content.assemble(
                        (SCRATCH_LOCATION, "bold"),
                        (
                            "  (shared scratch directory outside the repo; "
                            "each chat gets a sub-directory)",
                            "dim",
                        ),
                    )
                ),
                id="cl-scratch",
            ),
        ]
        query = self._chat_filter_query.strip().lower()
        latest = self._claude_session_data().path_to_latest
        shown = 0
        for i, wt in enumerate(self._chat_worktrees_by_recency()):
            if self._chat_filter_mode == "name":
                if query and query not in wt.name.lower():
                    continue
            elif (
                self._chat_text_matches is not None
                and wt not in self._chat_text_matches
            ):
                continue
            item_id = f"cl-wt-{i}"
            self._chat_locations[item_id] = wt
            cs = latest.get(str(wt))
            when = _relative_time(cs.last_activity) if cs else ""
            items.append(
                ListItem(
                    Label(Content.assemble((wt.name, ""), (f"  {when}", "dim"))),
                    id=item_id,
                )
            )
            shown += 1
        filtering = bool(query) and (
            self._chat_filter_mode == "name" or self._chat_text_matches is not None
        )
        if filtering and not shown:
            items.append(
                ListItem(
                    Static("no matching worktrees", classes="separator-item"),
                    disabled=True,
                )
            )
        await listing.extend(items)
        listing.index = 0
        debug.log(
            "tui.chat_locations",
            mode=self._chat_filter_mode,
            query=debug.rv(query) if query else "none",
            worktrees=shown,
        )

    def _open_chat_filter(self, mode: str) -> None:
        """`/` (worktree names) or `s` (transcript text) on the location picker."""
        if not self._on_chat_location or not self.query("#chat-location-filter"):
            return
        if mode != self._chat_filter_mode:
            self._chat_filter_mode = mode
            self._chat_text_matches = None
            self._start_chat_filter()
        box = self.query_one("#chat-location-filter", Input)
        box.placeholder = (
            "Filter worktrees by name..."
            if mode == "name"
            else "Filter worktrees by what their sessions said..."
        )
        box.display = True
        box.focus()

    @on(Input.Changed, "#chat-location-filter")
    def on_chat_filter_changed(self, event: Input.Changed) -> None:
        if event.value == self._chat_filter_query:
            return
        self._chat_filter_query = event.value
        if self._chat_filter_mode == "name":
            self._queue_chat_refresh()
            return
        if self._chat_debounce is not None:
            self._chat_debounce.stop()
        self._chat_debounce = self.set_timer(
            self.SEARCH_DEBOUNCE, self._start_chat_filter
        )

    @on(Input.Submitted, "#chat-location-filter")
    def on_chat_filter_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#chat-location-list", ListView).focus()

    def _start_chat_filter(self) -> None:
        """Apply the current filter; a text query scans transcripts off-thread."""
        self._chat_debounce = None
        self._chat_search_token += 1
        self.workers.cancel_group(self, "chat-text-search")
        query = self._chat_filter_query.strip()
        status = ""
        if self._chat_filter_mode == "text":
            self._chat_text_matches = None
            if len(query) >= self.SEARCH_MIN_QUERY:
                status = "searching transcripts…"
                self._run_chat_text_search(query, self._chat_search_token)
            elif query:
                status = f"type at least {self.SEARCH_MIN_QUERY} characters"
        self._set_chat_status(status)
        self._queue_chat_refresh()

    def _set_chat_status(self, text: str) -> None:
        if self.query("#chat-location-status"):
            self.query_one("#chat-location-status", Static).update(
                Content.styled(text, "dim")
            )

    @work(thread=True, exclusive=True, group="chat-text-search")
    def _run_chat_text_search(self, query: str, token: int) -> None:
        """Which worktrees have a transcript whose messages match `query`."""
        worker = get_current_worker()
        matcher = claude_search.compile_matcher(
            query, regex=False, mode=ContentMode.TEXT
        )
        logs = claude_search.list_session_logs(None, self._existing_worktrees)
        matched: set[Path] = set()
        try:
            for _, hits in claude_search.iter_hits(
                logs, matcher, is_cancelled=lambda: worker.is_cancelled
            ):
                for hit in hits:
                    wt = self._matching_worktree(hit.session.cwd)
                    if wt is not None:
                        matched.add(wt)
        except RuntimeError:  # pragma: no cover - app shut down mid-scan
            return
        if worker.is_cancelled:  # pragma: no cover - racy early out
            return
        self.call_from_thread(
            self._apply_chat_text_search, token, query, matched, len(logs)
        )

    def _apply_chat_text_search(
        self, token: int, query: str, matched: set[Path], scanned: int
    ) -> None:
        if token != self._chat_search_token or not self._on_chat_location:
            debug.log("tui.chat_text_search", outcome="stale")
            return
        self._chat_text_matches = matched
        noun = "worktree" if len(matched) == 1 else "worktrees"
        self._set_chat_status(f"{len(matched)} {noun} mention “{query}”")
        debug.log(
            "tui.chat_text_search",
            outcome="done",
            query=debug.rv(query),
            logs=scanned,
            worktrees=len(matched),
        )
        self._queue_chat_refresh()

    async def _clear_chat_filter(self) -> None:
        self._chat_filter_query = ""
        self._chat_text_matches = None
        self._chat_search_token += 1
        self.workers.cancel_group(self, "chat-text-search")
        if self._chat_debounce is not None:
            self._chat_debounce.stop()
            self._chat_debounce = None
        if self.query("#chat-location-filter"):
            box = self.query_one("#chat-location-filter", Input)
            box.value = ""
            box.display = False
        self._set_chat_status("")
        await self._refresh_chat_locations()
        if self.query("#chat-location-list"):
            self.query_one("#chat-location-list", ListView).focus()

    def _stop_chat_location(self) -> None:
        self._on_chat_location = False
        self._chat_search_token += 1
        self.workers.cancel_group(self, "chat-text-search")
        if self._chat_debounce is not None:
            self._chat_debounce.stop()
            self._chat_debounce = None

    @on(ListView.Selected, "#chat-location-list")
    def on_chat_location_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id or ""
        if item_id not in self._chat_locations:
            return  # pragma: no cover - the disabled "no matches" row
        path = self._chat_locations[item_id]
        if path is None:
            path = get_chat_scratch_dir(self._project_name)
        tmux_name = next_session_name(
            self._project_name,
            self._chat_title,
            self._taken_session_names(),
            fallback=DEFAULT_CHAT_TITLE,
        )
        debug.log(
            "tui.new_chat",
            tmux=debug.rv(tmux_name),
            location=_chat_location_kind(item_id),
            path=debug.rp(path),
        )
        self._launch(
            LaunchTarget(
                self._project_name,
                path,
                tmux_name,
                "chat",
                session_id=str(uuid.uuid4()),
            )
        )

    @on(ListView.Selected, "#session-actions")
    async def on_session_action_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        action = event.item.id

        if action == "sa-connect":
            self._launch(
                LaunchTarget(
                    session.project,
                    session.path,
                    session.tmux_session,
                    session.session_type,
                    None,
                )
            )
        elif action == "sa-launch":
            self._launch(
                LaunchTarget(
                    session.project,
                    session.path,
                    session.tmux_session,
                    session.session_type,
                    None,
                    # A chat records its conversation from the start, so its
                    # row can tell it apart from others in the same directory.
                    session_id=str(uuid.uuid4())
                    if session.session_type == "chat"
                    else None,
                )
            )
        elif action == "sa-remove-chat":
            await self._remove_chat(session)
        elif action == "sa-resume-chat":
            self._launch(
                LaunchTarget(
                    session.project,
                    session.path,
                    session.tmux_session,
                    "chat",
                    session.claude_session_id,
                )
            )
        elif action == "sa-resume":
            tmux_name, session_type = self._resume_target(
                session.project, session.path, session, session.claude_session_id
            )
            self._launch(
                LaunchTarget(
                    session.project,
                    session.path,
                    tmux_name,
                    session_type,
                    session.claude_session_id,
                )
            )
        elif action == "sa-options":
            self._edit_launch_options(session)
        elif action == "sa-resume-picker":
            await self._show_resume_session_picker(session)
        elif action == "sa-fork":
            await self._show_fork_title_form(session)
        elif action == "sa-viewlog":
            await self._show_log_picker(session)
        elif action in ("sa-park", "sa-stop", "sa-terminate"):
            await self._end_session(
                session,
                terminate=action == "sa-terminate",
                park=action == "sa-park",
            )
        elif action == "sa-terminal":
            await self._show_terminal_mode(session)
        elif action == "sa-vscode":
            try:
                open_vscode(session.path)
            except OSError as e:
                await self._show_error(str(e))
        elif action == "sa-rename":
            await self._show_rename(session)
        elif action == "sa-finish":
            await self._show_finish(session)
        elif action == "sa-cancel":
            if self._actions_from_search:
                await self._show_session_search(restore=True)
                return
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))

    @on(ListView.Selected, "#finish-list")
    async def on_finish_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        action = event.item.id

        if action == "finish-pr":
            await self._do_push_and_pr(session)
        elif action == "finish-cherry-pick":
            await self._do_cherry_pick(session)
        elif action == "finish-discard":
            self._finish_action = "discard"
            await self._show_confirm_discard(session)
        elif action == "finish-delete":
            self._finish_action = "delete"
            await self._do_delete_worktree(session, remove_remote=False)
        elif action == "finish-delete-remote":
            self._finish_action = "delete-remote"
            await self._do_delete_worktree(session, remove_remote=True)
        elif action == "finish-cancel":
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))

    @on(ListView.Selected, "#resume-picker")
    async def on_resume_picker_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        item_id = event.item.id
        if item_id in ("rp-cancel", "rp-empty"):
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))
            return
        idx = int(item_id.split("-", 1)[1])
        cs = self._resume_sessions[idx]
        self._launch_resume(session, cs)

    @on(ListView.Selected, "#confirm-list")
    async def on_confirm_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover

        if event.item.id == "confirm-yes":
            await self._do_delete_worktree(session, remove_remote=False)
        else:
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))

    # -- Finish operations --

    async def _do_push_and_pr(self, session: SessionInfo) -> None:
        branch = session.branch
        try:
            push_branch(branch, cwd=self._project_cwd)
        except GitError as e:
            await self._show_error(f"Push failed: {e}")
            return

        # Spin up a background Claude session to create the PR
        pr_session_name = f"{session.project}/pr-{session.name}"
        allowed = "Bash(git:*) Bash(gh:*)"
        model = launch_options.default_model(session.path).model
        wraps = provider.enabled()
        model_arg = f"--model {shlex.quote(model)} " if model and not wraps else ""
        head = (
            " ".join(
                shlex.quote(part) for part in provider.command_prefix(session.path)
            )
            if wraps
            else "claude"
        )
        command = (
            f'{head} -p {model_arg}--allowedTools "{allowed}" '
            f'"Push this branch and create a PR. '
            f'Follow project conventions from CLAUDE.md."'
        )
        try:
            create_session_with_command(pr_session_name, session.path, command)
        except Exception as e:  # pragma: no cover
            await self._show_error(f"Failed to start PR session: {e}")
            return

        try:
            self._init_git_info()
            await self._show_home()
        except (ConfigError, GitError) as e:  # pragma: no cover
            await self._show_error(str(e))

    async def _do_cherry_pick(self, session: SessionInfo) -> None:
        branch = session.branch
        meta = read_session_meta(session.path)
        base = meta.get("base_branch", self._default_branch)

        try:
            cherry_pick_branch(branch, base, cwd=self._project_cwd)
        except GitError as e:
            await self._show_error(f"Cherry-pick failed: {e}")
            return

        await self._do_delete_worktree(session, remove_remote=False)

    async def _do_delete_worktree(
        self, session: SessionInfo, remove_remote: bool
    ) -> None:
        # Removing the worktree ends the session for good, so forget it too —
        # otherwise it would come back as a stopped row pointing at nothing.
        if session.is_active:
            try:
                kill_session(session.tmux_session)
            except TmuxError:
                pass
        session_state.mark_closed(session.tmux_session)

        # Remove git worktree
        try:
            remove_worktree(session.path, cwd=self._project_cwd)
        except GitError as e:
            await self._show_error(f"Worktree removal failed: {e}")
            return

        # Delete the branch
        try:
            delete_branch(session.branch, remote=remove_remote, cwd=self._project_cwd)
        except GitError:
            pass  # Branch may already be gone

        try:
            self._init_git_info()
            await self._show_home()
        except (ConfigError, GitError) as e:  # pragma: no cover
            await self._show_error(str(e))

    @on(ListView.Selected, "#tmux-install-list")
    async def on_tmux_install_selected(self, event: ListView.Selected) -> None:
        if event.item.id == "install-tmux":
            try:
                install_tmux()
                self._init_git_info()
                await self._show_home()
            except (TmuxError, ConfigError, GitError) as e:
                await self._show_error(str(e))
        else:
            self.exit()

    @on(Input.Submitted, "#direct-title-input")
    async def on_direct_title_submitted(self, event: Input.Submitted) -> None:
        tmux_name = next_session_name(
            self._project_name,
            event.value,
            self._taken_session_names(),
            fallback=DEFAULT_SESSION_TITLE,
        )
        # The project root, not the cwd: run from inside a worktree, the cwd
        # would put a "project-root" session in that worktree.
        project_path = self._project_root or self._project_cwd or Path.cwd()
        debug.log(
            "tui.root_session",
            tmux=debug.rv(tmux_name),
            titled=bool(slugify(event.value)),
            path=debug.rp(project_path),
        )
        self._launch(
            LaunchTarget(
                self._project_name,
                project_path,
                tmux_name,
                "direct",
                None,
            )
        )

    @on(Input.Submitted, "#rename-input")
    async def on_rename_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        session = self._selected_session
        if not value or session is None:
            return
        new_tmux_name = f"{session.project}/{slugify(value)}"
        if new_tmux_name == session.tmux_session:
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))
            return
        try:
            rename_session(session.tmux_session, new_tmux_name)
            session_state.rename(session.tmux_session, new_tmux_name)
            chats.rename(session.tmux_session, new_tmux_name, session.project)
            self._init_git_info()
            await self._show_home()
        except TmuxError as e:
            await self._show_error(str(e))
        except (ConfigError, GitError) as e:  # pragma: no cover
            await self._show_error(str(e))

    @on(Input.Submitted, "#title-input")
    async def on_title_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if not value:
            return
        self._title_value = value
        await self._show_branch_select()

    @on(Input.Submitted, "#fork-title-input")
    async def on_fork_title_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if not value:
            return
        self._title_value = value
        await self._show_fork_branch_select()

    @on(ListView.Selected, "#fork-branch-list")
    async def on_fork_branch_selected(self, event: ListView.Selected) -> None:
        session = self._selected_session
        if session is None:
            return  # pragma: no cover
        self._start_point = ""
        if event.item.id == "fork-branch-parent":
            self._base_branch = session.branch
            await self._choose_fork_source()
        elif event.item.id == "fork-branch-base":
            meta = read_session_meta(session.path)
            self._base_branch = meta.get("base_branch") or self._default_branch
            await self._choose_fork_source()
        elif event.item.id == "fork-branch-other":
            await self._show_branch_picker()

    @on(ListView.Selected, "#fork-picker")
    async def on_fork_picker_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if item_id in ("fp-cancel", "fp-empty"):
            try:
                await self._show_home()
            except (ConfigError, GitError) as e:  # pragma: no cover
                await self._show_error(str(e))
            return
        idx = int(item_id.split("-", 1)[1])
        self._fork_source = self._fork_sessions[idx]
        await self._finalize_create()

    @on(ListView.Selected, "#branch-list")
    async def on_branch_selected(self, event: ListView.Selected) -> None:
        if event.item.id == "branch-current":
            self._base_branch = self._current_branch
            self._start_point = ""
            await self._finalize_create()
        elif event.item.id == "branch-default":
            self._base_branch = self._default_branch
            self._start_point = ""
            try:
                fetch_branch(self._default_branch, cwd=self._project_cwd)
                self._start_point = f"origin/{self._default_branch}"
            except GitError:
                pass  # Offline or no remote — proceed with local state
            await self._finalize_create()
        elif event.item.id == "branch-other":
            await self._show_branch_picker()

    @on(Input.Changed, "#branch-filter")
    async def on_branch_filter_changed(self, event: Input.Changed) -> None:
        branch_list = self.query_one("#branch-picker-list", ListView)
        await branch_list.clear()
        query = event.value.lower()
        for item_id, name in self._branch_picker_names.items():
            if query and query not in name.lower():
                continue
            await branch_list.append(ListItem(Label(name), id=item_id))
        if len(branch_list) > 0:
            branch_list.index = 0

    @on(Input.Submitted, "#branch-filter")
    async def on_branch_filter_submitted(self, event: Input.Submitted) -> None:
        await self._select_highlighted_branch()

    async def _after_base_branch_chosen(self) -> None:
        """Continue once `_base_branch` is set.

        A fork still has to pick which conversation it inherits; a plain create
        goes straight to making the worktree.
        """
        if self._forking:
            await self._choose_fork_source()
        else:
            await self._finalize_create()

    async def _select_highlighted_branch(self) -> None:
        branch_list = self.query_one("#branch-picker-list", ListView)
        if len(branch_list) == 0 or branch_list.index is None:
            return
        item = branch_list.children[branch_list.index]
        if item.id and item.id in self._branch_picker_names:
            self._base_branch = self._branch_picker_names[item.id]
            await self._after_base_branch_chosen()

    @on(ListView.Selected, "#branch-picker-list")
    async def on_branch_picker_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id
        if item_id and item_id in self._branch_picker_names:
            self._base_branch = self._branch_picker_names[item_id]
            await self._after_base_branch_chosen()

    @on(ListView.Selected, "#conflict-list")
    async def on_conflict_selected(self, event: ListView.Selected) -> None:
        assert self._worktree_path is not None
        if event.item.id == "conflict-connect":
            self._launch(
                LaunchTarget(
                    self._project_name,
                    self._worktree_path,
                    None,
                    "worktree",
                    None,
                )
            )
        elif event.item.id == "conflict-suffix":
            suffix = 2
            while (
                self._worktree_path.parent / f"{self._worktree_path.name}-{suffix}"
            ).exists():
                suffix += 1
            self._worktree_path = (
                self._worktree_path.parent / f"{self._worktree_path.name}-{suffix}"
            )
            await self._do_create_and_launch()

    async def action_go_back(self) -> None:
        if len(self.query("#home-list")) > 0:
            # On the home screen escape quits — unless a filter is active, in
            # which case it drops the filter first.
            if self._searching or self._search_query:
                await self._clear_search()
                return
            self.exit()
        elif self._on_log and (self._log_searching or self._log_query):
            # In the log viewer escape drops the search before leaving the view.
            await self._clear_log_search()
        elif self._on_chat_location and self._chat_filter_query:
            await self._clear_chat_filter()
        elif self._on_message_detail:
            # Back from one message to the list, highlight where it was.
            await self._show_messages(restore=True)
        elif self._actions_from_search and not self._on_search:
            # Back out of a result's actions menu into the results it came from.
            await self._show_session_search(restore=True)
        else:
            # Leaving the search view keeps `_transcript_query`, so `s` reopens
            # on the same query (and rescans, since transcripts move on).
            try:
                await self._show_home()
            except (ConfigError, GitError):
                self.exit()


def _message_row_content(row: broadcast.StatusRow) -> Content:
    """One line of the message log, plus the message's first line under it.

    `Content.assemble`, not markup: the message text is the sender's.
    """
    p = row.payload
    if p is None:
        return Content.assemble((row.entry, "dim"), ("  unreadable", "$error"))
    first = p.message.strip().splitlines()[0] if p.message.strip() else ""
    if len(first) > 90:
        first = first[:89] + "…"
    expired = datetime.now(p.expires.tzinfo) >= p.expires
    parts: list[str | tuple[str, str]] = [
        (p.created.astimezone().strftime("%a %H:%M  "), "dim"),
        (p.kind, "bold"),
        f" to {p.scope_label}",
        (f"  · {row.signer or 'unknown signer'}", "dim"),
        (f"  ✓{row.delivered}", "$success"),
    ]
    if row.rejected:
        parts.append((f" ✗{row.rejected}", "$error"))
    if expired:
        parts.append(("  expired", "dim"))
    parts.append((f"\n“{first}”", ""))
    return Content.assemble(*parts)


def _last_used(cs: ClaudeSession | None, fallback: float) -> float:
    """When a previous session was last used: its transcript, else `fallback`."""
    if cs is not None and cs.last_activity is not None:
        return cs.last_activity.timestamp()
    return fallback


def _iso_timestamp(stamp: str) -> float:
    """Epoch seconds for an ISO-8601 stamp, 0.0 if it won't parse.

    >>> _iso_timestamp("1970-01-01T00:01:00+00:00")
    60.0
    >>> _iso_timestamp("")
    0.0
    """
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return 0.0


def _row_prefix(session_type: str) -> str:
    """Home-row widget id prefix for a non-worktree session.

    >>> _row_prefix("chat"), _row_prefix("direct")
    ('ch-', 'ds-')
    """
    return "ch-" if session_type == "chat" else "ds-"


def _chat_location_kind(item_id: str) -> str:
    """`root`, `scratch` or `worktree`, for the debug log (never the name).

    >>> _chat_location_kind("cl-wt-3")
    'worktree'
    """
    return {"cl-root": "root", "cl-scratch": "scratch"}.get(item_id, "worktree")


def _check_prerequisites() -> list[str]:
    """Validate environment before launching the TUI. Returns a list of issues."""
    issues: list[str] = []

    try:
        get_repo_root()
    except GitError:
        issues.append(
            "Not inside a git repository.\n"
            "Run fujimoto from within a git project directory, or name one "
            "with --project NAME|PATH."
        )

    return issues


def _session_branch(working_dir: Path) -> str:
    """Branch a session's directory is on, for display on a stopped row."""
    try:
        return get_current_branch(working_dir)
    except GitError:
        return ""


def _chat_system_prompt(
    project: str, working_dir: Path, files_dir: Path | None = None
) -> str:
    """Tell a chat what it is for, where it is, and that work is a decision.

    Soft on purpose: a chat may well end in work, but the user should choose
    where that happens rather than find it done in a shared directory. A chat
    in the project's shared scratch directory (`files_dir` set) is also told
    to keep any files in its own sub-directory.
    """
    if files_dir is not None:
        return (
            f"This is a fujimoto chat session for project '{project}': it is "
            "for conversation and questions rather than implementation work. "
            f"It is running in {working_dir}, a scratch directory outside the "
            "repository that the project's other chats share, so the "
            "project's files are not here. If you need to write any files, "
            f"put them in {files_dir}, this chat's own sub-directory, never "
            "directly in the shared directory. If work comes up that means "
            "changing the project's files, make sure the user deliberately "
            "decides where it should happen (for example a new fujimoto "
            "worktree session) first."
        )
    try:
        root = get_main_worktree_root(working_dir)
    except GitError:
        root = None
    if root is None:
        where = (
            "a temporary scratch directory outside any repository, so the "
            "project's files are not here"
        )
    elif root == working_dir:
        where = "the project root (the main clone), which other sessions may share"
    else:
        where = (
            f"the worktree '{working_dir.name}', which belongs to another "
            "session's work"
        )
    return (
        f"This is a fujimoto chat session for project '{project}': it is for "
        "conversation and questions rather than implementation work. It is "
        f"running in {where}. If work comes up that means changing files, "
        "don't start it here without asking: make sure the user deliberately "
        "decides where it should happen (for example a new fujimoto worktree "
        "session) first."
    )


def _session_parent(
    session_type: str, working_dir: Path, tmux_name: str, explicit: str | None
) -> str | None:
    """The peer address of the session that started this one, if any.

    A worktree keeps it in `meta.json`; everything else — a chat in
    particular, which may sit in *another* session's worktree — on its record.
    """
    if explicit:
        return explicit
    if session_type == "worktree":
        return read_parent_session(working_dir)
    record = session_state.load_state().get(tmux_name)
    return record.parent_session if record else None


def _chat_files(project: str, working_dir: Path, tmux_name: str) -> Path | None:
    """Create and return a scratch-directory chat's own sub-directory.

    None for a chat anywhere else (project root, a worktree), where files
    belong to the project and a sub-directory would only be clutter.
    """
    if working_dir != get_chat_scratch_dir(project, create=False):
        return None
    files = chat_files_dir(working_dir, tmux_name)
    try:
        files.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - the scratch dir was just made
        debug.log("launch.chat_files", path=debug.rp(files), error=type(exc).__name__)
    return files


def _build_system_prompt(
    session_type: str,
    project: str,
    working_dir: Path,
    parent: str | None = None,
    *,
    files_dir: Path | None = None,
) -> str:
    if session_type == "chat":
        prompt = _chat_system_prompt(project, working_dir, files_dir)
        return f"{prompt} {_parent_system_prompt(parent)}" if parent else prompt
    if session_type == "adhoc":
        return (
            "This is an ad hoc Claude session that is not in a git project. "
            "It is running in a temporary directory for quick questions, "
            "investigations, and one-off tasks. There is no git repository here."
        )
    if session_type == "worktree":
        meta = read_session_meta(working_dir)
        base_branch = meta.get("base_branch", "unknown") if meta else "unknown"
        prompt = (
            f"You are working in a fujimoto worktree session for project '{project}'. "
            f"This is an isolated git worktree branched from '{base_branch}'. "
            "Focus your work on this worktree's branch."
        )
        parent = read_parent_session(working_dir)
        return f"{prompt} {_parent_system_prompt(parent)}" if parent else prompt
    return (
        f"You are working in a fujimoto project-root session for project '{project}'. "
        "This is the project's main repository directory, not an isolated worktree. "
        "Be cautious with branch operations — other sessions may share this directory."
    )


# Appended to every session fujimoto launches (new, fork and resume), so a
# session asked about fujimoto finds its CLI instead of reading its files.
FUJIMOTO_CLI_PROMPT = (
    "The `fujimoto` CLI manages this session: run `fujimoto agent-instructions` "
    "for its commands (session search/log/resume, and `fujimoto config` to show "
    "or change fujimoto's settings)."
)


def _with_cli_prompt(prompt: str | None) -> str:
    """`prompt` followed by `FUJIMOTO_CLI_PROMPT`.

    >>> _with_cli_prompt(None) == FUJIMOTO_CLI_PROMPT
    True
    >>> _with_cli_prompt("Hi.").startswith("Hi. The `fujimoto` CLI")
    True
    """
    return f"{prompt} {FUJIMOTO_CLI_PROMPT}" if prompt else FUJIMOTO_CLI_PROMPT


def _update_notice() -> str | None:
    """The upgrade offer for a new session's system prompt, if one is due.

    Reads the cached PyPI check only; a launch never waits on the network.
    """
    current = get_version()
    try:
        latest = version_check.pending_agent_update(current)
    except OSError as e:  # pragma: no cover - load_state already swallows these
        debug.log_exception("launch.update_notice_failed", e)
        return None
    if latest is None:
        return None
    install = version_check.detect_install()
    debug.log(
        "launch.update_notice",
        latest=latest,
        current=current,
        method=install.method.value,
    )
    return version_check.agent_update_notice(current, latest, install)


def _parent_system_prompt(parent: str) -> str:
    """Tell a session which session started it, and how to reach that one.

    `parent` is a Claude Code peer address (`fujimoto new --parent`). This is
    deliberately only the mechanics; what a child should report, and when, is
    left to the prompt it was started with.
    """
    return (
        f"This session was started by another Claude session, whose peer "
        f"address is '{parent}'. To message it, use the SendMessage tool with "
        f"to: '{parent}'."
    )


def _build_fork_system_prompt(
    project: str,
    working_dir: Path,
    parent_worktree: Path | None,
    base_branch: str,
) -> str:
    """Context appended to a forked session so it knows it has moved.

    A forked conversation carries file paths and assumptions from the worktree
    it was originally running in. Without this it would keep editing the parent
    worktree's paths.
    """
    origin = (
        f"The conversation history above happened in a different git worktree: "
        f"{parent_worktree}. "
        if parent_worktree is not None
        else "The conversation history above happened in a different git worktree. "
    )
    return (
        "This session is a fork of an earlier Claude session, running in a "
        f"fujimoto worktree session for project '{project}'. "
        + origin
        + f"You are now in a NEW worktree at {working_dir}, on branch "
        f"'worktree/{working_dir.name}', branched from '{base_branch}'. "
        "File paths referenced earlier in the conversation point at the "
        "original worktree — work in this one instead. The fork was made from "
        "the parent's committed tip, so any uncommitted changes in the "
        "original worktree are not present here."
    )


DEFAULT_WINDOW_TITLE_TEMPLATE = "{git_project} - {worktree_name}"


class _DefaultFormatDict(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return ""


def _session_terminal_title(
    project: str, tmux_name: str | None, working_dir: Path, session_type: str
) -> str:
    """Build a terminal title string for a Claude session.

    The "<icon> fujimoto" prefix is always hard-coded. The suffix is rendered
    from the `FUJIMOTO_WINDOW_TITLE` env var (default: "{git_project} -
    {worktree_name}"). Unknown placeholders render as empty strings.
    """
    prefix = f"{ICON_WIZARD} fujimoto"
    template = os.environ.get("FUJIMOTO_WINDOW_TITLE", DEFAULT_WINDOW_TITLE_TEMPLATE)
    if not template.strip():
        return prefix

    try:
        branch = get_current_branch(working_dir)
    except GitError:
        branch = ""

    if session_type == "worktree":
        git_project_dir = str(working_dir.parent)
    elif session_type == "direct":
        git_project_dir = str(working_dir)
    else:
        git_project_dir = ""

    derived_tmux = tmux_name or (
        session_name(project, working_dir.name) if project else working_dir.name
    )

    vars = _DefaultFormatDict(
        git_project=project,
        worktree_name=working_dir.name,
        worktree_path=str(working_dir),
        git_project_dir=git_project_dir,
        branch=branch,
        session_type=session_type,
        tmux_name=derived_tmux,
    )

    try:
        suffix = template.format_map(vars).strip()
    except (ValueError, IndexError):
        suffix = ""

    if not suffix:
        return prefix
    return f"{prefix} - {suffix}"


def _session_manager_title(project: str) -> str:
    """Build the terminal title for the session-manager TUI.

    Uses the same "<icon> fujimoto - <project>" format as a Claude session's
    title, minus the worktree portion.
    """
    prefix = f"{ICON_WIZARD} fujimoto"
    if not project:
        return prefix
    return f"{prefix} - {project}"


def _pause_for_key(prompt: str) -> None:
    """Block until the user presses a key, so a message survives `tmux attach`.

    Reads a single keypress in raw mode on a tty; falls back to line input
    elsewhere and is a no-op when stdin is not a terminal (e.g. tests).
    """
    if not sys.stdin.isatty():  # pragma: no cover - exercised via patching
        return
    print(prompt, end="", flush=True)
    try:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:  # pragma: no cover - non-POSIX / no termios
        sys.stdin.readline()
    print()


def _resolve_worktree_source(working_dir: Path) -> Path | None:
    """Return the main repo root if `working_dir` is a linked worktree, else None.

    Prefers the `source_root` recorded in session metadata, falling back to
    deriving it from git. Returns None for the main repo, direct/adhoc sessions,
    or anything that isn't a linked worktree — those get no project config.
    """
    recorded = read_session_meta(working_dir).get("source_root")
    try:
        main_root = get_main_worktree_root(working_dir)
    except GitError:
        return None
    if main_root == working_dir.resolve():
        return None  # main repo (direct session), not a linked worktree
    return Path(recorded) if recorded else main_root


def _apply_worktree_config(working_dir: Path, *, interactive: bool = True) -> bool:
    """Apply project config before launching a worktree session.

    Runs `once` actions only on first creation (tracked by a marker), and
    `always` actions on every connection mode. Errors are shown and the user is
    prompted to acknowledge before the screen is taken over by `tmux attach`.

    Returns True to proceed with the launch, False to abort it (the caller then
    reopens the TUI). Non-worktree sessions always proceed.
    """
    source_root = _resolve_worktree_source(working_dir)
    debug.log(
        "launch.worktree_config",
        working_dir=debug.rp(working_dir),
        source_root=debug.rp(source_root) if source_root else "none",
    )
    if source_root is None:
        return True

    first_time = not config_once_applied(working_dir)
    trigger = Trigger.CREATE if first_time else Trigger.LAUNCH

    # The config is a local file in the main clone (not committed, so it isn't
    # present in worktree checkouts) — read it from the source root. A malformed
    # config doesn't block the launch, since a session may be what fixes it. The
    # home screen shows the error, but `new`/`resume` and the MCP server never
    # open one, so say here that the setup was skipped.
    try:
        config = load_project_config(source_root)
    except ConfigError as e:
        debug.log("launch.worktree_config_skipped", reason="invalid-config")
        print(f"fujimoto: worktree setup skipped: {e}", file=sys.stderr)
        return True

    result = apply_project_config(
        config,
        source_root=source_root,
        worktree_root=working_dir,
        trigger=trigger,
    )
    for warning in result.warnings:
        print(f"fujimoto: {warning}", file=sys.stderr)

    if result.init_error:
        print(f"fujimoto: {result.init_error}", file=sys.stderr)
        abort = config.on_error is OnError.ABORT
        verb = "aborting launch" if abort else "continuing"
        if interactive:
            _pause_for_key(f"An error was encountered ({verb}). Press any key...")
        if abort:
            return False
        if first_time:
            mark_config_once_applied(working_dir)
        return True

    if first_time:
        mark_config_once_applied(working_dir)
    return True


def _launch_claude_args(target: LaunchTarget, tmux_name: str) -> tuple[str, ...]:
    """The extra `claude` arguments for a launch, saving any new choice.

    Options picked in the dialog are this launch's *and* every later one's.
    Otherwise the session's saved options apply, then a fork's parent's, then
    the project's `.fujimoto.yaml` default. A fork that inherits its parent's
    options keeps them, so it does not lose them if the parent goes away.
    """
    if target.claude_args is not None:
        launch_options.save(
            target.working_dir,
            tmux_name,
            target.resume_session_id,
            target.claude_args,
        )
        return target.claude_args
    resolved = launch_options.resolve(
        target.working_dir,
        tmux_name,
        target.resume_session_id,
        parent_dir=target.forked_from_worktree,
        parent_session_id=target.forked_from_session_id,
    )
    if resolved.source is launch_options.Source.PARENT:
        launch_options.save(target.working_dir, tmux_name, None, resolved.args)
    return resolved.args


def _start_launch(target: LaunchTarget, *, attach: bool = True) -> str | None:
    """Launch a target in tmux: project config, session record, claude, attach.

    Returns the tmux session name, or None when project config aborted the
    launch. With `attach=True` (the TUI loop) it returns once the user
    detaches; with `attach=False` (`fujimoto new --detach`) it returns as soon
    as the session exists, and project-config errors don't wait for a key.
    """
    project_name = target.project
    working_dir = target.working_dir
    tmux_name = target.tmux_name
    session_type = target.session_type
    fork_id = target.forked_from_session_id
    resume_id = fork_id or target.resume_session_id
    debug.log(
        "launch.target",
        project=debug.rv(project_name),
        working_dir=debug.rp(working_dir),
        tmux=debug.rv(tmux_name),
        session_type=session_type,
        resume=resume_id or "none",
    )
    resolved_name = tmux_name or session_name(project_name, working_dir.name)
    parent = _session_parent(
        session_type, working_dir, resolved_name, target.parent_session
    )
    if fork_id:
        # A fork resumes the parent's conversation but in a new
        # worktree, so it needs the prompt explaining the move.
        meta = read_session_meta(working_dir)
        system_prompt = _build_fork_system_prompt(
            project_name,
            working_dir,
            target.forked_from_worktree,
            meta.get("base_branch", "unknown"),
        )
    elif resume_id and session_type != "chat":
        # A resumed conversation already carries its original context; only
        # the parent link needs re-stating, since the appended system prompt
        # does not survive into a new claude process.
        system_prompt = _parent_system_prompt(parent) if parent else None
    else:
        # A resumed chat gets its whole prompt again for the same reason: what
        # it is for is not in the transcript, only in the appended prompt.
        files_dir = (
            _chat_files(project_name, working_dir, resolved_name)
            if session_type == "chat"
            else None
        )
        system_prompt = _build_system_prompt(
            session_type, project_name, working_dir, parent, files_dir=files_dir
        )
        # Only new sessions: offering the upgrade again on every resume would
        # ask the same question each time the user reattaches.
        if not resume_id:
            notice = _update_notice()
            if notice:
                system_prompt = f"{system_prompt} {notice}"
    # The appended system prompt does not survive into a resumed process, so
    # this is added on every launch, not only the first.
    system_prompt = _with_cli_prompt(system_prompt)
    if attach:
        set_terminal_title(
            _session_terminal_title(project_name, tmux_name, working_dir, session_type)
        )
    # A chat in a worktree is a guest there: the worktree's own session runs
    # its copy/link/init setup, and a chat should not re-run `uv sync` on it.
    if session_type != "chat" and not _apply_worktree_config(
        working_dir, interactive=attach
    ):
        debug.log("launch.aborted", reason="project-config")
        return None
    # Record the session as open *before* attaching: if the host
    # goes down while it is attached, the record is what brings the
    # session back.
    session_state.mark_open(
        resolved_name,
        cwd=working_dir,
        project=project_name,
        session_type=session_type,
        branch=_session_branch(working_dir),
        # An in-place fork gets its id from claude; the caller records it once
        # the process has registered.
        claude_session_id=None
        if target.fork_in_place
        else resume_id or target.session_id,
        # A worktree keeps its parent in `meta.json` (written by the caller).
        parent_session=target.parent_session if session_type != "worktree" else None,
    )
    # The default model is added here, after the options are saved, so it is
    # never stored as one of the session's own options.
    if session_type == "chat":
        chats.record_open(
            resolved_name,
            project=project_name,
            cwd=working_dir,
            claude_session_id=None
            if target.fork_in_place
            else resume_id or target.session_id,
            parent_session=target.parent_session,
        )
    claude_args = launch_options.with_default_model(
        _launch_claude_args(target, resolved_name) + target.extra_args,
        working_dir,
    )
    if session_type == "chat" and _peer_name_in(claude_args) is None:
        # A chat is for being talked to, so it gets a predictable address —
        # the same one however it was started or resumed. Not saved as a
        # launch option, so renaming the chat renames the address too.
        claude_args += ("--name", _chat_peer_name(project_name, resolved_name))
    # Broadcast hooks are added here too, after the options were saved, so
    # they are never stored as one of the session's own options.
    claude_args = broadcast.launch_args(project_name, working_dir, claude_args)
    # When ollama launches are enabled the session runs through the ollama
    # wrapper (`ollama launch claude … --`), which carries the default model.
    command_prefix = provider.command_prefix(working_dir) if provider.enabled() else ()
    # Windows without tmux (FUJIMOTO_WINDOWS_LAUNCH): run in the background
    # behind a supervisor; `fujimoto connect` is the attach.
    if headless.should_use_headless():
        supervisor_pid = headless.launch(
            resolved_name,
            working_dir=working_dir,
            system_prompt=system_prompt,
            resume_session_id=resume_id,
            fork_session=bool(fork_id) or target.fork_in_place,
            extra_args=claude_args,
            session_id=target.session_id,
            prompt=target.prompt,
            command_prefix=command_prefix,
        )
        session_state.set_supervisor(
            resolved_name, mode="headless", supervisor_pid=supervisor_pid
        )
        return resolved_name
    launch_claude_in_tmux(
        project_name,
        working_dir,
        tmux_name,
        system_prompt=system_prompt,
        resume_session_id=resume_id,
        fork_session=bool(fork_id) or target.fork_in_place,
        extra_args=claude_args,
        session_id=target.session_id,
        prompt=target.prompt,
        attach=attach,
        command_prefix=command_prefix,
    )
    return resolved_name


def _create_config(root: Path | None = None) -> None:
    """Scaffold a `.fujimoto.yaml` in the main clone (used by --create-config).

    `root` is the main clone `--project` named; without it, the current repo's.
    Never a worktree's own root: the file is only read from the main clone.
    """
    try:
        repo_root = root or get_main_worktree_root()
        dest = write_config_template(repo_root)
    except (ConfigError, GitError) as e:
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Created {dest}")


def _new_worktree_target(
    title: str,
    *,
    base: str | None = None,
    current: bool = False,
    claude_args: tuple[str, ...] | None = None,
    parent: str | None = None,
    cwd: Path | None = None,
) -> tuple[LaunchTarget, bool]:
    """Create a worktree for `fujimoto new <title>` and describe its launch.

    The CLI counterpart of the TUI's title → base branch → create flow. With
    neither `base` nor `current` it takes the TUI's default option: fetch the
    default branch and start from `origin/<default>`, falling back to the local
    branch when offline. A worktree that already exists for the title (same
    day, same slug) is connected to rather than duplicated, so re-running the
    command is idempotent. The flag returned with the target says whether the
    worktree was created by this call. `parent` (a peer address) is recorded
    in the worktree's meta either way, so the latest caller is the parent.
    `cwd` is any directory in the project (default: the current one); `current`
    means the branch checked out there.
    """
    cwd = cwd or Path.cwd()
    project = get_project_name(cwd)
    root = get_project_root(cwd)
    path = build_worktree_path(project, title, root)
    if path.exists():
        debug.log("cli.new", outcome="connect", path=debug.rp(path))
        if parent:
            write_parent_session(path, parent)
        target = LaunchTarget(project, path, None, "worktree", claude_args=claude_args)
        return target, False

    start_point = ""
    if current:
        base_branch = get_current_branch(cwd)
    elif base:
        base_branch = base
    else:
        base_branch = get_default_branch(cwd)
        try:
            fetch_branch(base_branch, cwd=cwd)
            start_point = f"origin/{base_branch}"
        except GitError:
            pass  # Offline or no remote — proceed with local state
    create_worktree(path, start_point or base_branch, f"worktree/{path.name}", cwd=cwd)
    store_session_meta(path, base_branch, source_root=root)
    if parent:
        write_parent_session(path, parent)
    debug.log(
        "cli.new",
        outcome="created",
        path=debug.rp(path),
        base=debug.rref(base_branch),
        start_point=debug.rref(start_point or base_branch),
    )
    target = LaunchTarget(project, path, None, "worktree", claude_args=claude_args)
    return target, True


def _new_session_result(
    target: LaunchTarget, tmux_name: str, *, created: bool, started: bool
) -> dict[str, object]:
    """The JSON `fujimoto new --detach` prints, for scripts and agents.

    `claude_session_id` is the id fujimoto chose (`--session-id`) for a new
    claude process; for a session that was already running it is whatever the
    session record holds, which may be null.
    """
    session_id = target.session_id
    if session_id is None:
        record = session_state.load_state().get(tmux_name)
        session_id = record.claude_session_id if record else None
    return {
        "tmux_session": tmux_name,
        "working_dir": str(target.working_dir),
        "branch": _session_branch(target.working_dir),
        "claude_session_id": session_id,
        "parent_session": read_parent_session(target.working_dir),
        "worktree_created": created,
        "session_started": started,
        "attach_command": f"tmux attach-session -t {shlex.quote(tmux_name)}",
    }


@contextlib.contextmanager
def _stdout_to_stderr() -> Iterator[None]:
    """Point file descriptor 1 at stderr for the duration.

    Project-config init commands inherit fujimoto's stdout, which in
    `fujimoto new --detach` is reserved for the JSON result. Redirecting at the
    descriptor level (not `sys.stdout`) is what reaches a child process.
    """
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        yield
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


def _prepare_new_session(
    args: argparse.Namespace, claude_args: tuple[str, ...] | None
) -> LaunchTarget | None:
    """Run `fujimoto new`: create the worktree, then hand back or launch it.

    A new claude process gets a fresh `--session-id`, so its id is known
    before any transcript exists, plus the `--prompt`. Returns the target for
    the TUI loop to launch and attach to; with `--detach` it launches here,
    prints the JSON result and returns None. A `--prompt` for a session that is
    already running is an error: it could only reach a new claude process.
    """
    target, created = _new_worktree_target(
        args.title,
        base=args.base,
        current=args.current,
        claude_args=claude_args,
        parent=args.parent,
        cwd=Path(args.project) if args.project else None,
    )
    name = session_name(target.project, target.working_dir.name)
    running = session_exists(name)
    debug.log(
        "cli.new_session",
        session=debug.rv(name),
        running=running,
        detach=args.detach,
        prompt_chars=len(args.prompt or ""),
        parent=debug.rv(args.parent) if args.parent else "none",
    )
    if running and args.prompt:
        _finish_debug_log()
        print(
            f"fujimoto: {name} is already running; --prompt only applies to a "
            "new claude session",
            file=sys.stderr,
        )
        sys.exit(1)
    if not running:
        target = target._replace(session_id=str(uuid.uuid4()), prompt=args.prompt)
    if not args.detach:
        return target

    with _stdout_to_stderr():
        resolved = _start_launch(target, attach=False)
    if resolved is None:
        _finish_debug_log()
        print("fujimoto: project config setup failed; not launched", file=sys.stderr)
        sys.exit(1)
    result = _new_session_result(target, resolved, created=created, started=not running)
    print(json.dumps(result, indent=2))
    return None


def _fail(message: str) -> NoReturn:
    """Finish the debug log, print `fujimoto: <message>` to stderr, exit 1."""
    _finish_debug_log()
    print(f"fujimoto: {message}", file=sys.stderr)
    sys.exit(1)


def _pick_worktree(worktrees: Iterable[Path], ref: str) -> Path:
    """`--in REF`: an exact worktree name, else the one name containing it."""
    existing = [w for w in worktrees if w.is_dir()]
    exact = [w for w in existing if w.name == ref]
    if exact:
        return exact[0]
    partial = [w for w in existing if ref in w.name]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        _fail(f"no worktree matches {ref!r}")
    names = ", ".join(sorted(w.name for w in partial))
    _fail(f"{ref!r} matches several worktrees: {names}")


def _prepare_chat(
    args: argparse.Namespace, claude_args: tuple[str, ...] | None
) -> LaunchTarget | None:
    """Run `fujimoto chat`: a titled chat session, no worktree created.

    Where it runs is the project root unless `--in` names a worktree or
    `--in-scratch` asks for the project's scratch directory. The new claude process gets a
    fresh `--session-id` and, unless the launch options set one, a `--name`
    of `<project>-<chat name>`, so a caller knows where to `SendMessage`.
    Returns the target for the TUI loop, or with `--detach` launches here,
    prints JSON and returns None.
    """
    try:
        scope = session_query.resolve_scope(
            project=args.project, all_projects=False, cwd=Path.cwd()
        )
    except session_query.QueryError as e:
        _fail(str(e))
    project = scope.project or ""
    root = scope.root or Path.cwd()
    if args.in_scratch:
        cwd = get_chat_scratch_dir(project)
        location = SCRATCH_LOCATION
    elif args.in_worktree:
        cwd = _pick_worktree(scope.worktrees, args.in_worktree)
        location = cwd.name
    else:
        cwd, location = root, ROOT_LOCATION
    taken = (
        set(list_all_sessions())
        | set(session_state.load_state())
        | {session_name(project, w.name) for w in scope.worktrees}
    )
    tmux_name = next_session_name(
        project, args.title, taken, fallback=DEFAULT_CHAT_TITLE
    )
    configured = (
        claude_args
        if claude_args is not None
        else launch_options.resolve(cwd, tmux_name, None).args
    )
    # `_start_launch` adds the `--name` when the options don't set one.
    peer = _peer_name_in(configured) or _chat_peer_name(project, tmux_name)
    target = LaunchTarget(
        project,
        cwd,
        tmux_name,
        "chat",
        claude_args=claude_args,
        session_id=str(uuid.uuid4()),
        prompt=args.prompt,
        parent_session=args.parent,
    )
    debug.log(
        "cli.chat",
        session=debug.rv(tmux_name),
        location=location
        if location in (ROOT_LOCATION, SCRATCH_LOCATION)
        else "worktree",
        cwd=debug.rp(cwd),
        detach=args.detach,
        prompt_chars=len(args.prompt or ""),
        parent=debug.rv(args.parent) if args.parent else "none",
    )
    if not args.detach:
        return target
    # Claude Code asks to trust a directory outside any trusted repo, and a
    # detached session has nobody to answer: say so rather than hang silently.
    needs_trust = location == SCRATCH_LOCATION and trust.is_trusted(cwd) is False
    with _stdout_to_stderr():
        _start_launch(target, attach=False)
    if needs_trust:
        print(
            f"fujimoto: Claude Code has not trusted {cwd} yet, so this chat is "
            "waiting at its trust prompt. Attach once "
            f"(tmux attach-session -t {shlex.quote(tmux_name)}) and accept; "
            "later scratch chats for this project won't ask.",
            file=sys.stderr,
        )
    print(
        json.dumps(
            {
                "tmux_session": tmux_name,
                "working_dir": str(cwd),
                "location": location,
                "claude_session_id": target.session_id,
                "peer_name": peer,
                "parent_session": args.parent,
                "session_started": True,
                "needs_trust": needs_trust,
                "attach_command": f"tmux attach-session -t {shlex.quote(tmux_name)}",
                "stop_command": f"fujimoto stop {shlex.quote(tmux_name)}",
            },
            indent=2,
        )
    )
    return None


_NAME_FLAGS = ("--name", "-n")


def _peer_name_in(args: tuple[str, ...]) -> str | None:
    """The `--name` a claude argument list sets, if any.

    >>> _peer_name_in(("--model", "opus", "--name", "x"))
    'x'
    >>> _peer_name_in(("--name=y",))
    'y'
    >>> _peer_name_in(("--model", "opus")) is None
    True
    """
    for i, arg in enumerate(args):
        if arg in _NAME_FLAGS and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--name="):
            return arg.split("=", 1)[1]
    return None


def _chat_peer_name(project: str, tmux_name: str) -> str:
    """A chat's `SendMessage` address: `<project>-<chat name>`.

    >>> _chat_peer_name("proj", "proj/auth-question")
    'proj-auth-question'
    """
    return f"{project}-{tmux_name.rsplit('/', 1)[-1]}"


def _record_owning(
    claude_session_id: str, active: set[str]
) -> tuple[str, str, str] | None:
    """(name, project, type) of the not-running session this conversation is.

    A stopped session's open record first, then a closed chat's file.
    """
    for name, record in session_state.load_state().items():
        if record.claude_session_id == claude_session_id and name not in active:
            return name, record.project, record.session_type
    meta = chats.find_by_conversation(claude_session_id)
    if meta is not None and meta.name not in active:
        return meta.name, meta.project, "chat"
    return None


def _resume_cli_target(
    session: ClaudeSession,
    location: session_query.Location,
    *,
    fork: bool,
    claude_args: tuple[str, ...] | None,
    parent: str | None,
) -> tuple[LaunchTarget, str]:
    """The launch for `fujimoto resume`, and the peer name it will run under.

    Naming follows the directory, as `_resume_target` does in the TUI: a
    worktree's own tmux name when it is free, else `session-N`, and `adhoc-N`
    outside any repo. The peer name is the launch options' `--name` if they
    set one, else `<worktree or project>-<id prefix>` (a fork adds `-fork-`
    and a random suffix, since its id isn't known until it starts), passed as
    a one-off argument so it is never saved over the session's options.
    """
    active = set(list_all_sessions())
    cwd = session.cwd
    owner = None if fork else _record_owning(session.session_id, active)
    if owner is not None:
        # A stopped session (a chat, typically) that still has its record:
        # bring it back as itself, not as a new `session-N`.
        tmux_name, project, session_type = owner
    elif location.project is None:
        project, session_type = "adhoc", "adhoc"
        tmux_name = get_next_adhoc_session_name(active)
    else:
        project = location.project
        worktree_name = (
            session_name(project, location.worktree.name) if location.worktree else None
        )
        if worktree_name and worktree_name not in active:
            tmux_name, session_type = worktree_name, "worktree"
        else:
            # A stopped session's record still owns its name, so it is taken
            # even though tmux has nothing by that name.
            taken = active | set(session_state.load_state())
            tmux_name = next_session_name(
                project, "", taken, fallback=DEFAULT_SESSION_TITLE
            )
            session_type = "direct"

    if claude_args is not None:
        configured: tuple[str, ...] = claude_args
    else:
        configured = launch_options.resolve(
            cwd, tmux_name, session.session_id, parent_dir=None, parent_session_id=None
        ).args
    peer = _peer_name_in(configured)
    extra: tuple[str, ...] = ()
    if peer is None and session_type == "chat":
        # `_start_launch` names a chat itself, the same way every time.
        peer = _chat_peer_name(project, tmux_name)
    elif peer is None:
        base = location.worktree.name if location.worktree else project
        suffix = f"fork-{secrets.token_hex(2)}" if fork else session.session_id[:8]
        peer = f"{base}-{suffix}"
        extra = ("--name", peer)
    if parent:
        write_parent_session(cwd, parent)
    target = LaunchTarget(
        project,
        cwd,
        tmux_name,
        session_type,
        resume_session_id=session.session_id,
        claude_args=claude_args,
        extra_args=extra,
        fork_in_place=fork,
        parent_session=parent,
    )
    debug.log(
        "cli.resume_target",
        tmux=debug.rv(tmux_name),
        session_type=session_type,
        fork=fork,
        peer_source="args" if not extra else "auto",
    )
    return target, peer


def _resume_result(
    session: ClaudeSession,
    tmux_name: str,
    *,
    peer: str | None,
    started: bool,
    forked: bool,
    entry: live.LiveSession | None,
    parent: str | None,
) -> dict[str, object]:
    """The JSON `fujimoto resume --detach` prints."""
    return {
        "tmux_session": tmux_name,
        "working_dir": str(session.cwd),
        "branch": _session_branch(session.cwd),
        "resumed_session_id": session.session_id,
        "claude_session_id": entry.session_id if entry else None,
        "forked": forked,
        "peer_name": (entry.peer_name if entry and entry.peer_name else peer),
        "parent_session": parent or read_parent_session(session.cwd),
        "pid": entry.pid if entry else None,
        "status": entry.status if entry else None,
        "registered": entry is not None,
        "session_started": started,
        "attach_command": f"tmux attach-session -t {shlex.quote(tmux_name)}",
        "stop_command": f"fujimoto stop {shlex.quote(tmux_name)}",
    }


def _prepare_resume(
    args: argparse.Namespace, claude_args: tuple[str, ...] | None
) -> LaunchTarget | None:
    """Run `fujimoto resume`: attach (returning the target) or start detached.

    A session that is already running is never started twice — that would put
    two claude processes on one transcript. Without `--fork` it is connected
    to (or, detached, just reported); with `--fork` a new conversation starts
    beside it. A session whose directory is gone cannot be resumed in place.
    """
    try:
        session = session_query.resolve_session(args.session)
    except session_query.QueryError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    if not session.cwd.is_dir():
        _finish_debug_log()
        branch = f" (branch {session.git_branch})" if session.git_branch else ""
        print(
            f"fujimoto: {session.session_id} ran in {session.cwd}, which no longer "
            f"exists{branch}; recreate that directory to resume it",
            file=sys.stderr,
        )
        sys.exit(1)

    activity = session_query.ActivityIndex.gather().for_session(
        session.session_id, session.cwd
    )
    location = session_query.Locator(session_query.Scope(all_projects=True)).locate(
        session.cwd
    )
    debug.log(
        "cli.resume",
        session=debug.rv(session.session_id),
        running=activity.running,
        fork=args.fork,
        detach=args.detach,
    )
    if activity.running and not args.fork:
        if args.prompt:
            _finish_debug_log()
            print(
                f"fujimoto: {session.session_id} is already running; send it a "
                f"message instead (peer {activity.peer_name or 'unknown'})",
                file=sys.stderr,
            )
            sys.exit(1)
        if activity.tmux_session is None:
            _finish_debug_log()
            print(
                f"fujimoto: {session.session_id} is already running outside tmux "
                f"(pid {activity.pid}, peer {activity.peer_name or 'unknown'})",
                file=sys.stderr,
            )
            sys.exit(1)
        if args.detach:
            entry = session_query.wait_for_registration(
                activity.tmux_session, timeout=0
            )
            print(
                json.dumps(
                    _resume_result(
                        session,
                        activity.tmux_session,
                        peer=activity.peer_name,
                        started=False,
                        forked=False,
                        entry=entry,
                        parent=args.parent,
                    ),
                    indent=2,
                )
            )
            return None
        record = session_state.load_state().get(activity.tmux_session)
        if record and record.session_type:
            session_type = record.session_type
        else:
            session_type = "worktree" if location.worktree else "direct"
        return LaunchTarget(
            location.project or "adhoc",
            session.cwd,
            activity.tmux_session,
            session_type,
            resume_session_id=session.session_id,
        )

    target, peer = _resume_cli_target(
        session, location, fork=args.fork, claude_args=claude_args, parent=args.parent
    )
    target = target._replace(prompt=args.prompt)
    if not args.detach:
        return target

    with _stdout_to_stderr():
        resolved = _start_launch(target, attach=False)
    if resolved is None:
        _finish_debug_log()
        print("fujimoto: project config setup failed; not launched", file=sys.stderr)
        sys.exit(1)
    entry = session_query.wait_for_registration(resolved, timeout=args.wait)
    if args.fork and entry is not None:
        # The fork's id only exists once claude has started; record it so the
        # session's row (and a later stop) knows which conversation it holds.
        session_state.mark_open(
            resolved,
            cwd=session.cwd,
            project=target.project,
            session_type=target.session_type,
            branch=_session_branch(session.cwd),
            claude_session_id=entry.session_id,
        )
    result = _resume_result(
        session,
        resolved,
        peer=peer,
        started=True,
        forked=args.fork,
        entry=entry,
        parent=args.parent,
    )
    print(json.dumps(result, indent=2))
    return None


def _headless_open_sessions() -> list[tuple[str, session_state.SessionRecord]]:
    """Open records recorded as headless, newest first."""
    with_records = sorted(
        (name, record)
        for name, record in session_state.load_state().items()
        if record.mode == "headless"
    )
    return sorted(with_records, key=lambda pair: pair[1].last_seen, reverse=True)


def _run_headless_attach(target: LaunchTarget) -> None:
    """Windows-without-tmux launch + attach: headless, then `connect` here."""
    debug.log("cli.headless_attach", session=debug.rv(target.tmux_name))
    resolved = _start_launch(target, attach=False)
    if resolved is not None:
        try:
            headless.connect(resolved)
        except KeyboardInterrupt:
            # Ctrl-C detaches, same as typing /detach: the session keeps running.
            print(
                f"\n[detached — {resolved} keeps running; fujimoto connect {resolved}]"
            )
            _finish_debug_log()
            return
        _finish_debug_log()


def _run_connect_command(args: argparse.Namespace) -> None:
    """`fujimoto connect`: the attach view for headless sessions."""
    name = args.session
    if name is None:
        candidates = _headless_open_sessions()
        if not candidates:
            print(
                "fujimoto: no headless sessions. Start one with fujimoto new "
                "(on a Windows machine without tmux, or with "
                "FUJIMOTO_WINDOWS_LAUNCH=headless).",
                file=sys.stderr,
            )
            sys.exit(1)
        if len(candidates) > 1:
            print(
                "fujimoto: several headless sessions; name one:\n"
                + "\n".join(f"  {n}" for n, _ in candidates),
                file=sys.stderr,
            )
            sys.exit(1)
        name = candidates[0][0]
    _finish_debug_log()  # connect is a long-lived interactive loop
    try:
        headless.connect(name)
    except KeyboardInterrupt:
        pass


def _find_headless(ref: str) -> tuple[str, session_state.SessionRecord] | None:
    """The open headless record `ref` names (tmux name, or session id/prefix)."""
    for name, record in _headless_open_sessions():
        if (
            ref == name
            or record.claude_session_id == ref
            or (
                record.claude_session_id is not None
                and record.claude_session_id.startswith(ref)
            )
        ):
            return name, record
    return None


def _run_stop_command(args: argparse.Namespace) -> None:
    """`fujimoto stop`: end a session's claude process, keeping it resumable.

    The same stop as the TUI's and `Ctrl-A s`: the record stays open with
    `StopKind.STOPPED`, so the session shows as stopped and resumes with Enter.
    `--park` records `StopKind.PARKED` instead, like the TUI's Park: the same
    operation, saying the user means to come back to it.

    A headless session has no tmux pane; it is stopped through its
    supervisor's control port instead.
    """
    kind = StopKind.PARKED if args.park else StopKind.STOPPED
    done = "Parked" if args.park else "Stopped"
    headless_record = _find_headless(args.session)
    if headless_record is not None:
        tmux_name, record = headless_record
        # False when already gone; still stop the record
        headless.stop(tmux_name, park=args.park)
        session_state.mark_stopped(tmux_name, record.claude_session_id, kind=kind)
        debug.log("cli.stop", headless=debug.rv(tmux_name), kind=kind.value)
        if args.json:
            print(
                json.dumps(
                    {
                        "tmux_session": tmux_name,
                        "claude_session_id": record.claude_session_id,
                        "stopped": True,
                        "stop_kind": kind.value,
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"{done} {tmux_name}"
                + (f" ({record.claude_session_id})" if record.claude_session_id else "")
            )
        _finish_debug_log()
        return
    try:
        tmux_name, session_id = session_query.tmux_for_session(args.session)
    except session_query.QueryError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        kill_session(tmux_name)
    except TmuxError as e:
        if session_exists(tmux_name):
            _finish_debug_log()
            print(f"fujimoto: could not stop {tmux_name}: {e}", file=sys.stderr)
            sys.exit(1)
    session_state.mark_stopped(tmux_name, session_id, kind=kind)
    debug.log("cli.stop", tmux=debug.rv(tmux_name), kind=kind.value)
    if args.json:
        print(
            json.dumps(
                {
                    "tmux_session": tmux_name,
                    "claude_session_id": session_id,
                    "stopped": True,
                    "stop_kind": kind.value,
                },
                indent=2,
            )
        )
    else:
        print(f"{done} {tmux_name}" + (f" ({session_id})" if session_id else ""))
    _finish_debug_log()


def _split_claude_args(argv: list[str]) -> tuple[list[str], tuple[str, ...] | None]:
    """Split argv at the first `--` into fujimoto's args and claude's.

    Done by hand rather than with `nargs=REMAINDER`, whose handling of `--`
    has changed between Python versions. `None` means no `--` was given (use
    the saved or configured options); `()` is an explicit "no options".
    """
    if "--" not in argv:
        return argv, None
    i = argv.index("--")
    return argv[:i], tuple(argv[i + 1 :])


def _run_help_command(parser: argparse.ArgumentParser, topic: str | None) -> None:
    """`fujimoto help`: the main help; `fujimoto help CMD`: one command's."""
    if not topic:
        print(parser.format_help(), end="")
        return
    sub = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )
    chosen = sub.choices.get(topic) if sub else None
    if chosen is None:
        print(
            f"fujimoto: unknown command '{topic}' "
            "(run `fujimoto help` for every command)",
            file=sys.stderr,
        )
        sys.exit(2)
    print(chosen.format_help(), end="")


def _run_pane_command(action: str, session: str) -> None:
    """Dispatch in-session pane actions invoked via tmux key bindings."""
    debug.log("pane.command", action=action, session=debug.rv(session))
    path = get_session_path(session)
    if path is None:
        display_message(session, f"fujimoto: could not resolve session '{session}'")
        sys.exit(1)
    try:
        if action == "vscode":
            open_vscode(path)
        elif action == "terminal":
            open_terminal(path)
    except OSError as exc:
        debug.log_exception("pane.failed", exc)
        _finish_debug_log()
        display_message(session, f"fujimoto: {exc}")
        sys.exit(1)
    _finish_debug_log()


def _run_search_command(args: argparse.Namespace) -> None:
    """`fujimoto search`: transcript search for scripts, agents and people."""
    try:
        scope = session_query.resolve_scope(
            project=args.project,
            all_projects=args.all_projects,
            outside_repo_all=True,
        )
        report = session_query.run_search(
            args.query,
            scope,
            regex=args.regex,
            case_sensitive=args.case_sensitive,
            mode=ContentMode.RAW if args.raw else ContentMode.TEXT,
            limit=args.limit,
            exclude_session=None
            if args.include_self
            else session_query.calling_session_id(),
            sort=session_query.SortOrder(args.sort),
        )
    except session_query.QueryError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(session_query.dump_json(session_query.search_json(report)))
    else:
        color = session_query.use_color(sys.stdout)
        print(session_query.format_search(report, color=color))
    _finish_debug_log()


def _run_list_command(args: argparse.Namespace) -> None:
    """`fujimoto list`: the sessions in a project, or on the whole machine."""
    try:
        fields = session_query.parse_fields(args.fields) if args.fields else None
        if fields and not args.json:
            raise session_query.QueryError("--fields needs --json")
        # Named sessions are found wherever they are, so the scope is moot.
        scope = (
            session_query.Scope(all_projects=True)
            if args.sessions
            else session_query.resolve_scope(
                project=args.project,
                all_projects=args.all_projects,
                outside_repo_all=True,
            )
        )
        report = session_query.run_list(
            scope,
            limit=args.limit,
            running_only=args.running,
            waiting_only=args.waiting,
            states=args.state,
            refs=args.sessions,
            calling_session=session_query.calling_session_id(),
        )
    except session_query.QueryError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(session_query.dump_json(session_query.list_json(report, fields)))
    else:
        print(session_query.format_list(report))
    _finish_debug_log()


def _run_config_command(
    args: argparse.Namespace, rest: tuple[str, ...] | None = None
) -> None:
    """`fujimoto config`: list, get, set and unset global/project config.

    `rest` is whatever followed `--`: `config set claude_args --local
    -- --verbose` passes a value that argparse would otherwise read as a flag.
    """
    action = args.config_action or "list"
    scope = config_command.Scope(args.scope) if args.scope else None
    debug.log(
        "cli.config",
        action=action,
        scope=scope.value if scope else "none",
        named_repo=args.project is not None,
    )
    cwd = None if args.project is None else _project_checkout(args.project)[0]
    try:
        if action == "list":
            report = config_command.build_report(cwd)
            if args.json:
                print(json.dumps(config_command.report_json(report), indent=2))
            else:
                print(config_command.format_report(report))
        elif action == "get":
            value, source = config_command.get_value(args.key, scope, cwd)
            if args.json:
                print(
                    json.dumps(
                        {
                            "key": args.key,
                            "value": value,
                            "source": source.value if source else None,
                        }
                    )
                )
            elif value is not None:
                print(config_command.format_value(value))
            if value is None:
                _finish_debug_log()
                sys.exit(1)  # unset, like `git config`
        else:
            assert scope is not None  # argparse requires --local/--global
            if action == "set":
                if (args.value is None) == (rest is None):
                    raise ConfigError("give the value either before or after --")
                value = args.value if rest is None else shlex.join(rest)
                result = config_command.set_value(args.key, value, scope, cwd)
                verb = "Set" if result.changed else "Unchanged:"
                print(f"{verb} {args.key} in {result.path}")
            else:
                result = config_command.unset_value(args.key, scope, cwd)
                verb = "Removed" if result.changed else "Not set:"
                print(f"{verb} {args.key} in {result.path}")
    except ConfigError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    _finish_debug_log()


def _run_update_command(args: argparse.Namespace) -> None:
    """`fujimoto update [check|dismiss]`."""
    action = args.update_action or "check"
    current = get_version()
    if action == "dismiss":
        version = args.version or version_check.load_state().latest_version
        if version is None:
            _finish_debug_log()
            print(
                "fujimoto: no newer version known; run `fujimoto update check`",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            version_check.agent_dismiss(version)
        except OSError as e:
            _finish_debug_log()
            print(f"fujimoto: could not save the dismissal: {e}", file=sys.stderr)
            sys.exit(1)
        if args.json:
            print(json.dumps({"dismissed_version": version}))
        else:
            print(f"Dismissed {version} for new sessions.")
        _finish_debug_log()
        return
    latest = version_check.refresh_latest()
    install = version_check.detect_install()
    available = latest is not None and version_check.is_newer(latest, current)
    if args.json:
        print(
            json.dumps(
                {
                    "current_version": current,
                    "latest_version": latest,
                    "update_available": available,
                    "install_method": install.method.value,
                    "upgrade_command": install.upgrade_command,
                    "source": install.source,
                }
            )
        )
    else:
        print(
            f"current {current}, latest {latest or 'unknown'} "
            f"(installed with {install.method.value})"
        )
        if available and install.upgrade_command:
            print(f"Upgrade: {install.upgrade_command}")
        elif available and install.source:
            print(f"Runs from {install.source}: update that checkout.")
    _finish_debug_log()


RESTART_OUTSIDE_SESSION = (
    "restart reloads the fujimoto running this session, e.g. after an "
    "upgrade. Run it inside a fujimoto session, or use --all to restart every "
    "attached fujimoto."
)
RESTART_NO_LOOP = (
    "no fujimoto is attached to {name} (it was started with --detach or "
    "attached with plain tmux); quit and start fujimoto to load a new version"
)


def _run_restart_command(args: argparse.Namespace) -> None:
    """`fujimoto restart [--all] [--json]`: re-execute attached fujimoto loops.

    Each loop is flagged and detached; it re-executes itself in its own
    terminal and reattaches (`_restart_fujimoto`). A session with no loop
    behind it is skipped, since detaching it would strand the user at a shell.
    `--session` is the `Ctrl-A r` binding's entry point: it reports through
    the status line, because `run-shell` output would cover the pane.
    """
    if args.all:
        names = list_all_sessions()
    else:
        name = args.session or current_session()
        if name is None:
            _finish_debug_log()
            print(f"fujimoto: {RESTART_OUTSIDE_SESSION}", file=sys.stderr)
            sys.exit(1)
        names = [name]
    restarted: list[str] = []
    skipped: list[str] = []
    for name in names:
        client = loop_client(name)
        if client is None:
            skipped.append(name)
            continue
        try:
            request_restart(name, client)
        except subprocess.CalledProcessError as e:
            debug.log_exception("restart.request_failed", e)
            skipped.append(name)
            continue
        restarted.append(name)
    debug.log(
        "restart.done",
        all=args.all,
        restarted=len(restarted),
        skipped=len(skipped),
    )
    _finish_debug_log()
    if args.session and not args.all:
        if skipped:
            display_message(args.session, RESTART_NO_LOOP.format(name=args.session))
        return
    if args.json:
        print(json.dumps({"restarted": restarted, "skipped": skipped}))
    elif args.all:
        print(f"restarted: {', '.join(restarted) or 'none'}")
        if skipped:
            print(f"skipped:   {', '.join(skipped)} (no fujimoto attached)")
    elif restarted:
        print(f"Restarting fujimoto for {restarted[0]}.")
    if not args.all and skipped:
        print(f"fujimoto: {RESTART_NO_LOOP.format(name=skipped[0])}", file=sys.stderr)
        sys.exit(1)


def _session_checkout(session: ClaudeSession) -> Path | None:
    """A git checkout to run fujimoto's TUI from when resuming `session`.

    The session's own directory if it is in a repo; else its project's main
    checkout, which is how a chat in the project's scratch directory finds
    one. None for a session outside any project fujimoto knows.
    """
    try:
        get_repo_root(session.cwd)
        return session.cwd
    except GitError:
        pass
    locator = session_query.Locator(session_query.Scope(all_projects=True))
    root = locator.locate(session.cwd).project_root
    return root if root is not None and root.is_dir() else None


def _no_checkout_message(session: ClaudeSession) -> str:
    return (
        f"{session.session_id} ran outside any git project ({session.cwd}), "
        "and fujimoto's home screen needs one. Resume it with `fujimoto resume "
        f"{session.session_id} --detach`, then attach with the command it prints"
    )


def _enter_session_checkout(ref: str) -> None:
    """Let `fujimoto resume SESSION` run from any directory.

    The TUI needs a git repo, and the prerequisite check looks at the current
    directory. Inside a repo nothing changes, so the home screen after a
    detach stays the user's own project. Anywhere else (a new terminal
    window, a scratch chat's directory) fujimoto moves into the session's
    checkout first, so a link or a copied command needs no `cd`.
    """
    try:
        get_repo_root()
        debug.log("cli.resume_checkout", moved=False)
        return
    except GitError:
        pass
    try:
        session = session_query.resolve_session(ref)
    except session_query.QueryError as e:
        _fail(str(e))
    checkout = _session_checkout(session)
    debug.log("cli.resume_checkout", moved=checkout is not None)
    if checkout is None:
        _fail(_no_checkout_message(session))
    os.chdir(checkout)


def _project_checkout(project: str) -> tuple[Path, Path]:
    """A `--project NAME|PATH` value as `(absolute path, main clone)`, or exit 1."""
    try:
        path = session_query.resolve_project_path(project).resolve()
    except session_query.QueryError as e:
        _fail(str(e))
    try:
        return path, get_main_worktree_root(path)
    except GitError:
        debug.log("cli.project_checkout", outcome="not-a-repo", path=debug.rp(path))
        _fail(f"{path} is not inside a git repository")


def _enter_project(project: str) -> str:
    """Let `new` and `chat` with `--project` run from any directory.

    Like `_enter_session_checkout`: inside a repo fujimoto stays put, so the
    home screen after a detach is still the user's own project, and anywhere
    else it moves into the project's main clone. Returns the project as an
    absolute path, since a relative one would stop resolving after the move.
    """
    path, root = _project_checkout(project)
    try:
        get_repo_root()
        moved = False
    except GitError:
        os.chdir(root)
        moved = True
    debug.log("cli.enter_project", moved=moved, path=debug.rp(path))
    return str(path)


def _run_open_command(args: argparse.Namespace) -> None:
    """`fujimoto open TARGET`: what a session link runs on this Mac.

    Deliberately narrow, since a web page can trigger it: one full session id
    (bare, or in a `fujimoto://session/<id>` URL) and no other arguments. It
    opens a new terminal window running `fujimoto resume <id>`, which attaches
    to the session if it is running and resumes that exact session if it is
    stopped. Every failure exits 1 with the reason on stderr, which the link
    handler shows as a notification.
    """
    try:
        session_id = links.parse_open_target(args.target)
    except links.LinkError as e:
        debug.log("cli.open", outcome="bad_target")
        _fail(str(e))
    try:
        session = session_query.resolve_session(session_id)
    except session_query.QueryError:
        debug.log("cli.open", outcome="missing")
        _fail(f"no session {session_id} on this machine")
    if session.session_id != session_id:  # pragma: no cover - a full id is exact
        _fail(f"no session {session_id} on this machine")
    if not session.cwd.is_dir():
        debug.log("cli.open", outcome="cwd_missing")
        _fail(f"session {session_id} ran in {session.cwd}, which no longer exists")
    if _session_checkout(session) is None:
        debug.log("cli.open", outcome="no_checkout")
        _fail(_no_checkout_message(session))
    argv0 = Path(sys.argv[0])
    exe = str(argv0.absolute()) if argv0.name == "fujimoto" else "fujimoto"
    if links.is_session_url(args.target):
        # From the link handler: give the redirect page time to close its
        # tab before the terminal takes focus from it.
        time.sleep(links.HANDOFF_DELAY_S)
    try:
        open_terminal(session.cwd, [exe, "resume", session_id])
    except (OSError, subprocess.CalledProcessError) as e:
        debug.log("cli.open", outcome="terminal_failed", detail=debug.rv(str(e)))
        _fail(f"could not open a terminal: {e}")
    debug.log("cli.open", outcome="opened", session=debug.rv(session_id))
    print(f"Opening {session_id} in a new terminal window")
    _finish_debug_log()


def _run_link_command(args: argparse.Namespace) -> None:
    """`fujimoto link install | uninstall | url SESSION [--markdown]`."""
    action = args.link_action
    debug.log("cli.link", action=action)
    try:
        if action == "install":
            app = links.install_handler()
            print(f"Installed the fujimoto:// link handler: {app}")
        elif action == "uninstall":
            app = links.uninstall_handler()
            print(f"Removed {app}" if app else "No link handler was installed")
        else:
            try:
                session = session_query.resolve_session(args.session)
            except session_query.QueryError as e:
                _fail(str(e))
            url = links.session_url(session.session_id)
            if args.markdown:
                label = session.title or session.session_id[:8]
                print(links.markdown_link(label, url))
            else:
                print(url)
    except links.LinkError as e:
        _fail(str(e))
    _finish_debug_log()


def _add_link_commands(sub: argparse._SubParsersAction) -> None:
    """`open TARGET` and `link install | uninstall | url SESSION`."""
    open_ = sub.add_parser(
        "open",
        help="Open a session from a session link in a new terminal window",
        description=(
            "Open one session in a new terminal window: attach to it if it is "
            "running, resume it if it is stopped. Takes a full session id or a "
            "fujimoto://session/<id> URL and nothing else; it is what the "
            "link handler from `fujimoto link install` runs. The terminal app "
            "comes from the `terminal` config key."
        ),
    )
    open_.add_argument("target", help="A full session id or fujimoto://session/<id>")

    link = sub.add_parser(
        "link",
        help="Links that open a session: make one, or install the macOS handler",
        description=(
            "Session links are https links to a small redirect page, so tools "
            "that only keep web links (such as Notion) can hold them. On a Mac "
            "with the handler installed, clicking one opens the session."
        ),
    )
    actions = link.add_subparsers(dest="link_action", required=True)
    actions.add_parser(
        "install",
        help="Install the fujimoto:// handler app in ~/Applications (macOS)",
    )
    actions.add_parser("uninstall", help="Remove the fujimoto:// handler app")
    url = actions.add_parser("url", help="Print the link that opens a session")
    url.add_argument(
        "session", help="Claude session id, a unique prefix of one, or a .jsonl path"
    )
    url.add_argument(
        "--markdown",
        action="store_true",
        help="Print a Markdown link labelled with the session's title",
    )


def _add_restart_commands(sub: argparse._SubParsersAction) -> None:
    """`restart [--all]`."""
    restart = sub.add_parser(
        "restart",
        help="Reload the fujimoto running this session (e.g. after upgrading)",
        description=(
            "Detaches this session's fujimoto, which re-executes itself (picking "
            "up a newly installed version) and reattaches to the same session in "
            "the same terminal. The Claude session keeps running throughout. "
            "Inside a session, `Ctrl-A r` does the same. With --all, restarts "
            "every fujimoto attached to a session; sessions with none are "
            "skipped."
        ),
    )
    restart.add_argument(
        "--all", action="store_true", help="Restart every attached fujimoto"
    )
    restart.add_argument("--json", action="store_true", help="Print JSON")
    # The `Ctrl-A r` binding names its session, since `run-shell` has no pane.
    restart.add_argument("--session", help=argparse.SUPPRESS)


def _reattach_target(name: str) -> LaunchTarget | None:
    """A target for reattaching to running session `name` after a restart.

    None (and so the home screen) when the session has gone or fujimoto has
    no record of it.
    """
    record = session_state.load_state().get(name)
    if record is None or not session_exists(name):
        debug.log("restart.reattach", session=debug.rv(name), result="missing")
        return None
    return LaunchTarget(record.project, Path(record.cwd), name, record.session_type)


def _attach_target(name: str) -> tuple[LaunchTarget | None, bool]:
    """What `fujimoto --attach NAME` should do, and whether it is a reattach.

    A running session is reattached as it is (restart, or a cmux pane
    restored after cmux alone crashed). A session that has gone but whose
    record still reads `RECOVERED` (open, never deliberately stopped) lost its
    process to a crash or reboot; cmux restores the pane, so it is relaunched
    there on its conversation, as resuming the recovered row would. Anything
    else (no record, stopped or parked, a deleted directory, a conversation
    already running elsewhere) gets the home screen: (None, False).
    """
    target = _reattach_target(name)
    if target is not None:
        return target, True
    return _relaunch_target(name), False


def _confirm_relaunch(target: LaunchTarget) -> bool:
    """Ask before relaunching a session whose process has gone.

    A terminal that restores every pane after a crash or reboot would
    otherwise start a claude in all of them at once, which may be what
    brought the machine down. Each pane waits for its own answer instead.
    Enter means yes. With no terminal to ask in, nothing is started.
    """
    name = target.tmux_name
    conversation = (target.resume_session_id or "")[:8]
    if not sys.stdin.isatty():
        debug.log("attach.relaunch_prompt", session=debug.rv(name), answer="no-tty")
        return False
    print(
        f"fujimoto: {name} isn't running; its tmux session has gone "
        "(a crash or reboot?)."
    )
    try:
        answer = input(f"Resume its Claude conversation ({conversation}) here? [Y/n] ")
    except EOFError:
        answer = "n"
    resume = answer.strip().lower() in ("", "y", "yes")
    debug.log(
        "attach.relaunch_prompt",
        session=debug.rv(name),
        answer="yes" if resume else "no",
    )
    return resume


def _relaunch_target(name: str) -> LaunchTarget | None:
    """A target that resumes recovered session `name` under the same name."""
    record = session_state.load_state().get(name)

    def skip(reason: str) -> None:
        debug.log("attach.relaunch", session=debug.rv(name), result=reason)

    if record is None:
        return skip("no-record")
    if record.stop_kind is not StopKind.RECOVERED:
        return skip(f"stop-kind-{record.stop_kind.value}")
    cwd = Path(record.cwd)
    if not cwd.is_dir():
        return skip("cwd-missing")
    conversation = record.claude_session_id
    via = "record"
    if conversation is None and record.session_type == "worktree":
        # A worktree's own directory is its own: its newest transcript is it.
        # Elsewhere (a repo root, a chat directory) several sessions share a
        # directory, so the newest could be another session's.
        latest = get_sessions_for_path(cwd)
        conversation = latest[0].session_id if latest else None
        via = "path"
    if conversation is None:
        return skip("no-conversation")
    if any(s.session_id == conversation for s in live.list_live_sessions()):
        return skip("conversation-running")
    debug.log(
        "attach.relaunch",
        session=debug.rv(name),
        result="relaunch",
        via=via,
        claude_session=conversation,
    )
    return LaunchTarget(record.project, cwd, name, record.session_type, conversation)


def _reattach(target: LaunchTarget) -> str:
    """Attach to an already-running session, skipping launch setup."""
    assert target.tmux_name is not None  # _reattach_target always names it
    debug.log("restart.reattach", session=debug.rv(target.tmux_name), result="attach")
    set_terminal_title(
        _session_terminal_title(
            target.project, target.tmux_name, target.working_dir, target.session_type
        )
    )
    attach_session(target.tmux_name)
    return target.tmux_name


def _restart_fujimoto(tmux_name: str) -> None:
    """Replace this process with a fresh fujimoto that reattaches to `tmux_name`.

    `exec` keeps the pid and the terminal, so the user lands back in the same
    session in the same window, now on whatever version is installed. Returns
    only if the exec failed, leaving the old process to carry on.
    """
    program = fujimoto_executable()
    flags = [a for a in sys.argv[1:] if a in ("--debug", "--debug-redacted")]
    debug.log("restart.exec", session=debug.rv(tmux_name), found=program is not None)
    if program is None:
        print("fujimoto: restart failed: fujimoto not found on PATH", file=sys.stderr)
        return
    _finish_debug_log()
    set_terminal_title("")
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execv(program, [program, *flags, "--attach", tmux_name])
    except OSError as e:
        print(f"fujimoto: restart failed: {e}", file=sys.stderr)


def _add_update_commands(sub: argparse._SubParsersAction) -> None:
    """`update [check|dismiss]`."""
    update = sub.add_parser(
        "update",
        help="Check for a newer fujimoto, or stop sessions offering one",
        description=(
            "With no action, or `check`, asks PyPI for the latest release and "
            "prints how this copy was installed and the command that upgrades "
            "it. `dismiss` stops new sessions offering the upgrade to one "
            "version (the latest known by default); a later release is offered "
            "again. The home-screen banner has its own dismissal (`d`)."
        ),
    )
    update.add_argument("--json", action="store_true", help="Print JSON")
    actions = update.add_subparsers(dest="update_action")
    check = actions.add_parser("check", help="Check PyPI for a newer release")
    check.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON"
    )
    dismiss = actions.add_parser(
        "dismiss", help="Stop new sessions offering the upgrade to one version"
    )
    dismiss.add_argument(
        "version", nargs="?", help="Version to dismiss (default: the latest known)"
    )
    dismiss.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON"
    )


def _add_config_commands(sub: argparse._SubParsersAction) -> None:
    """`config [list|get|set|unset]`."""
    config = sub.add_parser(
        "config",
        help="Show or change fujimoto configuration",
        description=(
            "Show or change configuration. Global config lives in "
            "~/.config/fujimoto/config.yaml, project config in the main "
            "clone's .fujimoto.yaml. With no action, lists every key "
            "(including unset ones), both files and the FUJIMOTO_* "
            "environment variables."
        ),
    )
    project_help = (
        "The repo whose project config to use: a path inside it, or a name "
        "under $FUJIMOTO_GIT_ROOT (default: the current repo)"
    )
    config.add_argument("--project", metavar="NAME|PATH", help=project_help)
    config.add_argument("--json", action="store_true", help="Print JSON")
    config.set_defaults(scope=None)
    actions = config.add_subparsers(dest="config_action")

    listing = actions.add_parser("list", help="List every key, set or not")
    listing.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON"
    )
    listing.add_argument(
        "--project",
        metavar="NAME|PATH",
        default=argparse.SUPPRESS,
        help=project_help,
    )

    def scope_flags(parser: argparse.ArgumentParser, *, required: bool) -> None:
        group = parser.add_mutually_exclusive_group(required=required)
        group.add_argument(
            "--local",
            dest="scope",
            action="store_const",
            const="project",
            help="The project's .fujimoto.yaml (in the main clone)",
        )
        group.add_argument(
            "--global",
            dest="scope",
            action="store_const",
            const="global",
            help="The global config (~/.config/fujimoto/config.yaml)",
        )
        parser.add_argument(
            "--project",
            metavar="NAME|PATH",
            default=argparse.SUPPRESS,
            help=project_help,
        )

    get = actions.add_parser(
        "get",
        help="Print a key's value (exit 1 if unset)",
        description=(
            "Print a key's value. Without --local/--global, prints the "
            "effective value (project beats global). Exits 1 when unset."
        ),
        usage=(
            "fujimoto config get KEY [--local | --global] "
            "[--project NAME|PATH] [--json]"
        ),
    )
    get.add_argument("key")
    get.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON"
    )
    scope_flags(get, required=False)

    set_ = actions.add_parser(
        "set",
        help="Set a key (--local or --global)",
        description=(
            "Set a key. A value that starts with - goes after --, e.g. "
            "`fujimoto config set claude_args --local -- --verbose`."
        ),
        usage=(
            "fujimoto config set KEY (VALUE | -- VALUE...) "
            "(--local | --global) [--project NAME|PATH]"
        ),
    )
    set_.add_argument("key")
    set_.add_argument("value", nargs="?")
    scope_flags(set_, required=True)

    unset = actions.add_parser(
        "unset",
        help="Remove a key (--local or --global)",
        usage=("fujimoto config unset KEY (--local | --global) [--project NAME|PATH]"),
    )
    unset.add_argument("key")
    scope_flags(unset, required=True)


def _run_log_command(args: argparse.Namespace) -> None:
    """`fujimoto log`: one session's transcript, parsed or raw."""
    roles = (
        [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else None
    )
    unknown = sorted(set(roles or ()) - set(session_query.TRANSCRIPT_ROLES))
    if unknown:
        _finish_debug_log()
        valid = ",".join(session_query.TRANSCRIPT_ROLES)
        print(
            f"fujimoto: unknown role(s) {','.join(unknown)} (valid: {valid})",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.summary and (args.after is not None or args.reply_to):
        _finish_debug_log()
        print(
            "fujimoto: --summary can't be combined with --after or --reply-to",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        fields = (
            session_query.parse_fields(args.fields, session_query.LOG_FIELDS)
            if args.fields
            else None
        )
        if fields and not args.json:
            raise session_query.QueryError("--fields needs --json")
        report = session_query.load_log_waiting(
            lambda: session_query.load_log(
                args.session,
                after=args.after,
                reply_to=args.reply_to,
                roles=roles,
                grep=args.grep,
                regex=args.regex,
                case_sensitive=args.case_sensitive,
                context=args.context,
                head=args.head,
                tail=args.tail,
                summary=args.summary,
                index=args.index,
                full=args.full,
            ),
            wait=args.wait,
        )
    except session_query.QueryError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(session_query.dump_json(session_query.log_json(report, fields)))
    else:
        print(session_query.format_log(report))
    _finish_debug_log()


def _session_states(value: str) -> tuple[SessionState, ...]:
    """`--state working,waiting_for_user` as states, rejecting unknown names."""
    names = [name.strip() for name in value.split(",") if name.strip()]
    try:
        return tuple(SessionState(name) for name in names)
    except ValueError:
        valid = ", ".join(state.value for state in SessionState)
        raise argparse.ArgumentTypeError(f"choose from: {valid}") from None


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def _add_broadcast_command(sub: argparse._SubParsersAction) -> None:
    """`broadcast`: signed messages to every listening session (`broadcast.py`)."""
    bc = sub.add_parser(
        "broadcast",
        help="Send a signed message to running fujimoto sessions",
        description=(
            "Send a signed message that every listening fujimoto session (or "
            "one project's) acts on at its next safe stopping point. Off until "
            "`fujimoto broadcast enable` and at least one `add-signer`."
        ),
    )
    bsub = bc.add_subparsers(dest="broadcast_command", required=True)
    send = bsub.add_parser(
        "send",
        help="Sign and send a broadcast",
        usage=(
            "fujimoto broadcast send (TEXT | --signed FILE) "
            "[--project NAME | --all-projects] [--ttl 1h] [--key KEY] [--approval TEXT] "
            "[--wait SECS] [--json]"
        ),
    )
    send.add_argument("text", nargs="?", help="The message")
    send.add_argument(
        "--signed",
        metavar="FILE",
        help="Send a payload signed elsewhere; its signature is FILE.sig",
    )
    scope = send.add_mutually_exclusive_group()
    scope.add_argument("--project", metavar="NAME", help="Only this project's sessions")
    scope.add_argument(
        "--all-projects", action="store_true", help="Every listening session"
    )

    send.add_argument(
        "--ttl", default="1h", help="How long it stays valid (default 1h)"
    )
    send.add_argument("--key", help="Signing key: a key path or a literal public key")
    send.add_argument(
        "--approval",
        metavar="TEXT",
        help=(
            "For an agent signer: what the user approved, quoted in the message "
            "as the agent's claim"
        ),
    )
    send.add_argument(
        "--wait",
        type=float,
        default=5.0,
        metavar="SECS",
        help="How long to wait for delivery receipts (default 5)",
    )
    send.add_argument("--json", action="store_true")
    status = bsub.add_parser("status", help="Recent broadcasts and who received them")
    status.add_argument("id", nargs="?", help="A broadcast id (or part of one)")
    status.add_argument("--json", action="store_true")
    ver = bsub.add_parser(
        "verify",
        help="Check a relayed approval before acting on it (PASS/FAIL)",
        description=(
            "Check, from the mailbox itself, that message ID carries an approval "
            "signed by a trusted key, has not expired, and is addressed to this "
            "session. Exit 0 on PASS, 1 on FAIL."
        ),
    )
    ver.add_argument("id", help="The message id from the preamble")
    ver.add_argument(
        "--session",
        metavar="ID",
        help="Check for this session id (default: $CLAUDE_CODE_SESSION_ID)",
    )
    ver.add_argument("--json", action="store_true")
    fol = bsub.add_parser(
        "follow",
        help="What became of a message sent to one session (delivery, reply, ...)",
        description=(
            "Follow a message from `fujimoto send` by its id: its delivery "
            "receipt, whether a relayed approval verifies for the target and "
            "whether the target's transcript shows it checking, the reply, and "
            "the target's current activity. Waits up to --wait seconds for a "
            "reply, returning early if it is rejected, expires, or the target "
            "is waiting on the user. Read-only."
        ),
    )
    fol.add_argument("id", help="The message id `fujimoto send` printed")
    fol.add_argument(
        "--wait",
        type=float,
        default=30.0,
        metavar="SECS",
        help="Longest to wait for an outcome (default 30; 0 looks once)",
    )
    fol.add_argument("--json", action="store_true")
    show = bsub.add_parser("show", help="Configuration and listening sessions")
    show.add_argument("--json", action="store_true")
    bsub.add_parser(
        "enable", help="Give sessions launched from now on the broadcast hooks"
    )
    bsub.add_parser("disable", help="Stop giving new sessions the broadcast hooks")
    add = bsub.add_parser("add-signer", help="Trust a public key to sign broadcasts")
    add.add_argument("name", help="A label, e.g. laptop or remote-agent")
    add.add_argument("key", help="A literal public key or a path to a .pub file")
    add.add_argument(
        "--role",
        choices=list(broadcast.ROLES),
        default=broadcast.AGENT,
        help=(
            "user: your own key, messages read 'from the user'. agent (default): "
            "an agent acting for you, messages name it"
        ),
    )
    role = bsub.add_parser("set-role", help="Change a signer's role (user or agent)")
    role.add_argument("name")
    role.add_argument("role", choices=list(broadcast.ROLES))
    rm = bsub.add_parser("remove-signer", help="Stop trusting a signer")
    rm.add_argument("name")
    setkey = bsub.add_parser("set-key", help="The key `send` signs with")
    setkey.add_argument(
        "key",
        nargs="?",
        help="A key path or literal public key; omit to use the agent key matching a signer",
    )


def _add_mcp_command(sub: argparse._SubParsersAction) -> None:
    """`mcp [--key KEY]` serves; `mcp setup [--key KEY] [--name N]` checks."""
    mcp = sub.add_parser(
        "mcp",
        help="Run a local MCP server (stdio) for Claude Desktop",
        description=(
            "Serve fujimoto's session tools over MCP on stdin/stdout, for an MCP "
            "client such as Claude Desktop. Needs the `mcp` extra. Run "
            "`fujimoto mcp setup` first: it checks a secure setup and prints the "
            "client config."
        ),
    )
    mcp.add_argument(
        "--key",
        help=(
            "Public key (literal or .pub path) of an agent-role signer held by "
            "your SSH agent; turns on send_message and broadcast"
        ),
    )
    msub = mcp.add_subparsers(dest="mcp_command")
    setup = msub.add_parser(
        "setup",
        help="Check the MCP server's setup and print the Claude Desktop config",
        description=(
            "Checks each step of a secure setup (agent-held signing key with a "
            "passphrase, agent-role signer, broadcast enabled) and prints the "
            "command for anything missing, then the config to add to Claude "
            "Desktop. Read-only, unless a client is named: `setup "
            "claude-desktop` then writes the entry into its config, backing "
            "the file up first."
        ),
    )
    setup.add_argument(
        "client",
        nargs="?",
        choices=("claude-desktop", "chatgpt", "codex"),
        help=(
            "Also write the entry into this client's config, backed up first and "
            "only if every check passes (chatgpt and codex share "
            "~/.codex/config.toml); with --config-only, print it in that "
            "client's format instead"
        ),
    )
    setup.add_argument("--key", help="The public key the server will sign with")
    setup.add_argument(
        "--replace",
        action="store_true",
        help=(
            "With a client: overwrite a fujimoto entry that fujimoto didn't write "
            "(its own entries are updated without it)"
        ),
    )
    setup.add_argument(
        "--name",
        help=(
            "Signer name for this key (default: chatgpt for chatgpt/codex, "
            "else claude-desktop)"
        ),
    )
    doctor = msub.add_parser(
        "doctor",
        help="Check the MCP server your clients are configured with (read-only)",
        description=(
            "For each client with a fujimoto entry (Claude Desktop, ChatGPT/"
            "Codex): checks the launcher runs, starts the server the way the "
            "client would and asks for its tools, and, when the entry has "
            "--key, checks signing readiness against the agent it points at. "
            "Read-only: nothing is signed, sent or changed, and no session is "
            "touched. With no client configured, checks the entry `mcp setup` "
            "would write."
        ),
    )
    doctor.add_argument(
        "client",
        nargs="?",
        choices=("claude-desktop", "chatgpt", "codex"),
        help="Only this client (default: every client)",
    )
    doctor.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        metavar="SECS",
        help="How long the server gets to answer (default 20)",
    )
    doctor.add_argument("--json", action="store_true", help="Print JSON")
    output = setup.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Print JSON")
    output.add_argument(
        "--config-only",
        action="store_true",
        help=(
            'Print only the client config ({"mcpServers": {"fujimoto": …}}) to '
            "paste into Claude Desktop's config; nothing, and exit 1, if a check fails"
        ),
    )


def _run_mcp_command(args: argparse.Namespace) -> None:
    """`fujimoto mcp`: serve over stdio, `setup` to configure, `doctor` to check."""
    if args.mcp_command == "doctor":
        from fujimoto import mcp_doctor

        report = mcp_doctor.diagnose(
            [args.client] if args.client else None, timeout=args.timeout
        )
        print(
            json.dumps(mcp_doctor.doctor_json(report), indent=2)
            if args.json
            else mcp_doctor.format_doctor(report)
        )
        _finish_debug_log()
        if not report.ok:
            sys.exit(1)
        return
    if args.mcp_command == "setup":
        from fujimoto import mcp_setup

        name = args.name or mcp_setup.default_signer(args.client)
        report = mcp_setup.check_setup(args.key, name=name)
        if args.client:
            _install_mcp_client(args, report)
            return
        if args.replace:
            _finish_debug_log()
            print(
                "fujimoto: --replace needs a client (claude-desktop)", file=sys.stderr
            )
            sys.exit(2)
        if args.config_only:
            # stdout is only ever pasteable JSON; a failing setup gets none.
            if report.ok:
                print(json.dumps(mcp_setup.client_config(report), indent=2))
            else:
                print(mcp_setup.format_failures(report), file=sys.stderr)
        elif args.json:
            print(json.dumps(mcp_setup.report_json(report), indent=2))
        else:
            print(mcp_setup.format_report(report))
        _finish_debug_log()
        if not report.ok:
            sys.exit(1)
        return
    from fujimoto import mcp_server

    code = mcp_server.serve(args.key)
    _finish_debug_log()
    if code:
        sys.exit(code)


def _install_mcp_client(
    args: argparse.Namespace, report: mcp_setup_types.SetupReport
) -> None:
    """`fujimoto mcp setup CLIENT`: write the entry if every check passes."""
    from fujimoto import mcp_setup

    if not report.ok:
        _finish_debug_log()
        print(mcp_setup.format_failures(report), file=sys.stderr)
        sys.exit(1)
    if args.config_only:
        # Print in the client's own format (TOML for chatgpt/codex); write nothing.
        print(mcp_setup.client_snippet(args.client, report.desktop_config))
        _finish_debug_log()
        return
    try:
        result = mcp_setup.install_client_config(
            args.client, report.desktop_config, replace=args.replace
        )
    except mcp_setup.InstallError as e:
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        print(json.dumps(mcp_setup.install_json(result), indent=2))
    else:
        print(mcp_setup.format_install(result))
    _finish_debug_log()
    if result.status == mcp_setup.CONFLICT:
        sys.exit(1)


def _add_send_command(sub: argparse._SubParsersAction) -> None:
    """`send`: a signed message to one session (same machinery as `broadcast`)."""
    send = sub.add_parser(
        "send",
        help="Send a signed message to one running fujimoto session",
        description=(
            "Send a signed message to one listening session, which acts on it "
            "at its next safe stopping point. SESSION is its tmux name, peer "
            "name or session-id prefix (see `fujimoto broadcast show`). Uses "
            "the broadcast configuration and signing key."
        ),
        usage=(
            "fujimoto send SESSION TEXT [--ttl 1h] [--key KEY] [--approval TEXT] "
            "[--wait SECS] [--json]"
        ),
    )
    send.add_argument(
        "session", metavar="SESSION", help="tmux name, peer name or id prefix"
    )
    send.add_argument("text", help="The message")
    send.add_argument(
        "--ttl", default="1h", help="How long it stays valid (default 1h)"
    )
    send.add_argument("--key", help="Signing key: a key path or a literal public key")
    send.add_argument(
        "--approval",
        metavar="TEXT",
        help=(
            "For an agent signer: what the user approved, quoted in the message "
            "as the agent's claim"
        ),
    )
    send.add_argument(
        "--wait",
        type=float,
        default=5.0,
        metavar="SECS",
        help="How long to wait for the delivery receipt (default 5)",
    )
    send.add_argument("--json", action="store_true")


def _run_send_command(args: argparse.Namespace) -> None:
    """`fujimoto send SESSION TEXT`: one session, mapping errors to exit 1."""
    try:
        result = broadcast.send(
            args.text,
            None,
            session=args.session,
            ttl=broadcast.parse_ttl(args.ttl),
            key=args.key,
            wait=args.wait,
            approval=args.approval,
        )
    except (broadcast.BroadcastError, OSError) as e:
        debug.log("cli.send_failed", detail=debug.rv(str(e)))
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    print(
        json.dumps(broadcast.send_json(result), indent=2)
        if args.json
        else broadcast.format_send(result)
    )
    _finish_debug_log()


def _broadcast_config_change(args: argparse.Namespace) -> str:
    """Apply an enable/disable/add-signer/remove-signer/set-key; return the message."""
    config = broadcast.load_config(strict=True)
    cmd = args.broadcast_command
    note = "Applies to sessions launched from now on."
    if cmd == "enable":
        config.enabled = True
        msg = "Broadcast enabled. " + note
        if not config.signers:
            msg += (
                "\nNo signers yet: add your key with `fujimoto broadcast add-signer`."
            )
    elif cmd == "disable":
        config.enabled = False
        msg = (
            "Broadcast disabled. "
            + note
            + " Running sessions keep listening until relaunched."
        )
    elif cmd == "add-signer":
        name = broadcast.validate_signer_name(args.name)
        key = broadcast.normalize_public_key(args.key)
        if any(s.name == name for s in config.signers):
            raise broadcast.BroadcastError(f"a signer called {name} already exists")
        config.signers.append(broadcast.Signer(name, key, args.role))
        msg = f"Added signer {name} ({args.role}). " + note
    elif cmd == "set-role":
        if not any(s.name == args.name for s in config.signers):
            raise broadcast.BroadcastError(f"no signer called {args.name}")
        config.signers = [
            replace(s, role=args.role) if s.name == args.name else s
            for s in config.signers
        ]
        article = "an" if args.role == broadcast.AGENT else "a"
        msg = f"{args.name} is now {article} {args.role} signer. " + note
    elif cmd == "remove-signer":
        before = len(config.signers)
        config.signers = [s for s in config.signers if s.name != args.name]
        if len(config.signers) == before:
            raise broadcast.BroadcastError(f"no signer called {args.name}")
        msg = (
            f"Removed signer {args.name}. Sessions already running still trust "
            "it until relaunched."
        )
    else:  # set-key
        if args.key:
            path = Path(args.key).expanduser()
            config.signing_key = (
                str(path)
                if path.is_file()
                else broadcast.normalize_public_key(args.key)
            )
            msg = f"`broadcast send` will sign with {config.signing_key}."
        else:
            config.signing_key = None
            msg = "`broadcast send` will sign with the agent key matching a signer."
    broadcast.save_config(config)
    debug.log(
        "cli.broadcast_config",
        command=cmd,
        enabled=config.enabled,
        signers=len(config.signers),
    )
    return msg


def _run_broadcast_command(args: argparse.Namespace) -> None:
    """`fujimoto broadcast …`: dispatch, mapping `BroadcastError` to exit 1."""
    cmd = args.broadcast_command
    try:
        if cmd == "send":
            if bool(args.text) == bool(args.signed):
                raise broadcast.BroadcastError("give either TEXT or --signed FILE")
            if args.signed:
                if args.project or args.all_projects:
                    raise broadcast.BroadcastError(
                        "--signed payloads carry their own scope; "
                        "drop --project/--all-projects"
                    )
                payload_path = Path(args.signed)
                result = broadcast.submit(
                    payload_path.read_bytes(),
                    Path(f"{args.signed}.sig").read_bytes(),
                    wait=args.wait,
                )
            else:
                if args.all_projects:
                    project: str | None = None
                elif args.project:
                    project = args.project
                else:
                    try:
                        project = get_project_name()
                    except GitError as e:
                        raise broadcast.BroadcastError(
                            "not in a git repo: pass --project NAME or --all-projects"
                        ) from e
                result = broadcast.send(
                    args.text,
                    project,
                    ttl=broadcast.parse_ttl(args.ttl),
                    key=args.key,
                    wait=args.wait,
                    approval=args.approval,
                )
            print(
                json.dumps(broadcast.send_json(result), indent=2)
                if args.json
                else broadcast.format_send(result)
            )
        elif cmd == "status":
            rows = broadcast.status(args.id)
            print(
                json.dumps(broadcast.status_json(rows), indent=2)
                if args.json
                else broadcast.format_status(rows)
            )
        elif cmd == "verify":
            verdict = broadcast.verify_approval(
                args.id, args.session or session_query.calling_session_id()
            )
            print(
                json.dumps(broadcast.verdict_json(verdict), indent=2)
                if args.json
                else broadcast.format_verdict(verdict)
            )
            if not verdict.passed:
                _finish_debug_log()
                sys.exit(1)
        elif cmd == "follow":
            from fujimoto import follow

            if args.wait < 0:
                raise broadcast.BroadcastError("--wait must be 0 or more")
            report = follow.follow(args.id, wait=args.wait)
            print(
                json.dumps(follow.follow_json(report), indent=2)
                if args.json
                else follow.format_follow(report)
            )
        elif cmd == "show":
            config = broadcast.load_config(strict=True)
            print(
                json.dumps(broadcast.show_json(config), indent=2)
                if args.json
                else broadcast.format_show(config)
            )
        else:
            print(_broadcast_config_change(args))
    except (broadcast.BroadcastError, OSError) as e:
        debug.log("cli.broadcast_failed", command=cmd, detail=debug.rv(str(e)))
        _finish_debug_log()
        print(f"fujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    _finish_debug_log()


def _add_resume_commands(sub: argparse._SubParsersAction) -> None:
    """`resume` (start or reconnect a session by id) and `stop`."""
    resume = sub.add_parser(
        "resume",
        help="Resume a Claude session by id",
        description=(
            "Resume a Claude session in the directory it ran in. With --detach "
            "it starts in the background and prints JSON, including the peer "
            "name to SendMessage it at. A session that is already running is "
            "connected to, never started twice. Arguments after -- are passed "
            "to claude and saved as the session's launch options."
        ),
        usage=(
            "fujimoto resume SESSION [--fork] [--detach [--wait SECS]] "
            "[--prompt TEXT] [--parent NAME] [-- CLAUDE_ARGS...]"
        ),
    )
    resume.add_argument(
        "session", help="Claude session id, a unique prefix of one, or a .jsonl path"
    )
    resume.add_argument(
        "--fork",
        action="store_true",
        help="Continue in a new conversation (--fork-session), leaving this one as it is",
    )
    resume.add_argument(
        "--detach",
        action="store_true",
        help="Start in the background; print the session's details as JSON and exit",
    )
    resume.add_argument(
        "--wait",
        type=float,
        default=15.0,
        metavar="SECS",
        help=(
            "With --detach, how long to wait for claude to register before "
            "reporting (default 15)"
        ),
    )
    resume.add_argument(
        "--prompt", metavar="TEXT", help="First message to send once it starts"
    )
    resume.add_argument(
        "--parent",
        metavar="NAME",
        help="Peer address of the calling session; the resumed one is told to reply there",
    )

    stop = sub.add_parser(
        "stop",
        help="Stop a running session, keeping it resumable",
        description=(
            "Stop a session's claude process. The session stays on the home "
            "screen as stopped (or parked, with --park) and can be resumed; "
            "its transcript is untouched."
        ),
    )
    stop.add_argument(
        "session", help="tmux session name, or a Claude session id or prefix"
    )
    stop.add_argument(
        "--park",
        action="store_true",
        help="Mark the session as parked: set aside to come back to",
    )
    stop.add_argument("--json", action="store_true", help="Print JSON")

    connect = sub.add_parser(
        "connect",
        help="Attach to a running headless session in this terminal",
        description=(
            "Attach to a headless (background) session — the Windows "
            "without-tmux launch mode. Renders its live stream, forwards "
            "what you type, and supports /interrupt, /stop and /detach. "
            "Detaching leaves the session running. Without a name, picks "
            "among the running headless sessions."
        ),
    )
    connect.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Headless session name (default: pick among running headless sessions)",
    )

    # Hidden: the detached supervisor entry point (`headless.launch` spawns
    # it); never meant to be typed by a human, so no help text.
    supervise = sub.add_parser("supervise", help=argparse.SUPPRESS)
    supervise.add_argument("session")


def _add_query_commands(sub: argparse._SubParsersAction) -> None:
    """The read-only `search`, `list`, `log` and `agent-instructions` subcommands."""
    sub.add_parser(
        "agent-instructions",
        help="Print a guide to the session tools, written for AI agents",
        description=(
            "Print a short guide to fujimoto's command-line session tools "
            "(search, log, resume, stop, new) and when an agent would use "
            "them. Point an agent at it from its instructions file."
        ),
    )
    search = sub.add_parser(
        "search",
        help="Search session transcripts",
        description=(
            "Search Claude session transcripts for the current project (the "
            "repo containing the current directory, plus its worktrees), "
            "newest first; outside any repo, every project. Each hit names "
            "the session, its worktree, whether it is running, and snippets "
            "of the matching text."
        ),
    )
    search.add_argument("query", help="Text to find (a regex with --regex)")
    where = search.add_mutually_exclusive_group()
    where.add_argument(
        "--project",
        metavar="NAME|PATH",
        help="Search this project: a path inside it, or a name under $FUJIMOTO_GIT_ROOT",
    )
    where.add_argument(
        "--all-projects",
        action="store_true",
        help="Search every transcript on this machine",
    )
    search.add_argument(
        "-e", "--regex", action="store_true", help="Treat the query as a regex"
    )
    search.add_argument(
        "-s", "--case-sensitive", action="store_true", help="Match case exactly"
    )
    search.add_argument(
        "--raw",
        action="store_true",
        help=(
            "Match the raw transcript (tool calls, tool output, file contents) "
            "instead of only what the user and Claude said"
        ),
    )
    search.add_argument(
        "-n",
        "--limit",
        type=_non_negative,
        default=session_query.DEFAULT_LIMIT,
        metavar="N",
        help=f"Stop after N matching sessions (default {session_query.DEFAULT_LIMIT}; 0 = no limit)",
    )
    search.add_argument(
        "--sort",
        choices=[order.value for order in session_query.SortOrder],
        default=session_query.SortOrder.RECENT.value,
        help=(
            "recent (default): newest first, stopping at --limit. relevance: "
            "most message-text matches first (then tool matches), which scans "
            "every transcript before taking the top --limit"
        ),
    )
    search.add_argument(
        "--include-self",
        action="store_true",
        help=(
            "Keep the calling Claude session's own transcript "
            f"(${session_query.CALLING_SESSION_ENV}), which is skipped by default"
        ),
    )
    search.add_argument("--json", action="store_true", help="Print JSON")

    listing = sub.add_parser(
        "list",
        help="List sessions, newest first",
        description=(
            "List Claude sessions for the current project (the repo containing "
            "the current directory, plus its worktrees), newest first; outside "
            "any repo, every project. Each row gives the project/worktree, when "
            "it was last used, the session id, whether it is running (with its "
            "peer name and what it is waiting for), and its title. Name "
            "sessions to list just those."
        ),
    )
    listing.add_argument(
        "sessions",
        nargs="*",
        metavar="SESSION",
        help=(
            "List only these sessions: an id, a unique id prefix, a .jsonl path, "
            "or a running session's peer name (scope flags and -n are ignored)"
        ),
    )
    list_where = listing.add_mutually_exclusive_group()
    list_where.add_argument(
        "--project",
        metavar="NAME|PATH",
        help="List this project: a path inside it, or a name under $FUJIMOTO_GIT_ROOT",
    )
    list_where.add_argument(
        "--all-projects",
        action="store_true",
        help="List every session on this machine",
    )
    listing.add_argument(
        "-n",
        "--limit",
        type=_non_negative,
        default=session_query.DEFAULT_LIMIT,
        metavar="N",
        help=f"Show the newest N sessions (default {session_query.DEFAULT_LIMIT}; 0 = all)",
    )
    listing.add_argument(
        "--running", action="store_true", help="Only sessions that are running now"
    )
    listing.add_argument(
        "--waiting",
        action="store_true",
        help=(
            "Only running sessions waiting on the user: a permission prompt, a "
            "question, a dialog, or an idle prompt"
        ),
    )
    listing.add_argument(
        "--state",
        type=_session_states,
        default=(),
        metavar="STATE[,STATE]",
        help=(
            "Only sessions whose transcript ends in one of these states: "
            + ", ".join(state.value for state in SessionState)
        ),
    )
    listing.add_argument(
        "--fields",
        metavar="FIELD[,FIELD]",
        help=(
            "With --json, return only these fields of each session "
            "(e.g. session_id,state,active.peer_name,active.waiting)"
        ),
    )
    listing.add_argument("--json", action="store_true", help="Print JSON")

    log = sub.add_parser(
        "log",
        help="Print a session transcript",
        description=(
            "Print one session's transcript, parsed into messages. If the "
            "parser cannot structure it, the raw JSONL lines are printed "
            "instead, with a warning."
        ),
    )
    log.add_argument(
        "session",
        help="Claude session id, a unique prefix of one, or a .jsonl path",
    )
    view = log.add_mutually_exclusive_group()
    view.add_argument(
        "--summary",
        action="store_true",
        help=(
            "Only the first prompt, the final exchange, and the PR, Jira and "
            "Slack links the session mentions"
        ),
    )
    view.add_argument(
        "--grep",
        metavar="PATTERN",
        help=(
            "Only messages (raw: lines) containing PATTERN, looking in the "
            "whole text even where the output is clipped"
        ),
    )
    log.add_argument(
        "--index",
        type=_non_negative,
        metavar="N",
        help=(
            "Only message N (the #N in headings), whatever its role and in "
            "full. Can't be combined with the options that select messages"
        ),
    )
    log.add_argument(
        "--full",
        action="store_true",
        help=(
            "Don't clip long tool inputs and results (default: the first 20 "
            "lines or 2,000 characters of each). Can be very long: narrow it "
            "with --grep, --tail or --after, or use --index"
        ),
    )
    log.add_argument(
        "-e", "--regex", action="store_true", help="Treat --grep as a regex"
    )
    log.add_argument(
        "-s",
        "--case-sensitive",
        action="store_true",
        help="--grep matches case exactly",
    )
    log.add_argument(
        "-C",
        "--context",
        type=_non_negative,
        default=0,
        metavar="N",
        help="With --grep, also show N messages either side of each match",
    )
    ends = log.add_mutually_exclusive_group()
    ends.add_argument(
        "--head",
        type=_non_negative,
        metavar="N",
        help="Only the first N messages (raw: lines)",
    )
    ends.add_argument(
        "--tail",
        type=_non_negative,
        metavar="N",
        help="Only the last N messages (raw: lines)",
    )
    log.add_argument(
        "--roles",
        metavar="LIST",
        help=(
            "Comma-separated roles to keep (default: all but injected): "
            + ",".join(session_query.TRANSCRIPT_ROLES)
        ),
    )
    log.add_argument(
        "--after",
        type=int,
        metavar="CURSOR",
        help=(
            "Only messages after this index; pass the `cursor` a previous "
            "call reported to read just what is new"
        ),
    )
    log.add_argument(
        "--reply-to",
        metavar="ID",
        help=(
            "Only the messages answering one `broadcast send` / `send` "
            "delivery, by its id"
        ),
    )
    log.add_argument(
        "--wait",
        type=float,
        default=0.0,
        metavar="SECS",
        help="Re-read until something matches, for up to SECS seconds",
    )
    log.add_argument(
        "--fields",
        metavar="FIELD[,FIELD]",
        help=(
            "With --json, return only these fields "
            "(e.g. summary.last_assistant,active.status,cursor)"
        ),
    )
    log.add_argument("--json", action="store_true", help="Print JSON")


def _start_debug_log(*, redact: bool) -> None:
    """Open the diagnostic log and record the environment snapshot."""
    try:
        logger = debug.enable(redact=redact)
    except OSError as exc:
        print(f"fujimoto: could not open debug log: {exc}", file=sys.stderr)
        return
    print(f"fujimoto: debug log → {logger.path}", file=sys.stderr)
    if redact:
        print("fujimoto: sensitive values are redacted in this log", file=sys.stderr)
    debug.log_environment()
    debug.log_section("run")


def _finish_debug_log() -> None:
    """Close the diagnostic log and remind the user where it is."""
    path = debug.log_path()
    if path is None:
        return
    debug.log("shutdown")
    debug.disable()
    print(f"fujimoto: debug log written to {path}", file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    """fujimoto's argument parser (also used to check the agent guide's examples)."""
    parser = argparse.ArgumentParser(
        prog="fujimoto",
        add_help=True,
        description=("Manage Claude Code sessions in git worktrees and repositories."),
        epilog=(
            "AI agents: run `fujimoto agent-instructions` for a guide to the "
            "session tools, written for agents.\n"
            "For one command's options, run `fujimoto help COMMAND`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"fujimoto {get_version()}",
    )
    parser.add_argument(
        "--create-config",
        action="store_true",
        help="Write a commented .fujimoto.yaml template to the main clone and exit",
    )
    # Its own dest: a subcommand's `--project` would overwrite this one.
    parser.add_argument(
        "--project",
        dest="open_project",
        metavar="NAME|PATH",
        help=(
            "Open the home screen (or --create-config) for this project: a path "
            "inside it, or a name under $FUJIMOTO_GIT_ROOT (default: the current "
            "repo). For a command's own --project, put it after the command"
        ),
    )
    # Internal: `_restart_fujimoto` re-executes fujimoto with this to reattach.
    parser.add_argument("--attach", metavar="SESSION", help=argparse.SUPPRESS)
    parser.add_argument(
        "--debug",
        action="store_true",
        help=(
            "Write a detailed diagnostic log to ~/.fujimoto/logs "
            "(override the directory with $FUJIMOTO_LOG_DIR)"
        ),
    )
    parser.add_argument(
        "--debug-redacted",
        action="store_true",
        help=(
            "Like --debug, but replace usernames, project/session/branch names "
            "and path components with shape-preserving redaction tokens"
        ),
    )
    sub = parser.add_subparsers(dest="command")
    help_cmd = sub.add_parser(
        "help",
        help="Show help: `fujimoto help` for everything, `fujimoto help CMD` for one",
        description=(
            "Print fujimoto's help. With a command name, print that command's "
            "options. AI agents: `fujimoto agent-instructions` is the guide to "
            "the session tools, written for agents."
        ),
    )
    help_cmd.add_argument(
        "topic",
        nargs="?",
        help="A command name, e.g. new or search",
    )
    pane = sub.add_parser("pane", help="Per-session pane actions")
    pane.add_argument("action", choices=["vscode", "terminal"])
    pane.add_argument("--session", required=True)
    _add_query_commands(sub)
    _add_resume_commands(sub)
    _add_config_commands(sub)
    _add_broadcast_command(sub)
    _add_send_command(sub)
    _add_update_commands(sub)
    _add_restart_commands(sub)
    _add_link_commands(sub)
    _add_mcp_command(sub)
    new = sub.add_parser(
        "new",
        help="Create a worktree and launch Claude in it",
        description=(
            "Create a worktree session and launch Claude in it. Arguments "
            "after -- are passed to claude and saved as the session's "
            "launch options."
        ),
        usage=(
            "fujimoto new TITLE [--base BRANCH | --current] "
            "[--project NAME|PATH] [--prompt TEXT] [--parent NAME] "
            "[--detach] [-- CLAUDE_ARGS...]"
        ),
    )
    new.add_argument("title", help="Session title, e.g. fix-unit-tests")
    base_group = new.add_mutually_exclusive_group()
    base_group.add_argument(
        "--base",
        metavar="BRANCH",
        help="Branch to start from (default: fetch & use origin/<default branch>)",
    )
    base_group.add_argument(
        "--current",
        action="store_true",
        help="Start from the current branch (with --project PATH, the one there)",
    )
    new.add_argument(
        "--project",
        metavar="NAME|PATH",
        help=(
            "Create it in this project: a path inside it, or a name under "
            "$FUJIMOTO_GIT_ROOT (default: the current repo)"
        ),
    )
    new.add_argument(
        "--prompt",
        metavar="TEXT",
        help="First message to send to the new claude session",
    )
    new.add_argument(
        "--parent",
        metavar="NAME",
        help=(
            "Peer address of the Claude session starting this one (as shown by "
            "ListAgents); the new session is told it can message it"
        ),
    )
    new.add_argument(
        "--detach",
        action="store_true",
        help=(
            "Start the session without attaching; print its details as JSON and exit"
        ),
    )
    _add_chat_command(sub)

    return parser


def _add_chat_command(sub: argparse._SubParsersAction) -> None:
    chat = sub.add_parser(
        "chat",
        help="Start a chat session: for questions and conversation, not work",
        description=(
            "Start a chat session in the project root (default), a worktree or "
            "the project's scratch directory. No worktree is created. Arguments "
            "after -- are "
            "passed to claude."
        ),
        usage=(
            "fujimoto chat [TITLE] [--in WORKTREE | --in-scratch] [--project NAME|PATH] "
            "[--prompt TEXT] [--parent NAME] [--detach] [-- CLAUDE_ARGS...]"
        ),
    )
    chat.add_argument(
        "title", nargs="?", default="", help="Optional title (default: chat-N)"
    )
    where = chat.add_mutually_exclusive_group()
    where.add_argument(
        "--in",
        dest="in_worktree",
        metavar="WORKTREE",
        help="Run in this worktree (its name, or a unique part of it)",
    )
    where.add_argument(
        "--in-scratch",
        dest="in_scratch",
        action="store_true",
        help=(
            "Run in the project's scratch directory outside the repository "
            "(~/.fujimoto/chats/<project>/)"
        ),
    )
    # The flag's first name, before the directory became a persistent
    # per-project one. Still accepted; no longer advertised.
    where.add_argument(
        "--in-temp",
        dest="in_scratch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    chat.add_argument(
        "--project",
        metavar="NAME|PATH",
        help=(
            "The project to chat about: a path inside it, or a name under "
            "$FUJIMOTO_GIT_ROOT (default: the current repo)"
        ),
    )
    chat.add_argument("--prompt", metavar="TEXT", help="First message to send")
    chat.add_argument(
        "--parent",
        metavar="NAME",
        help="Peer address of the Claude session starting this one",
    )
    chat.add_argument(
        "--detach",
        action="store_true",
        help="Start without attaching; print its details as JSON and exit",
    )


def main() -> None:
    parser = _build_parser()
    argv, claude_args = _split_claude_args(sys.argv[1:])
    args = parser.parse_args(argv)
    if claude_args is not None and not (
        args.command in ("new", "resume", "chat")
        or (args.command == "config" and args.config_action == "set")
    ):
        parser.error(
            "arguments after -- are only accepted by 'new', 'resume', 'chat' "
            "and 'config set'"
        )
    if args.command == "new" and not slugify(args.title):
        parser.error("title must contain at least one letter or digit")
    if args.command == "config" and args.project and args.scope == "global":
        parser.error("--project names a repo, so it can't be used with --global")
    if args.command and args.open_project is not None:
        parser.error(
            f"put --project after the command: fujimoto {args.command} … --project "
            "NAME|PATH (if it takes one)"
        )
    if args.debug or args.debug_redacted:
        _start_debug_log(redact=args.debug_redacted)
    if args.command == "pane":
        _run_pane_command(args.action, args.session)
        return
    if args.command == "search":
        _run_search_command(args)
        return
    if args.command == "list":
        _run_list_command(args)
        return
    if args.command == "log":
        _run_log_command(args)
        return
    if args.command == "stop":
        _run_stop_command(args)
        return
    if args.command == "connect":
        _run_connect_command(args)
        return
    if args.command == "supervise":
        headless.supervise(args.session)
        _finish_debug_log()
        return
    if args.command == "config":
        _run_config_command(args, claude_args)
        return
    if args.command == "broadcast":
        _run_broadcast_command(args)
        return
    if args.command == "send":
        _run_send_command(args)
        return
    if args.command == "update":
        _run_update_command(args)
        return
    if args.command == "restart":
        _run_restart_command(args)
        return
    if args.command == "open":
        _run_open_command(args)
        return
    if args.command == "link":
        _run_link_command(args)
        return
    if args.command == "mcp":
        _run_mcp_command(args)
        return
    if args.command == "agent-instructions":
        print(session_query.agent_instructions(), end="")
        _finish_debug_log()
        return
    if args.command == "help":
        _run_help_command(parser, args.topic)
        _finish_debug_log()
        return
    if args.open_project is not None:
        path, root = _project_checkout(args.open_project)
        debug.log("cli.open_project", path=debug.rp(path), config=args.create_config)
        if args.create_config:
            _create_config(root)
            return
        # The same as running fujimoto there, even from inside another repo.
        os.chdir(path)
    if args.create_config:
        _create_config()
        return

    if args.command == "chat" and args.detach:
        # Needs no TUI and so no repo under the cwd: `--project` names one.
        _prepare_chat(args, claude_args)
        _finish_debug_log()
        return
    if args.command == "resume" and args.detach:
        # The session says where it runs (a scratch chat is outside any repo),
        # and its project comes from that, not from the cwd.
        _prepare_resume(args, claude_args)
        _finish_debug_log()
        return
    if args.command == "resume":
        # Before the prerequisite check, which needs the cwd to be a repo.
        _enter_session_checkout(args.session)
    if args.command in ("new", "chat") and args.project:
        # Likewise: `--project` stands in for being in a repo.
        args.project = _enter_project(args.project)

    try:
        issues = _check_prerequisites()
        debug.log("prerequisites", issues=len(issues))
        if issues:
            for issue in issues:
                debug.log("prerequisite_issue", detail=debug.rv(issue))
            _finish_debug_log()
            print("fujimoto: configuration error\n", file=sys.stderr)
            for issue in issues:
                print(f"  {issue}\n", file=sys.stderr)
            sys.exit(1)

        # `fujimoto new` skips the TUI for its first launch only; detaching
        # then lands on the home screen like any other session.
        initial_target: LaunchTarget | None = None
        # `--attach` is how a restarted fujimoto (see `_restart_fujimoto`)
        # gets back into the session it was restarted from, and how a cmux
        # pane restored after a crash or reboot gets back into its session
        # (relaunching it when the reboot took the process with it).
        reattach = False
        if args.attach:
            initial_target, reattach = _attach_target(args.attach)
            if initial_target is not None and not reattach:
                if not _confirm_relaunch(initial_target):
                    initial_target = None
        if args.command in ("new", "resume", "chat"):
            prepare = {
                "new": _prepare_new_session,
                "resume": _prepare_resume,
                "chat": _prepare_chat,
            }[args.command]
            initial_target = prepare(args, claude_args)
            if initial_target is None:  # --detach: launched, nothing to attach
                _finish_debug_log()
                return
            if headless.should_use_headless():
                # Windows without tmux: launch in the background and attach
                # here, in this terminal. Detach later leaves it running.
                _run_headless_attach(initial_target)
                _finish_debug_log()
                return
        pending_fork: Path | None = None
        pending_close: LaunchTarget | None = None
        while True:
            if initial_target is not None:
                target, initial_target = initial_target, None
            else:
                set_terminal_title(f"{ICON_WIZARD} fujimoto")
                app = SessionApp(pending_fork=pending_fork, pending_close=pending_close)
                pending_fork = None
                pending_close = None
                app.run()
                target = app._launch_target

            if target:
                if reattach:
                    reattach = False
                    resolved_name = _reattach(target)
                else:
                    resolved_name = _start_launch(target)
                if resolved_name is None:
                    continue  # setup failed and on_error=abort -> reopen the TUI
                project_name = target.project
                working_dir = target.working_dir
                session_type = target.session_type
                # `Ctrl-A f` / `s` / `x` inside the session flag it and detach,
                # handing the work to the TUI (which can show pickers/prompts).
                action = take_pending_action(resolved_name)
                if action == PENDING_RESTART:
                    # Only returns if the exec failed; the old code carries on.
                    _restart_fujimoto(resolved_name)
                elif action == PENDING_FORK:
                    pending_fork = working_dir
                elif action == PENDING_STOP:
                    # Stop needs no prompt: the record stays open, so the
                    # session reappears as a stopped row ready to resume.
                    try:
                        kill_session(resolved_name)
                    except TmuxError:  # pragma: no cover
                        pass
                    session_state.mark_stopped(resolved_name)
                elif action == PENDING_CLOSE:
                    pending_close = LaunchTarget(
                        project_name, working_dir, resolved_name, session_type
                    )
            else:
                debug.log("tui.exit", reason="quit")
                break
        set_terminal_title("")
        _finish_debug_log()
    except (ConfigError, GitError) as e:
        set_terminal_title("")
        debug.log_exception("fatal", e)
        _finish_debug_log()
        print(f"\nfujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    except TmuxError as e:
        set_terminal_title("")
        debug.log_exception("fatal", e)
        _finish_debug_log()
        print(f"\nfujimoto: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        set_terminal_title("")
        debug.log("interrupted")
        _finish_debug_log()
        print("\nAborted.")
        sys.exit(130)

# Project setup file

Every option in `.fujimoto.yaml`. For a gentler start, see [Set up each project](../everyday/project-setup.md).

## The .fujimoto.yaml file

Worktrees start as clean checkouts, so untracked local files (e.g. `.env`) and
per-worktree setup aren't carried over automatically. Drop an optional
`.fujimoto.yaml` in your **main clone** to declare what fujimoto should do when
it creates a worktree — and, optionally, every time you launch a session in one.

fujimoto reads the file from the main clone (not from the worktree), so it's
typically a **local, uncommitted file** — add it to `.git/info/exclude` or
`.gitignore`, since it often references local-only files like `.env`.

Scaffold a fully commented starter file with:

```sh
fujimoto --create-config      # writes .fujimoto.yaml to the main clone's root
fujimoto --create-config --project website   # for another repo, from any directory
```

Every section is optional:

```yaml
# Copy files from the main repo into the new worktree.
copy:
  - .env                       # string form -> copied once, at creation
  - path: config/secrets.json
    when: always               # re-copied on every launch (keeps it in sync)
  - "certs/*.pem"              # glob patterns are supported

# Link files instead of copying (hard link by default; falls back to a copy
# with a warning if the worktree is on a different filesystem).
link:
  - path: shared/model.bin
    type: symbolic             # hard (default) | symbolic

# What to do if an init command fails (without continue_on_error):
#   abort (default) returns to the menu; continue launches the session anyway.
on_error: abort

# Run setup commands in the worktree after files are placed.
init:
  - uv sync                    # e.g. create the worktree's virtualenv
  - run: ./scripts/dev-setup.sh {{ worktree_dir }}
    when: always
    continue_on_error: true
    cwd: "{{ source_dir }}"    # optional; defaults to the worktree root

# Extra claude CLI arguments for every session in this project (a list, or a
# string split like a shell would). A session's own saved launch options win.
claude_args: [--plugin-dir, ./plugins]

# Keep this project's sessions out of `fujimoto broadcast` (on by default once
# broadcast is enabled globally).
broadcast: false
```

Notes:

- **`when`** controls timing: `once` (default) runs only the first time the
    worktree is created; `always` runs on every connection — creating it,
    reconnecting to a running session, and relaunching/resuming an existing one.
    A `copy` with `always` overwrites the worktree's file each time, so edits
    made there are lost.
- **An invalid file** doesn't stop a session from starting, but none of its
    setup runs. The home screen shows the error, and commands such as
    `fujimoto new` print `worktree setup skipped` with the reason.
- **Paths** are relative to the repo root; the destination mirrors the same
    relative path inside the worktree.
- **`init` commands** run (before the session is attached) via `sh -x`, so each
    command and its output is shown, stopping at the first failure unless
    `continue_on_error: true`. `{{ source_dir }}` and `{{ worktree_dir }}` expand
    to the main repo and worktree paths. On failure you're prompted to acknowledge
    the error before the screen is handed to the session.
- **`claude_args`** applies to worktree, project-root and chat sessions alike
    (a chat in the scratch directory is outside the repo, so it doesn't see them). See [Launch options](session-actions.md#launch-options) for how it
    interacts with options saved per session.
- **`broadcast: false`** opts the project out of
    [broadcasts](messaging.md#fujimoto-broadcast). It can only opt out.
- fujimoto itself never creates a `.venv` — that's `uv` (or your tooling)
    running inside the worktree. Use an `init: [uv sync]` entry to set one up.

## Sharing mypy's cache between worktrees

mypy writes a `.mypy_cache`, often 100–200 MB, in every worktree. There are two
ways to avoid paying for it each time:

| | Clone the newest cache (recommended) | Symlink one shared cache |
|---|---|---|
| Disk use | Almost none at first; grows as each worktree's cache changes, and by most of a full cache after a mypy upgrade | One cache in total |
| First run in a new worktree | Fast once any worktree has a cache | Fast once the shared cache is filled |
| Switching between worktrees | No effect on each other | Each run rewrites entries for files that differ |
| Overlapping mypy runs | Safe: each worktree has its own cache | **Can give wrong results**, both false errors and missed ones, and a bad entry can persist |
| Filesystem | Needs copy-on-write (APFS, Btrfs, XFS) to save space | Any |
| Upkeep | Delete caches in idle worktrees now and then | Delete the shared cache if results look wrong |

**Clone** copies the most recently used cache from a sibling worktree or the main
clone. With no cache to copy, it does nothing and mypy starts cold:

```yaml
init:
  - run: '[ -e .mypy_cache ] || { src=$(ls -td "{{ worktree_dir }}"/../*/.mypy_cache/3.* "{{ source_dir }}"/.mypy_cache/3.* 2>/dev/null | head -1); [ -z "$src" ] || cp -cRp "$(dirname "$src")" .mypy_cache; }'
    continue_on_error: true
```

`cp -c` is the macOS copy-on-write flag; on Linux use `cp -Rp --reflink=auto`,
which makes a full copy where the filesystem has no reflinks (ext4, for example).
Keep `-p`: mypy rejects cache entries whose modification times changed. `du`
reports each clone at full size even though the blocks are shared.

**Symlink** suits you if you never run mypy in two worktrees at once. Agent
sessions and commit hooks make overlaps easy to miss, and mypy takes no lock. A CI
run with its own cache catches missed errors before merge, but not the false
errors that block a local commit:

```yaml
init:
  - run: '[ -e .mypy_cache ] || { mkdir -p "{{ source_dir }}/.mypy_cache" && ln -s "{{ source_dir }}/.mypy_cache" .mypy_cache; }'
    continue_on_error: true
```

Ignore it as `.mypy_cache`, without a trailing slash: `.mypy_cache/` doesn't match
a symlink.

**`.venv` doesn't need this.** uv already installs packages as copy-on-write
clones (macOS) or hard links (Linux) from its own cache, so an `init: [uv sync]`
environment uses little extra disk, whatever `du` says. Keep uv's cache on the
same filesystem as your worktrees, or it falls back to full copies. Don't symlink
or copy a `.venv` between worktrees: its editable install and script paths point
at the worktree it was created in.

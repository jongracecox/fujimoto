# Set up each project

A new worktree is a clean checkout: no `.env`, no installed dependencies. Tell
fujimoto once what your project needs and every new worktree arrives ready.

```sh
fujimoto --create-config
```

This writes a commented `.fujimoto.yaml` to your main clone. Most projects need
only a few lines:

```yaml
copy:
  - .env              # copied into each new worktree
init:
  - uv sync           # or npm install, bundle install…
```

```mermaid
flowchart LR
    A["New worktree<br>session"] --> B["Create worktree<br>and branch"]
    B --> C["Copy and link<br>files"]
    C --> D["Run init<br>commands"]
    D --> E["Launch Claude"]
```

If an init command fails, you see the error and go back to the menu rather than
into a half-ready session.

!!! note "Usually kept out of git"

    fujimoto reads this file from your main clone, and it often mentions files
    only you have. Add it to `.git/info/exclude` to keep it local.

## A few useful extras

```yaml
copy:
  - path: config/secrets.json
    when: always                          # overwrite it on every launch
claude_args: [--plugin-dir, ./plugins]    # for every session in this project
model: sonnet                             # this project's default model
```

To use one model everywhere, whatever you last picked with `/model`:

```sh
fujimoto config set model opus --global
```

Every option is in [Project setup file](../reference/project-setup.md),
including how to share a mypy cache between worktrees.

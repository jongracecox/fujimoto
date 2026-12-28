# Documentation site

User documentation lives in `site/`, is built by
[Zensical](https://zensical.org) from `zensical.toml`, and is published to
<https://jongracecox.github.io/fujimoto/> by `.github/workflows/pages.yml`.
`docs/` is for contributors and is not published.

```sh
uv run --only-group docs zensical serve            # preview with live reload
uv run --only-group docs zensical build --strict   # what CI runs; output in build/site
```

`--strict` fails on a dead link or anchor. `tests/test_site.py` parses every
`fujimoto …` example with the real argument parser and checks that every page
is in the nav.

## How it is organised

The nav is a ladder. Each section adds one idea to the one before, so a reader
can stop at any point with something that works:

| Section | Adds |
|---|---|
| `start/` | One session, then the home screen |
| `everyday/` | Session types, finding old work, project setup |
| `together/` | Sessions that read, start and message each other |
| `outside/` | Other agents driving sessions, and the security model |
| `recipes.md` | Short task-first answers |
| `reference/` | Every option and edge case |

- **Guides stay short.** They cover the common case, then link to the reference
  page. An option, caveat or edge case goes in `reference/`, not in a guide.
- **People use the TUI, agents use the CLI.** Lead every page with the home
  screen, or with something to ask an agent. Show a command to a person only
  when the TUI can't do it (`config`, `link install`, `mcp setup`, `broadcast`).
  In `reference/`, the CLI pages open with the home-screen equivalent.
- **Don't mention a later idea early.** `start/` and `everyday/` don't explain
  signing or MCP.
- **The README is a pitch and a quick start.** It links to the site with
  absolute URLs, because PyPI shows it too.

## Diagrams

- **Mermaid** for flows, sequences and states: a fenced `mermaid` block.
- **SVG** for the few pictures where layout carries the meaning, in
  `site/assets/diagrams/`. They are inlined with the snippets extension
  (`--8<-- "ladder.svg"` inside `<figure class="diagram">`), so they take their
  colours from `site/assets/extra.css` and follow light and dark mode. An
  `<img>` would lose that. Use the classes there, never literal colours, and
  leave no blank lines in the file: one would end the HTML block.

## Things to know

- **`site/open/index.html` must keep its path.** Every session link points at
  `/fujimoto/open/`. Zensical copies it unchanged, and CI compares the built
  copy with the source before publishing. See [modules/links.md](modules/links.md).
- **Python-Markdown is not GitHub Markdown.** Content nested in a list needs
  four spaces, and a list needs a blank line before it.
- **Zensical is pinned** in the `docs` dependency group because it is in beta.
  It was chosen over Material for MkDocs, which PyPI marks as inactive, and
  over Astro Starlight, which would add Node to the repo.

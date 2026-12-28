"""Checks on the documentation site's source in site/."""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fujimoto.cli import _build_parser, _split_claude_args

ROOT = Path(__file__).parent.parent
SITE = ROOT / "site"
PAGES = sorted(SITE.rglob("*.md"))
_SHELL_BLOCK = re.compile(r"^( *)```sh\n(.*?)^\1```", re.MULTILINE | re.DOTALL)


def _nav_pages(nav: list[dict[str, Any]]) -> Iterator[str]:
    for entry in nav:
        for target in entry.values():
            if isinstance(target, str):
                yield target
            else:
                yield from _nav_pages(target)


def _examples(text: str) -> list[list[str]]:
    """The arguments of every `fujimoto …` line in a page's shell blocks."""
    found = []
    for _, block in _SHELL_BLOCK.findall(text):
        for line in block.replace("\\\n", " ").splitlines():
            for command in line.split("&&"):
                if not command.strip().startswith("fujimoto"):
                    continue
                if re.search(r"\[[A-Z-]", command):
                    continue  # a usage synopsis, not a command to run
                command = command.replace("CURSOR", "0")  # an int option
                found.append(shlex.split(command, comments=True)[1:])
    return found


def test_nav_lists_every_page_once() -> None:
    config = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))
    nav = list(_nav_pages(config["project"]["nav"]))
    assert sorted(nav) == [page.relative_to(SITE).as_posix() for page in PAGES]


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(SITE).as_posix())
def test_examples_parse(page: Path) -> None:
    """The site's commands must stay valid as the CLI changes."""
    parser = _build_parser()
    for argv in _examples(page.read_text(encoding="utf-8")):
        own, _ = _split_claude_args(argv)
        try:
            parser.parse_args(own)
        except SystemExit:
            pytest.fail(f"invalid example: fujimoto {shlex.join(argv)}")


def test_examples_are_found() -> None:
    """Guards the check above against silently matching nothing."""
    total = sum(len(_examples(p.read_text(encoding="utf-8"))) for p in PAGES)
    assert total > 100

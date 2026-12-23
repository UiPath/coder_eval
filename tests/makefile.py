"""Read a rule of the repository's Makefile: its prerequisites and its recipe."""

from __future__ import annotations

import itertools
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
MAKEFILE = REPO / "Makefile"


def _lines() -> list[str]:
    return MAKEFILE.read_text(encoding="utf-8").splitlines()


def rule(target: str) -> str:
    """The line that starts the rule of ``target``."""
    return next(line for line in _lines() if line.startswith(f"{target}:"))


def prerequisites(target: str) -> list[str]:
    """The prerequisites of ``target``: the words after the colon and before the ``##`` help text."""
    return rule(target).removeprefix(f"{target}:").split("##", 1)[0].split()


def recipe(target: str) -> list[str]:
    """The recipe of ``target``: the tab-indented lines after its rule, stripped."""
    lines = _lines()
    start = lines.index(rule(target)) + 1
    return [line.strip() for line in itertools.takewhile(lambda line: line.startswith("\t"), lines[start:])]

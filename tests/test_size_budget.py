"""The size budget: modules and classes over every shipped package.

A test tree is outside it: a parametrised suite grows with the cases it covers, and capping that
would trade coverage for a line count. The package has no line total (ADR 0020#size-budget-module-limit).
"""

import ast
from pathlib import Path

import pytest

from tests.lint.runner import PACKAGES, SRC
from tools.workspace import EXTENSION_TREES


pytestmark = pytest.mark.lint

MODULE_LINES = 800
"""Longest module allowed."""
CLASS_LINES = 600
"""Longest class allowed."""

_CLAUDE_MD = Path(__file__).resolve().parents[1] / "CLAUDE.md"


def line_count(source: str) -> int:
    return len(source.splitlines())


def module_violations(
    rel: str, source: str, *, module_limit: int = MODULE_LINES, class_limit: int = CLASS_LINES
) -> list[str]:
    failures: list[str] = []
    lines = line_count(source)
    if lines > module_limit:
        failures.append(f"{rel}: {lines} lines (module limit {module_limit})")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.end_lineno is not None:
            length = node.end_lineno - node.lineno + 1
            if length > class_limit:
                failures.append(f"{rel}::{node.name}: {length} lines (class limit {class_limit})")
    return failures


def package_violations(src: Path) -> list[str]:
    """Every module and class in ``src`` over its limit."""
    failures: list[str] = []
    for path in sorted(src.rglob("*.py")):
        failures += module_violations(path.relative_to(src).as_posix(), path.read_text(encoding="utf-8"))
    return failures


@pytest.mark.parametrize("package", PACKAGES, ids=[path.name for path in PACKAGES])
def test_package_within_budget(package: Path) -> None:
    assert package_violations(package) == []


def test_the_budget_reaches_every_kind_of_package() -> None:
    assert SRC in PACKAGES
    for tree in EXTENSION_TREES:
        assert any(path.parent.parent.name == tree for path in PACKAGES), tree


def test_claude_md_states_the_budget() -> None:
    text = " ".join(_CLAUDE_MD.read_text(encoding="utf-8").split())
    assert f"No module over {MODULE_LINES} lines and no class over {CLASS_LINES} lines," in text


def test_long_module_is_named() -> None:
    source = "\n".join(f"x{i} = {i}" for i in range(MODULE_LINES + 1)) + "\n"
    failures = module_violations("long.py", source)
    assert failures == [f"long.py: {MODULE_LINES + 1} lines (module limit {MODULE_LINES})"]


def test_module_at_the_limit_passes() -> None:
    source = "\n".join(f"x{i} = {i}" for i in range(MODULE_LINES)) + "\n"
    assert module_violations("edge.py", source) == []


def test_long_class_is_named() -> None:
    body = "\n".join(f"    a{i} = {i}" for i in range(CLASS_LINES))
    source = f"class Big:\n{body}\n"
    failures = module_violations("big.py", source, module_limit=10_000)
    assert failures == [f"big.py::Big: {CLASS_LINES + 1} lines (class limit {CLASS_LINES})"]

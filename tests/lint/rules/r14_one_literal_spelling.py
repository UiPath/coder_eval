"""R14: a set of two or more string ``Literal`` members is spelled once in the shipped packages.

The defect is one value set typed in several places: a new member then reaches some of them
only. The rule groups every ``Literal[...]`` subscript (``Literal`` or ``typing.Literal``) by
the set of its string members, so the order of the members does not matter. A set with one
extra or one missing member is another set, and it passes. A ``StrEnum`` is out of scope,
because a Typer option needs one.

A tree rule, not a per-file one: it compares every module under the paths it is given, so it
is outside ``ALL_RULES`` and runs as its own tree test. A module under a ``tests/`` segment
is skipped.

``# noqa: R14`` on the line of one spelling suppresses that spelling only, and R11 makes it
name a reason and an ADR.
"""

import ast
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from tests.lint.rules.base import modules_outside_test_trees
from tests.lint.runner import comment_lines, is_suppressed
from tests.lint.violation import Violation


def _names_literal(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "Literal") or (
        isinstance(node, ast.Attribute) and node.attr == "Literal"
    )


def _string_members(node: ast.Subscript) -> frozenset[str]:
    arguments = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
    return frozenset(
        argument.value
        for argument in arguments
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    )


def literal_spellings(paths: Sequence[Path]) -> list[Violation]:
    """One violation per spelling of a string member set that is spelled twice or more under ``paths``.

    Each message names the other spellings as ``path:line``. A spelling whose line carries a
    ``# noqa: R14`` that R11 accepts is dropped; the other spellings still report.
    """
    spellings: dict[frozenset[str], list[tuple[Path, ast.Subscript]]] = defaultdict(list)
    comments: dict[Path, dict[int, str]] = {}
    for module in modules_outside_test_trees(paths):
        source = module.read_text(encoding="utf-8")
        comments[module] = comment_lines(source)
        for node in ast.walk(ast.parse(source, filename=module.as_posix())):
            if isinstance(node, ast.Subscript) and _names_literal(node.value):
                members = _string_members(node)
                if len(members) >= 2:
                    spellings[members].append((module, node))
    violations: list[Violation] = []
    for members, sites in spellings.items():
        if len(sites) < 2:
            continue
        spelled = ", ".join(repr(member) for member in sorted(members))
        for module, node in sites:
            others = ", ".join(f"{other.as_posix()}:{site.lineno}" for other, site in sites if site is not node)
            violation = Violation(
                rule_id="R14",
                file=module.as_posix(),
                line=node.lineno,
                col=node.col_offset,
                message=f"Literal[{spelled}] is also spelled at {others}; define one alias and import it",
            )
            if not is_suppressed(comments[module], violation):
                violations.append(violation)
    return sorted(violations, key=lambda violation: (violation.file, violation.line))

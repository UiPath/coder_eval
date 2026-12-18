"""R12: a function body is written once in the shipped packages.

The defect is a helper copied into a second module: a fix then reaches one copy only. The rule
drops a leading docstring, skips a body of fewer than 3 statements (nested statements count),
and compares the exact AST of what is left. It does not normalize names, so two copies that
differ in one name or one string pass it.

A tree rule, not a per-file one: it compares every module under the paths it is given, so it
is outside ``ALL_RULES`` and runs as its own tree test. A module under a ``tests/`` segment
is skipped, because a test helper may repeat.

``# noqa: R12`` on a ``def`` line suppresses that copy only, and R11 makes it name a reason
and an ADR.
"""

import ast
import hashlib
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from tests.lint.rules.base import modules_outside_test_trees
from tests.lint.runner import comment_lines, is_suppressed
from tests.lint.violation import Violation


_MIN_STATEMENTS = 3


def _body_digest(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    body = node.body
    first = body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        body = body[1:]
    if sum(isinstance(sub, ast.stmt) for statement in body for sub in ast.walk(statement)) < _MIN_STATEMENTS:
        return None
    return hashlib.sha256(ast.dump(ast.Module(body=body, type_ignores=[])).encode()).hexdigest()


def duplicate_bodies(paths: Sequence[Path]) -> list[Violation]:
    """One violation per copy of a body that occurs twice or more under ``paths``.

    Each message names the other copies as ``path:line name``. A copy whose ``def`` line
    carries a ``# noqa: R12`` that R11 accepts is dropped; the other copies still report.
    """
    copies: dict[str, list[tuple[Path, ast.FunctionDef | ast.AsyncFunctionDef]]] = defaultdict(list)
    comments: dict[Path, dict[int, str]] = {}
    for module in modules_outside_test_trees(paths):
        source = module.read_text(encoding="utf-8")
        comments[module] = comment_lines(source)
        for node in ast.walk(ast.parse(source, filename=module.as_posix())):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (digest := _body_digest(node)):
                copies[digest].append((module, node))
    violations: list[Violation] = []
    for members in copies.values():
        if len(members) < 2:
            continue
        for module, node in members:
            others = ", ".join(f"{other.as_posix()}:{fn.lineno} {fn.name}" for other, fn in members if fn is not node)
            violation = Violation(
                rule_id="R12",
                file=module.as_posix(),
                line=node.lineno,
                col=node.col_offset,
                message=f"{node.name} has the same body as {others}; keep one copy and import it",
            )
            if not is_suppressed(comments[module], violation):
                violations.append(violation)
    return sorted(violations, key=lambda violation: (violation.file, violation.line))

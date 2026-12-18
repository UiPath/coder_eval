"""R04: an optional measurement defaults to ``None``, never to a numeric zero.

A field annotated ``X | None`` says the value may be absent. A default of ``0`` or ``0.0`` makes
"nobody measured this" read as "it was measured and was zero": a duration of ``0ms`` or a cost
of ``$0`` reads as a measurement, not as a gap.

The check is type-driven only: the annotation contains ``None`` and the default is a
numeric-zero literal, bare or inside ``Field(0, ...)`` / ``Field(default=0)``. There is no name
heuristic. ``x: int | None = 0`` fires. ``x: int | None = None``, ``x: int = 0`` and
``x: bool | None = False`` pass.

``# noqa: R04`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule


def _mentions_none(annotation: ast.expr) -> bool:
    """True when ``None`` appears anywhere in the annotation: ``X | None``, ``Optional[X]``."""
    for node in ast.walk(annotation):
        if isinstance(node, ast.Constant) and node.value is None:
            return True
        if isinstance(node, ast.Name) and node.id in {"None", "Optional"}:
            return True
        if isinstance(node, ast.Attribute) and node.attr == "Optional":
            return True
    return False


def _numeric_zero(node: ast.expr | None) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int | float)
        and not isinstance(node.value, bool)
        and node.value == 0
    )


def _default_of(value: ast.expr | None) -> ast.expr | None:
    """The default a field assignment sets: the bare value, or ``Field``'s first argument."""
    if value is None:
        return None
    if not isinstance(value, ast.Call):
        return value
    for keyword in value.keywords:
        if keyword.arg == "default":
            return keyword.value
    return value.args[0] if value.args else None


class UnmeasuredIsNone(BaseRule):
    id = "R04"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for statement in node.body:
            if not isinstance(statement, ast.AnnAssign) or not isinstance(statement.target, ast.Name):
                continue
            if _mentions_none(statement.annotation) and _numeric_zero(_default_of(statement.value)):
                self.violation(
                    statement,
                    f"{statement.target.id!r} may be absent but defaults to a numeric zero. "
                    "An unmeasured value is None; a zero is a measurement.",
                    span="line",
                )
        self.generic_visit(node)

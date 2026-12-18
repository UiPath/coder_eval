"""R03: a score is matched, never coalesced; a record's score or rate is a ``Score``.

``weighted_score is None`` means *nothing measured this row*; ``weighted_score == 0.0`` means
*this row was measured and scored nothing*. ``score or 0.0`` erases the difference and publishes
a real-looking number that every consumer reads as a genuine miss.

Two checks:

* Under ``src/coder_eval/``, a score coalesced to a numeric literal fires: ``score or 0.0``,
  ``score if score is not None else 0.0``, ``row.get("weighted_score", 0.0)`` and
  ``score_value(row.weighted_score) or 0.0``.
* Under ``src/coder_eval/schema/records/``, a score-like or rate-like field annotated
  ``float | None`` fires: that record type is ``Score``, which a reader has to match.

``# noqa: R03`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast
import re

from tests.lint.rules.base import BaseRule


_RECORDS_PATH = "src/coder_eval/schema/records/"

_SCORE_NAME = re.compile(
    r"^(weighted_score|score|average_score|pass_rate|error_share|reference_similarity"
    r"|commands_efficiency|[a-z_]*_rate)$"
)
"""Trailing-segment match: ``result.weighted_score`` and ``summary.pass_rate`` fire,
``sample_rate_limit`` does not. ``error_share``, ``reference_similarity`` and
``commands_efficiency`` are named one by one because each is a 0-1 measurement whose spelling no
suffix catches (arch#records, divergence 7)."""


_UNWRAPPERS = frozenset({"score_value"})
"""Helpers that turn a ``Score`` into ``float | None``; their result is as coalescable as a field."""


def _score_name(node: ast.expr) -> str | None:
    """The score-ish name this expression stands for, or ``None``."""
    if isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Call):
        return _unwrapper_name(node)
    else:
        return None
    return name if _SCORE_NAME.match(name) else None


def _unwrapper_name(node: ast.Call) -> str | None:
    called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
    return called if called in _UNWRAPPERS else None


def _dict_get_score(node: ast.Call) -> str | None:
    """The score-ish key of a ``<mapping>.get("<key>", <default>)`` call, or ``None``."""
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "get" and len(node.args) == 2):
        return None
    key = node.args[0]
    if not (isinstance(key, ast.Constant) and isinstance(key.value, str) and _SCORE_NAME.match(key.value)):
        return None
    return key.value if _numeric_literal(node.args[1]) else None


def _numeric_literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool)


def _is_float_or_none(annotation: ast.expr) -> bool:
    """True for ``float | None`` and ``None | float``, written either way round."""
    if not isinstance(annotation, ast.BinOp) or not isinstance(annotation.op, ast.BitOr):
        return False
    names = {_annotation_name(annotation.left), _annotation_name(annotation.right)}
    return names == {"float", "None"}


def _annotation_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and node.value is None:
        return "None"
    return None


class ScoreMatchedExhaustively(BaseRule):
    id = "R03"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._records_scope = _RECORDS_PATH in filepath.replace("\\", "/")

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if isinstance(node.op, ast.Or):
            for left, right in zip(node.values, node.values[1:], strict=False):
                name = _score_name(left)
                if name is not None and _numeric_literal(right):
                    self._coalesced(node, name)
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        test = node.test
        is_none_test = (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.IsNot)
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value is None
        )
        if is_none_test and _numeric_literal(node.orelse):
            name = _score_name(test.left) if isinstance(test, ast.Compare) else None
            if name is not None:
                self._coalesced(node, name)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        key = _dict_get_score(node)
        if key is not None:
            self._coalesced(node, key)
        self.generic_visit(node)

    def _coalesced(self, node: ast.AST, name: str) -> None:
        self.violation(
            node,
            f"{name!r} is coalesced to a numeric literal. None means the row was never "
            "measured; a literal means it was measured and scored that value. Omit the "
            "value, keep None, or branch on `is None`.",
            span="line",
        )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self._records_scope and isinstance(node.target, ast.Name) and _is_float_or_none(node.annotation):
            name = _score_name(node.target)
            if name is not None:
                self.violation(
                    node,
                    f"record field {name!r} is `float | None`. A 0-1 measurement that may be "
                    "absent is a `Score` (Measured | Unmeasured), so a reader has to match it.",
                    span="line",
                )
        self.generic_visit(node)

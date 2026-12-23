"""R05: a duration is computed in ``kernel/timing.py``, and nowhere else.

The defect is two subtraction seams that disagree by a unit or a basis: seconds against
milliseconds, or the wall clock against a monotonic counter. Both give a number that typechecks
and is wrong by a factor or by a clock step.

``kernel/timing.py`` and ``schema/records/common.py`` are exempt. Everywhere else in
``src/coder_eval`` the rule flags a ``.total_seconds()`` call, a ``timedelta(...)``
construction, a read of a ``time`` clock function, a multiplication or division by a unit
constant (``1000``, ``60``, ``3600`` and the other unit literals, or ``MS_PER_SECOND``), and a
subtraction whose operand is a ``now()``, ``utcnow()`` or ``timestamp()`` call. A constant that
is not a duration gets a name of its own.

``# noqa: R05`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast
import re

from tests.lint.rules.base import BaseRule, in_source
from tests.lint.violation import Violation


_EXEMPT = re.compile(r"(?:^|[/\\])src[/\\]coder_eval[/\\](?:kernel[/\\]timing\.py|schema[/\\]records[/\\]common\.py)$")

_TIME_MODULE = "time"
_TIME_READS = frozenset({"time", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns"})
_UNAMBIGUOUS_TIME_READS = _TIME_READS - {"time"}
"""The clock names that mean nothing else, so a bare call to one is a clock read. ``time()`` is
excluded: too common a variable name to flag on sight, and its dotted form is still caught."""

_STAMP_READS = frozenset({"now", "utcnow", "timestamp"})
_DURATION_BUILDS = frozenset({"timedelta"})
_UNIT_CONSTANTS = frozenset({1000, 1_000_000, 1_000_000_000, 60, 3600, 86400})
_UNIT_NAMES = frozenset({"MS_PER_SECOND"})
_SCALING = (ast.Mult, ast.Div, ast.FloorDiv)


def _is_unit(node: ast.expr) -> bool:
    """A literal that converts between time units, or the name of one."""
    if isinstance(node, ast.Constant):
        return (
            not isinstance(node.value, bool) and isinstance(node.value, int | float) and node.value in _UNIT_CONSTANTS
        )
    return isinstance(node, ast.Name) and node.id in _UNIT_NAMES


def _calls(node: ast.expr, names: frozenset[str]) -> bool:
    """A call whose callee's final name is one of ``names``."""
    if not isinstance(node, ast.Call):
        return False
    callee = node.func
    if isinstance(callee, ast.Attribute):
        return callee.attr in names
    return isinstance(callee, ast.Name) and callee.id in names


class TimingOnlyInKernelTiming(BaseRule):
    id = "R05"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        normalized = filepath.replace("\\", "/")
        self._in_scope = in_source(normalized) and not _EXEMPT.search(normalized)
        self._module_names = {_TIME_MODULE}
        self._clock_names = set(_UNAMBIGUOUS_TIME_READS)

    def check(self, tree: ast.AST) -> list[Violation]:
        """Learn what ``time`` and its clocks are called here, then judge the calls.

        A pass of its own, not the visit itself: an import normally sits above its use, but
        nothing in the language says so, and a rule that missed an alias would be silent.
        """
        self._learn_aliases(tree)
        return super().check(tree)

    def _learn_aliases(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._module_names |= {alias.asname or alias.name for alias in node.names if alias.name == _TIME_MODULE}
            elif isinstance(node, ast.ImportFrom) and node.module == _TIME_MODULE:
                self._clock_names |= {
                    alias.asname or alias.name for alias in node.names if alias.name in _UNAMBIGUOUS_TIME_READS
                }

    def visit_Call(self, node: ast.Call) -> None:
        if self._in_scope:
            callee = node.func
            if isinstance(callee, ast.Attribute) and callee.attr == "total_seconds":
                self._name(node, "`.total_seconds()` converts a duration")
            elif _calls(node, _DURATION_BUILDS):
                self._name(node, "`timedelta(...)` constructs a duration")
            elif self._reads_a_clock(callee):
                self._name(node, "a clock is read directly")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if self._in_scope:
            if isinstance(node.op, _SCALING) and (_is_unit(node.left) or _is_unit(node.right)):
                self._name(node, "a unit constant scales a duration")
            elif isinstance(node.op, ast.Sub) and (_calls(node.left, _STAMP_READS) or _calls(node.right, _STAMP_READS)):
                self._name(node, "a clock reading is subtracted in place")
        self.generic_visit(node)

    def _reads_a_clock(self, callee: ast.expr) -> bool:
        """``time.monotonic()`` under any name the module carries here, or a bare clock name."""
        if isinstance(callee, ast.Attribute):
            return (
                callee.attr in _TIME_READS
                and isinstance(callee.value, ast.Name)
                and callee.value.id in self._module_names
            )
        return isinstance(callee, ast.Name) and callee.id in self._clock_names

    def _name(self, node: ast.AST, what: str) -> None:
        self.violation(
            node,
            f"{what} outside kernel/timing.py. Every duration goes through that seam "
            "(timing.elapsed_ms, at_ms, busy_ms), and a unit conversion through "
            "schema.records.common.seconds / ms, so two sites cannot disagree about a unit or a "
            "clock basis.",
            span="line",
        )

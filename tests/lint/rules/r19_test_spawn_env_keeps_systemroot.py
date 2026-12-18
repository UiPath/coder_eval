"""R19: a test spawn whose environment is a fresh mapping keeps ``SYSTEMROOT``.

A Windows child without ``SYSTEMROOT`` does not start. The test then fails only on the Windows job,
or it passes there and tests nothing when it does not read the result. In ``tests/`` and each
plugin's tests, a ``subprocess`` or ``asyncio`` spawn (R06's `SpawnRule`) whose ``env=`` is a dict
display, a dict comprehension or a ``dict(...)`` call that reads no ``environ`` passes that mapping
through ``coder_eval_adapter.spawn.windows_environ`` on the Windows arm
(``env=env if os.name != "nt" else windows_environ(env)``), as the docstring of that function
prescribes.

A test that does not run on the Windows job is exempt: a module ``pytestmark``, or a decorator of an
enclosing function or class, that is ``pytest.mark.skipif(<cond>)`` where ``<cond>`` is true on
Windows (``os.name == "nt"``, ``os.name != "posix"``, ``sys.platform == "win32"``, ``not POSIX``,
or an ``or`` with one such operand), ``pytest.mark.skip``, or a mark that ``make test`` deselects
(`OFF_THE_WINDOWS_JOB`). A module-level name bound to such a mark is read, one level deep. A skip
spelled another way (``skipif(BASH is None)``) does not name Windows, so it is not exempt.

An environment built in a variable first (``env = {...}; run(..., env=env)``) is not seen. A mapping
that reads one key of ``os.environ`` (``{"PATH": os.environ["PATH"]}``) counts as inherited, so it
is not seen either.

``# noqa: R19`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast
import re
from collections.abc import Mapping
from typing import Final

from tests.lint.rules.base import bindings, reads_environ
from tests.lint.rules.r06_explicit_stdin_and_env import SpawnRule
from tools.workspace import REPO


_MESSAGE = (
    "a fresh env= has no SYSTEMROOT, and a Windows child without it does not start. On the Windows arm, "
    'pass windows_environ(env) (`env=env if os.name != "nt" else windows_environ(env)`), or skip the test '
    "on Windows (ADR 0020#test-spawn-fresh-environment)."
)


def deselected_marks(makefile: str) -> frozenset[str]:
    """The marks that ``UNIT_MARKER`` deselects: ``make test`` skips them, and the Windows job runs ``make test``."""
    line = next(line for line in makefile.splitlines() if line.startswith("UNIT_MARKER"))
    return frozenset(re.findall(r"\bnot (\w+)", line))


OFF_THE_WINDOWS_JOB: Final = deselected_marks((REPO / "Makefile").read_text(encoding="utf-8"))
"""Read from the ``Makefile``, the one place the marker lives."""


def _true_on_windows(condition: ast.expr) -> bool:
    if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or):
        return any(_true_on_windows(value) for value in condition.values)
    if isinstance(condition, ast.UnaryOp) and isinstance(condition.op, ast.Not):
        operand = condition.operand
        return (isinstance(operand, ast.Name) and operand.id == "POSIX") or (
            isinstance(operand, ast.Attribute) and operand.attr == "POSIX"
        )
    if not (isinstance(condition, ast.Compare) and len(condition.ops) == 1):
        return False
    right = condition.comparators[0]
    if not isinstance(right, ast.Constant):
        return False
    left, op = ast.unparse(condition.left), condition.ops[0]
    if left == "os.name":
        return (isinstance(op, ast.Eq) and right.value == "nt") or (
            isinstance(op, ast.NotEq) and right.value == "posix"
        )
    return left == "sys.platform" and isinstance(op, ast.Eq) and right.value == "win32"


def _off_windows(mark: ast.expr, names: Mapping[str, ast.expr]) -> bool:
    if isinstance(mark, ast.Name) and mark.id in names:
        return _off_windows(names[mark.id], {})
    if isinstance(mark, ast.List | ast.Tuple):
        return any(_off_windows(element, names) for element in mark.elts)
    marker = mark.func if isinstance(mark, ast.Call) else mark
    if isinstance(marker, ast.Attribute) and (marker.attr == "skip" or marker.attr in OFF_THE_WINDOWS_JOB):
        return True
    if isinstance(mark, ast.Call) and isinstance(mark.func, ast.Attribute) and mark.func.attr == "skipif":
        condition = mark.args[0] if mark.args else next((k.value for k in mark.keywords if k.arg == "condition"), None)
        return condition is not None and _true_on_windows(condition)
    return False


def _fresh(value: ast.expr) -> bool:
    built = isinstance(value, ast.Dict | ast.DictComp) or (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "dict"
    )
    return built and not reads_environ(value)


class FreshEnvKeepsSystemroot(SpawnRule):
    id = "R19"

    def visit_Module(self, node: ast.Module) -> None:
        self._names = dict(bindings(node.body))
        mark = self._names.get("pytestmark")
        self._skipped = int(mark is not None and _off_windows(mark, self._names))
        super().visit_Module(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node)

    def _scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        off = any(_off_windows(decorator, self._names) for decorator in node.decorator_list)
        self._skipped += off
        self.generic_visit(node)
        self._skipped -= off

    def visit_Call(self, node: ast.Call) -> None:
        fresh = any(keyword.arg == "env" and _fresh(keyword.value) for keyword in node.keywords)
        if fresh and not self._skipped and self.spawner(node) is not None:
            self.violation(node, _MESSAGE, span="line")
        self.generic_visit(node)

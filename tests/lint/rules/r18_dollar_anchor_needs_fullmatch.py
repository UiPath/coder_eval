"""R18: a pattern that ends in an unescaped ``$`` is not applied with ``match`` or ``search``.

``$`` also matches before a final ``\\n``, so ``.match`` with ``^[a-z]+$`` accepts ``"id\\n"``. A
suffix search has the same defect. The rule collects each name that a module binds, at any
depth, to a ``re.compile(<string literal>, ...)`` call whose literal is anchored and not
multiline. It flags ``<name>.match(`` and ``<name>.search(``, and ``re.match`` and ``re.search``
with such a literal. ``re`` is found by any spelling an import gives it, so ``import re as regex``
is seen.

A literal is anchored when it ends in ``$`` and the run of backslashes directly before that ``$``
has an even length: ``a$`` and ``a\\\\$`` are anchored, ``a\\$`` is not. It is multiline when its
flags argument names ``re.M`` or ``re.MULTILINE``, in any spelling an import gives it, or when it
starts with a flags-only group that holds ``m``, such as ``(?m)``.

Blind spots: the rule does not see a pattern held on an attribute, imported from another module or
built at run time. It also does not see a chained ``re.compile("a$").match(s)``, a ``pattern=``
keyword, a bytes or f-string pattern, a walrus or tuple binding, or a name as the pattern of
``re.match`` or ``re.search``.

``# noqa: R18`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
Judged on every file of ``ROOTS``, with no scope filter.
"""

import ast
import re
from collections.abc import Mapping

from tests.lint.rules.base import BaseRule, bindings, imported_names, qualified


_APPLIED = frozenset({"match", "search"})
_APPLIED_BY_RE = frozenset(f"re.{name}" for name in _APPLIED)
_MULTILINE = frozenset({"M", "MULTILINE"})
_MULTILINE_BY_RE = frozenset(f"re.{name}" for name in _MULTILINE)
_FLAGS_ONLY_GROUP = re.compile(r"\(\?[aiLmsux]*m[aiLmsux]*\)")


class DollarAnchorNeedsFullmatch(BaseRule):
    id = "R18"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._imported: dict[str, str] = {}
        self._anchored: set[str] = set()

    def visit_Module(self, node: ast.Module) -> None:
        self._imported = imported_names(node)
        self._anchored = {
            name
            for name, value in bindings(ast.walk(node))
            if isinstance(value, ast.Call)
            and qualified(value.func, self._imported) == "re.compile"
            and _anchored(value, flags_at=1, imported=self._imported)
        }
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        dotted = qualified(func, self._imported)
        if dotted is not None and dotted in _APPLIED_BY_RE and _anchored(node, flags_at=2, imported=self._imported):
            self._name(node, dotted)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr in _APPLIED
            and isinstance(func.value, ast.Name)
            and func.value.id in self._anchored
        ):
            self._name(node, f"{func.value.id}.{func.attr}")
        self.generic_visit(node)

    def _name(self, node: ast.Call, call: str) -> None:
        self.violation(
            node,
            f'`{call}` with a pattern that ends in `$` also accepts a trailing newline ("id\\n"). Use '
            "`.fullmatch(` for the whole string, or end the pattern with `\\Z` for a suffix "
            "(ADR 0020#anchor-means-whole-string).",
            span="line",
        )


def _anchored(call: ast.Call, *, flags_at: int, imported: Mapping[str, str]) -> bool:
    """Whether the call's first argument is a string literal that ends in an unescaped ``$``, outside
    multiline mode; ``flags_at`` is the position of the call's flags argument, and ``imported`` is the
    module's import map."""
    pattern = call.args[0] if call.args else None
    if not (isinstance(pattern, ast.Constant) and isinstance(pattern.value, str) and pattern.value.endswith("$")):
        return False
    text: str = pattern.value
    body = text[:-1]
    escaped = (len(body) - len(body.rstrip("\\"))) % 2 == 1
    return not escaped and not _multiline(call, flags_at, text, imported)


def _multiline(call: ast.Call, flags_at: int, text: str, imported: Mapping[str, str]) -> bool:
    flags = (
        call.args[flags_at]
        if len(call.args) > flags_at
        else next((keyword.value for keyword in call.keywords if keyword.arg == "flags"), None)
    )
    named = flags is not None and any(
        (isinstance(inner, ast.Attribute) and inner.attr in _MULTILINE)
        or (isinstance(inner, ast.Name) and imported.get(inner.id) in _MULTILINE_BY_RE)
        for inner in ast.walk(flags)
    )
    return named or _FLAGS_ONLY_GROUP.match(text) is not None

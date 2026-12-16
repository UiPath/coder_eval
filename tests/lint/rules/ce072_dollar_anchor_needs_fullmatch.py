"""CE072: a ``$``-anchored regex must not be applied with ``.match(``.

``$`` also matches just before a trailing newline, so ``.match`` with a pattern that
ends in ``$`` accepts ``"XAI_API_KEY\\n"``. Such a pattern always means "the whole
string", which is ``.fullmatch(`` (or a ``\\Z`` anchor).

Flags, per module: ``X.match(`` where ``X`` is a plain name bound to
``re.compile(<literal ending in an unescaped $>)`` anywhere in the module, and
``re.match(<literal ending in an unescaped $>, ...)``.

BLIND SPOT: a pattern held on an attribute (``self.X``), built at runtime, or
imported from another module is not resolved. ``re.compile`` reached through an
alias is missed.

Add ``# noqa: CE072`` on the call line for a deliberate prefix match.

Rationale: .claude/notes/lint-rules.md § CE072
"""

import ast

from tests.lint.rules.base import BaseRule


_MESSAGE = (
    "a `$`-anchored pattern applied with `.match(` also accepts a trailing newline "
    "('NAME\\n'); use `.fullmatch(` or anchor with `\\Z`"
)


def _is_re_attr(func: ast.expr, attr: str) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr == attr
        and isinstance(func.value, ast.Name)
        and (func.value.id == "re")
    )


def _dollar_anchored(node: ast.expr | None) -> bool:
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return False
    pattern = node.value
    return pattern.endswith("$") and not pattern.endswith("\\$")


class DollarAnchorNeedsFullmatch(BaseRule):
    id = "CE072"

    def check(self, tree: ast.AST) -> list:
        self._anchored: set[str] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and _is_re_attr(node.value.func, "compile")
                and node.value.args
                and _dollar_anchored(node.value.args[0])
            ):
                self._anchored.update(t.id for t in node.targets if isinstance(t, ast.Name))
        return super().check(tree)

    def visit_Call(self, node: ast.Call) -> None:
        if self._inline_match(node) or self._compiled_match(node):
            self.violation(node, _MESSAGE)
        self.generic_visit(node)

    @staticmethod
    def _inline_match(node: ast.Call) -> bool:
        return _is_re_attr(node.func, "match") and bool(node.args) and _dollar_anchored(node.args[0])

    def _compiled_match(self, node: ast.Call) -> bool:
        func = node.func
        return (
            isinstance(func, ast.Attribute)
            and func.attr == "match"
            and isinstance(func.value, ast.Name)
            and func.value.id in self._anchored
        )

"""R15: shipped code sets no permissive file mode.

The defect is a grant wider than the task needs, written once and not reviewed again. In the
package and in the plugin and vendor packages, their test trees aside, the rule judges a
``chmod``, ``fchmod`` or ``lchmod`` call whose argument ORs in a group or other bit (an ``int``
with a bit of ``0o077``, or a ``stat`` group or other constant).

``# noqa: R15`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule, in_a_test_tree, in_source


_CHMODS = frozenset({"chmod", "fchmod", "lchmod"})
_GROUP_OTHER = frozenset({"S_IRGRP", "S_IWGRP", "S_IXGRP", "S_IROTH", "S_IWOTH", "S_IXOTH", "S_IRWXG", "S_IRWXO"})
_GROUP_OTHER_BITS = 0o077


def _name_of(node: ast.expr) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _widens_group_other(mode: ast.expr) -> bool:
    if not any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr) for n in ast.walk(mode)):
        return False
    for n in ast.walk(mode):
        if isinstance(n, ast.Constant) and isinstance(n.value, int) and not isinstance(n.value, bool):
            if n.value & _GROUP_OTHER_BITS:
                return True
        elif isinstance(n, ast.expr) and _name_of(n) in _GROUP_OTHER:
            return True
    return False


class NoPermissiveDefault(BaseRule):
    id = "R15"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        shipped = in_source(filepath)
        self._in_scope = shipped and not in_a_test_tree(filepath)

    def visit_Call(self, node: ast.Call) -> None:
        if self._in_scope and _name_of(node.func) in _CHMODS and any(_widens_group_other(a) for a in node.args):
            self.violation(
                node,
                "a chmod ORs in a group or other bit; grant the owner only, or name why a wider grant is needed",
                span="line",
            )
        self.generic_visit(node)

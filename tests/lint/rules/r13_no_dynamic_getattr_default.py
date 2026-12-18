"""R13: no ``getattr`` with a computed name and a default.

The defect is a field read by a name held in a variable, with a fallback: rename the field and
the read returns the default, and nothing fails. The rule judges a call to the builtin
``getattr`` with exactly three positional arguments whose second is not a string literal. The
two-argument form raises ``AttributeError`` on a rename, so it is allowed, and a literal name
is checked by the type checker.

``# noqa: R13`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule


class NoDynamicGetattrDefault(BaseRule):
    id = "R13"

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) == 3
            and not (isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str))
        ):
            self.violation(
                node,
                "getattr with a computed name and a default hides a renamed field as the default; "
                "read the attribute, or pass a typed accessor",
                span="line",
            )
        self.generic_visit(node)

"""R07: no harness kind name is spelled in ``src/coder_eval``; the registry is the only list.

The defect is a second list of kinds, or a branch on one, that a new plugin cannot reach. A
`Literal["codex", "pi"]`, a ``kind == "claude-code"`` guard or a ``{"opencode": ...}`` table all
compile and pass every type check, and make the core know a fixed set of kinds while the SPI promises any
number.

The kind set is read from the installed ``coder_eval.harnesses`` entry points. A kind whose
config class is ``agentless`` is left out. The leading docstring of a module, a class or a
function is exempt.

``# noqa: R07`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule, in_the_package_tree
from tests.lint.violation import Violation


_DOCSTRING_OWNERS = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _kind_names() -> frozenset[str]:
    """Every registered kind that runs a model, read from the entry points.

    Raises:
        RuntimeError: nothing is registered, so the rule would pass over any source at all.
    """
    from coder_eval.harness.registry import registry

    registered = registry()
    if not registered:
        raise RuntimeError(
            "R07 needs the coder_eval.harnesses entry points installed; with none, the rule "
            "would pass vacuously over every file it reads."
        )
    return frozenset(kind for kind, harness_cls in registered.items() if not harness_cls.config_model.agentless)


class NoKindNameOutsidePlugins(BaseRule):
    id = "R07"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._in_scope = in_the_package_tree(filepath)
        self._names = _kind_names() if self._in_scope else frozenset()
        self._docstrings: set[int] = set()

    def check(self, tree: ast.AST) -> list[Violation]:
        self._docstrings = {id(node) for node in _docstring_nodes(tree)}
        return super().check(tree)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self._in_scope and node.value in self._names and id(node) not in self._docstrings:
            self.violation(
                node,
                f"{node.value!r} names a harness kind by literal. Read it from "
                "coder_eval.harness.registry, or move the branch into the kind's own plugin "
                "package, so a third-party harness reaches the same code (arch#guardrails).",
                span="line",
            )
        self.generic_visit(node)


def _docstring_nodes(tree: ast.AST) -> list[ast.Constant]:
    """Every constant that is a docstring: prose that names a kind is doing its job."""
    found: list[ast.Constant] = []
    for node in ast.walk(tree):
        if not isinstance(node, _DOCSTRING_OWNERS):
            continue
        first = node.body[0] if node.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            found.append(first.value)
    return found

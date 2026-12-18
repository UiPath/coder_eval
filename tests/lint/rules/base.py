"""The base every ``Rnn`` rule extends: an ``ast.NodeVisitor`` that collects violations.

It also holds the scope predicates the rules share (R05, R06, R10 and R15 the source trees, R07
the package trees, R12, R14 and R15 the test tree), so no two rules disagree about which tree a
file belongs to. A predicate reads the path that the runner gives, relative to the repository.
The AST readers that more than one rule calls live here too.
"""

import ast
import re
from abc import ABC
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal

from tests.lint.violation import Violation
from tools.workspace import EXTENSION_TREES


_EXTENSION = "|".join(EXTENSION_TREES)
_PLUGIN_TREE = re.compile(rf"(?:^|/)(?:{_EXTENSION})/[^/]+/(?:coder_eval_[^/]+|tests)/")
_PACKAGE_TREE = re.compile(r"(?:^|/)src/coder_eval/")
_TEST_TREE = re.compile(r"(?:^|/)tests/")


def in_a_plugin_tree(filepath: str) -> bool:
    """Whether the file is under ``<tree>/<dist>/coder_eval_*/`` or ``<tree>/<dist>/tests/``: R07's exclusion."""
    return bool(_PLUGIN_TREE.search(filepath.replace("\\", "/")))


def in_the_package_tree(filepath: str) -> bool:
    """Whether the file belongs to ``coder_eval`` itself: R07's scope.

    A ``<tree>/<dist>/coder_eval_*/`` or ``<tree>/<dist>/tests/`` path wins, because a checkout
    of this project may itself live at a path spelling ``src/coder_eval`` — the layout of the
    0.12.7 repository — and every plugin file under it would otherwise read as core.
    """
    return bool(_PACKAGE_TREE.search(filepath.replace("\\", "/"))) and not in_a_plugin_tree(filepath)


def in_source(filepath: str) -> bool:
    """A file in ``coder_eval`` or in a plugin tree (its package or its tests): where R05, R06 and R10 look."""
    return in_the_package_tree(filepath) or in_a_plugin_tree(filepath)


def in_a_test_tree(filepath: str) -> bool:
    """Whether the file sits under a ``tests/`` segment: a test helper may repeat what code may not."""
    return bool(_TEST_TREE.search(filepath.replace("\\", "/")))


def modules_outside_test_trees(roots: Sequence[Path]) -> list[Path]:
    """Every ``*.py`` under ``roots``, sorted per root, without the modules in a test tree.

    The test-tree check reads the path relative to its root, so a checkout that itself sits
    under a ``tests/`` directory is still walked.
    """
    return [
        module
        for root in roots
        for module in sorted(root.rglob("*.py"))
        if not in_a_test_tree(module.relative_to(root).as_posix())
    ]


def bindings(nodes: Iterable[ast.AST]) -> Iterator[tuple[str, ast.expr]]:
    """``(name, value)`` for each ``ast.Name`` target of an ``Assign``, or of an ``AnnAssign`` with a value, in order.

    A caller passes ``ast.walk(tree)`` for every binding of a module, or ``tree.body`` for its top
    level. A name bound twice is yielded twice; ``dict(bindings(...))`` keeps the last binding.
    """
    for node in nodes:
        if isinstance(node, ast.Assign):
            yield from ((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
            yield node.target.id, node.value


def callee(node: ast.Call) -> str | None:
    """The final name of a call's callee: ``x.run()`` and ``run()`` both answer."""
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return node.func.id if isinstance(node.func, ast.Name) else None


def imported_names(tree: ast.Module) -> dict[str, str]:
    """Each name an alias or a ``from`` import binds, mapped to the dotted name it stands for."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.asname: alias.name for alias in node.names if alias.asname}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names |= {alias.asname or alias.name: f"{node.module}.{alias.name}" for alias in node.names}
    return names


def qualified(func: ast.expr, imported: Mapping[str, str]) -> str | None:
    """The callee as a dotted name, its first name read through ``imported``: with
    ``import subprocess as sp``, ``sp.run`` answers ``subprocess.run``."""
    attributes: list[str] = []
    while isinstance(func, ast.Attribute):
        attributes.insert(0, func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        attributes.insert(0, imported.get(func.id, func.id))
    return ".".join(attributes) or None


def reads_environ(node: ast.expr) -> bool:
    """True when the expression names ``environ`` anywhere inside it."""
    return any(
        (isinstance(inner, ast.Attribute) and inner.attr == "environ")
        or (isinstance(inner, ast.Name) and inner.id == "environ")
        for inner in ast.walk(node)
    )


class BaseRule(ast.NodeVisitor, ABC):
    """One rule over one module's AST. Subclasses set ``id`` and visit the nodes they judge."""

    id: str = ""

    def __init__(self, filepath: str) -> None:
        self.filepath = filepath
        self.violations: list[Violation] = []

    def violation(self, node: ast.AST, message: str, *, span: Literal["node", "line"] = "node") -> None:
        """Record one finding.

        ``span`` decides where a ``# noqa`` may sit: ``"node"`` accepts any line the node covers,
        ``"line"`` only the line it starts on. A rule that anchors on a compound statement — a
        class, an ``except`` handler — wants ``"line"``, so a suppression written for something
        inside the body cannot silence the whole block.
        """
        self.violations.append(
            Violation(
                rule_id=self.id,
                file=self.filepath,
                line=getattr(node, "lineno", 0),
                col=getattr(node, "col_offset", 0),
                message=message,
                end_line=(getattr(node, "end_lineno", 0) or 0) if span == "node" else 0,
            )
        )

    def check(self, tree: ast.AST) -> list[Violation]:
        self.visit(tree)
        return self.violations

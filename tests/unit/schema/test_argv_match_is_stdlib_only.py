"""``argv_match`` imports the standard library and nothing else.

The environment copies this module into the environment beside every recorder shim, where
``coder_eval`` is not installed. An import of a sibling module would break every recorded CLI.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path


MODULE = Path(__file__).resolve().parents[3] / "src" / "coder_eval" / "schema" / "inputs" / "argv_match.py"


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add(".")
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def test_every_import_is_stdlib() -> None:
    roots = _imported_roots(ast.parse(MODULE.read_text(encoding="utf-8")))
    assert roots <= sys.stdlib_module_names, sorted(roots - sys.stdlib_module_names)


def test_it_never_imports_coder_eval() -> None:
    assert "coder_eval" not in _imported_roots(ast.parse(MODULE.read_text(encoding="utf-8")))


def test_it_never_imports_a_sibling_relatively() -> None:
    assert "." not in _imported_roots(ast.parse(MODULE.read_text(encoding="utf-8")))


def test_the_detector_sees_a_planted_import() -> None:
    planted = ast.parse("import re\nfrom coder_eval.schema.inputs import cli_match\nfrom . import x\n")
    assert _imported_roots(planted) == {"re", "coder_eval", "."}

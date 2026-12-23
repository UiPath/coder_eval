"""R17: a ``subprocess`` call in text mode names its encoding.

Without ``encoding=`` (or with ``encoding=None``), a ``subprocess`` call with ``text=True``,
``universal_newlines=True`` or a literal ``errors=`` decodes the child's output with the locale's
encoding: UTF-8 on a usual POSIX host, cp1252 on a default Windows install, where the same UTF-8
output then raises or garbles. The rule judges ``subprocess.run``, ``call``, ``check_call``,
``check_output`` and ``Popen`` in every file of the ladder roots, however an import spells them
(R06's `SpawnRule`). A mode that is not a literal is not judged. ruff's ``PLW1514`` covers ``open``,
``read_text`` and ``write_text``, not ``subprocess``. ``tests/`` is outside the ladder roots, so a test
that decodes non-ASCII output with the locale can still fail, on the Windows job.

``# noqa: R17`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.r06_explicit_stdin_and_env import SpawnRule


_TEXT_MODES = frozenset({"text", "universal_newlines"})


class TextSubprocessNamesEncoding(SpawnRule):
    id = "R17"

    def visit_Call(self, node: ast.Call) -> None:
        spawned = self.spawner(node)
        if spawned is not None and spawned[0] == "subprocess" and _decodes_without_encoding(node):
            self.violation(
                node,
                f"`{spawned[1]}` decodes its output with the locale's encoding, cp1252 on a default Windows "
                'install. Pass encoding="utf-8" (and errors="replace" where the output is a vendor\'s or '
                "an agent's text).",
                span="line",
            )
        self.generic_visit(node)


def _decodes_without_encoding(node: ast.Call) -> bool:
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg is not None}
    text = any(_is_constant(value, True) for arg, value in keywords.items() if arg in _TEXT_MODES) or (
        isinstance(keywords.get("errors"), ast.Constant) and not _is_constant(keywords["errors"], None)
    )
    return text and ("encoding" not in keywords or _is_constant(keywords["encoding"], None))


def _is_constant(value: ast.expr, constant: object) -> bool:
    return isinstance(value, ast.Constant) and value.value is constant

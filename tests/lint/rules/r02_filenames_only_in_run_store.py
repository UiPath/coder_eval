"""R02: a run-directory filename, a log name and an atomic write exist only in the store.

The store is ``pipeline/run_store.py`` and ``pipeline/run_layout.py``.

A name typed outside the store makes a rename a silent no-op; a write outside it escapes the
one writer's crash semantics (arch#rule-one-writer-per). In ``src/coder_eval/``, the store aside, it names:

* a string equal to a member of ``run_layout.FILENAMES``, or whose last path segment is one;
  else each ``name.log`` token in a string or an f-string part. A docstring is prose, and a
  token after ``/`` or ``.`` is a path or a dotted name, so neither is judged;
* a call that creates or replaces a file: ``.write_text`` / ``.write_bytes``, ``os.replace`` /
  ``os.rename``, ``os.open`` with ``O_CREAT``, a ``shutil`` copy or move, a writing ``open``.

A run-directory filename and a ``*.log`` name are one defect, a name typed outside the store, so
they are one rule with one exemption list and one ``noqa`` per line. ``env/`` and
``cli/telemetry.py`` are exempt from the write check. ``# noqa: R02`` names a reason
and an ADR (R11).
"""

import ast
import re

from tests.lint.rules.base import BaseRule


_SRC_PATH = re.compile(r"(?:^|[/\\])src[/\\]coder_eval[/\\]")
_STORE = re.compile(r"[/\\]pipeline[/\\]run_(store|layout)\.py$")
# reports/harbor/write.py writes a Harbor export, not a run directory (arch#harbor).
_WRITES_FREELY = (
    re.compile(r"[/\\]env[/\\][^/\\]+\.py$"),
    re.compile(r"[/\\]reports[/\\]harbor[/\\]write\.py$"),
    re.compile(r"[/\\]cli[/\\]telemetry\.py$"),
)

_PATH_WRITES = frozenset({"write_text", "write_bytes"})
_OS_WRITES = frozenset({"replace", "rename"})
_SHUTIL_WRITES = frozenset({"copy", "copy2", "copyfile", "copytree", "move"})
_WRITE_MODES = frozenset("wax+")
_LOG_TOKEN = re.compile(r"(?<![\w./-])[\w-]+\.log\b")


def _filenames() -> frozenset[str]:
    """Read the names from the module that owns them, never retyped here."""
    from coder_eval.pipeline.run_layout import FILENAMES

    return FILENAMES


class FilenamesOnlyInRunStore(BaseRule):
    id = "R02"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        normalized = filepath.replace("\\", "/")
        self._in_scope = bool(_SRC_PATH.search(normalized)) and not _STORE.search(normalized)
        self._writes_freely = any(pattern.search(normalized) for pattern in _WRITES_FREELY)
        self._names = _filenames() if self._in_scope else frozenset()
        self._prose: set[int] = set()

    def visit_Module(self, node: ast.Module) -> None:
        self._prose = {
            id(statement.value)
            for statement in ast.walk(node)
            if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
        }
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if not self._in_scope or not isinstance(node.value, str):
            return
        if self._names_a_record(node.value):
            self.violation(
                node,
                f"{node.value!r} names a run-directory file by literal. Import the constant from "
                "coder_eval.pipeline.run_layout so a rename cannot leave half the tree behind.",
                span="line",
            )
        elif id(node) not in self._prose:
            for match in _LOG_TOKEN.findall(node.value):
                self.violation(
                    node,
                    f"{match!r} names a log file by literal. Build it from a coder_eval.pipeline.run_layout "
                    "filename constant, so it names a file the store writes.",
                    span="line",
                )

    def visit_Call(self, node: ast.Call) -> None:
        if self._in_scope and not self._writes_freely and is_raw_write(node):
            self.violation(
                node,
                "a file is written outside the store (pipeline/run_store.py, run_layout.py). The store "
                "owns every write to a run directory, so every record has the same crash semantics "
                "(arch#rule-one-writer-per).",
                span="line",
            )
        self.generic_visit(node)

    def _names_a_record(self, value: str) -> bool:
        return value in self._names or ("/" in value and value.rsplit("/", 1)[-1] in self._names)


def is_raw_write(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name):
        return node.func.id == "open" and _opens_for_writing(node, position=1)
    if not isinstance(node.func, ast.Attribute):
        return False
    name = node.func.attr
    if name in _PATH_WRITES:
        return True
    if _is_module(node.func.value, "os"):
        return name in _OS_WRITES or (name == "open" and _creates(node))
    if _is_module(node.func.value, "shutil"):
        return name in _SHUTIL_WRITES
    return name == "open" and _opens_for_writing(node, position=0)


def _is_module(node: ast.expr, name: str) -> bool:
    """True for the module itself: ``os.replace``, not ``text.replace``."""
    return (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.Attribute) and node.attr == name)


def _opens_for_writing(node: ast.Call, *, position: int) -> bool:
    """True when an ``open`` call names a mode that writes: create, truncate, append or update.

    ``position`` is where the mode sits: the builtin takes the path first, a ``Path.open``
    method does not.
    """
    mode = node.args[position] if len(node.args) > position else None
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and bool(set(mode.value) & _WRITE_MODES)


def _creates(node: ast.Call) -> bool:
    """True when an ``os.open`` call passes ``O_CREAT`` among its flags."""
    return any(
        isinstance(name, ast.Attribute) and name.attr == "O_CREAT"
        for argument in node.args
        for name in ast.walk(argument)
    )

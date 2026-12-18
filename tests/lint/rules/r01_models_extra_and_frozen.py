"""R01: an input model declares ``extra="forbid"``; a record model declares ``frozen=True``.

Without ``extra="forbid"`` a misspelled YAML key (``directry:`` for ``directory:``) is dropped
in silence. Without ``frozen=True`` a record can change after it was written, so the file on disk
and the object in memory disagree and the one-writer rule (arch#rule-one-writer-per) is unobservable.

Under ``src/coder_eval/schema/inputs/`` a class that names ``BaseModel`` directly is judged.
Under ``src/coder_eval/schema/records/`` the check is an allowlist: a class with annotated fields
must descend from ``Record``, ``Part``, a non-model base or a compliant base in the same file.
Only ``model_config = ConfigDict(...)`` is read.

``# noqa: R01`` on the ``class`` line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule
from tests.lint.violation import Violation


_INPUTS_PATH = "src/coder_eval/schema/inputs/"
_RECORDS_PATH = "src/coder_eval/schema/records/"

_RECORD_ROOTS = frozenset({"Record", "Part"})

_NON_MODEL_BASES = frozenset(
    {
        "ABC",
        "Enum",
        "Exception",
        "IntEnum",
        "NamedTuple",
        "Protocol",
        "StrEnum",
        "TypedDict",
        "object",
    }
)


def _config_keywords(class_body: list[ast.stmt], keyword: str) -> list[ast.expr]:
    """The values the body's ``model_config = ConfigDict(...)`` gives ``keyword``."""
    values: list[ast.expr] = []
    for stmt in class_body:
        if not isinstance(stmt, ast.Assign):
            continue
        targets = stmt.targets
        if not (len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == "model_config"):
            continue
        call = stmt.value
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "ConfigDict":
            values += [kw.value for kw in call.keywords if kw.arg == keyword]
    return values


def _declares(class_body: list[ast.stmt], keyword: str, value: object) -> bool:
    """True when the body assigns ``model_config = ConfigDict(..., <keyword>=<value>, ...)``."""
    return any(
        isinstance(found, ast.Constant) and type(found.value) is type(value) and found.value == value
        for found in _config_keywords(class_body, keyword)
    )


def _sets(class_body: list[ast.stmt], keyword: str) -> bool:
    """True when the body's ``model_config`` gives ``keyword`` any value: it overrides its base."""
    return bool(_config_keywords(class_body, keyword))


def _base_names(node: ast.ClassDef) -> set[str]:
    """Every base written as a bare name or an attribute, by its final component."""
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def _has_annotated_fields(node: ast.ClassDef) -> bool:
    return any(isinstance(stmt, ast.AnnAssign) for stmt in node.body)


class ModelsExtraAndFrozen(BaseRule):
    id = "R01"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        normalized = filepath.replace("\\", "/")
        self._keyword, self._value, self._why = "", None, ""
        self._records_scope = False
        self._compliant_bases: set[str] = set()
        self._basemodel_names: set[str] = {"BaseModel"}
        if _INPUTS_PATH in normalized:
            self._keyword, self._value = "extra", "forbid"
            self._why = "so a misspelled YAML key is rejected instead of dropped"
        elif _RECORDS_PATH in normalized:
            self._keyword, self._value = "frozen", True
            self._why = "so a written record cannot be mutated afterwards"
            self._records_scope = True
            self._compliant_bases |= _RECORD_ROOTS

    def check(self, tree: ast.AST) -> list[Violation]:
        if not self._keyword:
            return []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "pydantic":
                self._basemodel_names |= {
                    alias.asname or alias.name for alias in node.names if alias.name == "BaseModel"
                }
            if isinstance(node, ast.ClassDef) and (
                _declares(node.body, self._keyword, self._value)
                or (_base_names(node) & self._compliant_bases and not _sets(node.body, self._keyword))
            ):
                self._compliant_bases.add(node.name)
        self.visit(tree)
        return self.violations

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if not self._is_compliant(node):
            declaration = f"{self._keyword}={self._value!r}"
            self.violation(
                node,
                f"model {node.name!r} must declare `model_config = ConfigDict({declaration})` {self._why}",
                span="line",
            )
        self.generic_visit(node)

    def _is_compliant(self, node: ast.ClassDef) -> bool:
        if _declares(node.body, self._keyword, self._value):
            return True
        bases = _base_names(node)
        if bases & self._compliant_bases:
            return True
        if bases & _NON_MODEL_BASES:
            return True
        names_base_model = bool(bases & self._basemodel_names)
        if self._records_scope:
            return not names_base_model and not (bases and _has_annotated_fields(node))
        return not names_base_model

"""The criteria that read the workspace: files, JSON documents and a classification label."""

# Each concrete criterion narrows the base ``type: str`` to its ``Literal[...]`` tag (the standard
# pydantic discriminated-union pattern), which pyright reads as a variable-invariance violation.
# pyright: reportIncompatibleVariableOverride=false

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Literal

import jmespath
import jmespath.exceptions
from pydantic import Field, model_validator

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.container_paths import host_paths, path_uses_token, require_bare_tokens
from coder_eval.schema.inputs.criteria.base import ROW_PLACEHOLDER, BaseSuccessCriterion
from coder_eval.schema.inputs.regex import require_regex


MustMatch = Annotated[bool, Field(description="If True, pattern must match; if False, pattern must NOT match")]
"""Whether a regex check passes on a match (True) or on no match (False)."""

RegexFlags = Annotated[int, Field(description="Regex flags (e.g., re.IGNORECASE=2, re.MULTILINE=8, re.DOTALL=16)")]
"""The ``re`` flags a regex check compiles its pattern with."""


def _refuse_empty_strings(type_name: str, includes: Sequence[str], excludes: Sequence[str]) -> None:
    """Refuse an empty string in ``includes``, then in ``excludes``: every file contains it.

    Raises:
        ValueError: the first list that holds ``""``, named as ``<type_name>.<field>``.
    """
    for name, strings in (("includes", includes), ("excludes", excludes)):
        if "" in strings:
            raise ValueError(f"{type_name}.{name} holds an empty string, which every file contains")


class FileExistsCriterion(BaseSuccessCriterion):
    """Check if a file exists at the specified path."""

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["file_exists"] = "file_exists"
    path: str = Field(
        description="Path to the file that must exist; a glob pattern passes when it matches at least one file"
    )


class FileContainsCriterion(BaseSuccessCriterion):
    """Check if a file contains specific strings.

    At least one of ``includes`` and ``excludes`` must carry a string; a criterion with both empty
    asserts nothing and is refused at load.
    """

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["file_contains"] = "file_contains"
    path: str = Field(description="Path to the file to check; may be a glob matching exactly one file")
    includes: list[str] = Field(description="List of strings that must be present in the file")
    excludes: list[str] | None = Field(default=None, description="List of strings that must NOT be present in the file")

    @model_validator(mode="after")
    def validate_asserts_something(self) -> FileContainsCriterion:
        """Refuse a criterion whose ``includes`` and ``excludes`` are both empty."""
        if not self.includes and not self.excludes:
            raise ValueError(
                f"criterion {self.type!r} asserts nothing: 'includes' and 'excludes' are both empty. "
                + "Name at least one string to look for or to forbid."
            )
        return self

    @model_validator(mode="after")
    def validate_no_empty_string(self) -> FileContainsCriterion:
        """Refuse an empty string in ``includes`` or ``excludes``: every file contains it."""
        _refuse_empty_strings(self.type, self.includes, self.excludes or [])
        return self


class FileMatchesRegexCriterion(BaseSuccessCriterion):
    """Check if file content matches a regex pattern."""

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["file_matches_regex"] = "file_matches_regex"
    path: str = Field(description="Path to the file to check; may be a glob matching exactly one file")
    pattern: str = Field(description="Regex pattern that must match somewhere in the file")
    must_match: MustMatch = True
    flags: RegexFlags = 0

    @model_validator(mode="after")
    def validate_pattern_compiles(self) -> FileMatchesRegexCriterion:
        """Refuse a ``pattern`` that does not compile with ``flags``."""
        require_regex(self.pattern, self.flags, "file_matches_regex.pattern")
        return self


class RegexPattern(Input):
    """A single regex pattern check within FileCheckCriterion."""

    pattern: str = Field(description="Regex pattern to match against file content")
    must_match: MustMatch = True
    flags: RegexFlags = 0

    @model_validator(mode="after")
    def validate_pattern_compiles(self) -> RegexPattern:
        """Refuse a ``pattern`` that does not compile with ``flags``."""
        require_regex(self.pattern, self.flags, "RegexPattern.pattern")
        return self


JsonOperator = Literal["equals", "not_equals", "contains", "gt", "gte", "lt", "lte", "type", "regex", "exists"]
"""The comparisons a JMESPath assertion can make; ``grading/json_check.py`` keys its comparisons by it."""

JSON_TYPES: Final[dict[str, type | tuple[type, ...]]] = {
    "string": str,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}
"""The JSON type names ``operator: type`` accepts, and the Python types each one admits."""

_ORDERING_OPERATORS: Final[tuple[JsonOperator, ...]] = ("gt", "gte", "lt", "lte")

_MIN_CONTAINS_LITERAL_LEN = 8


class JMESPathAssertion(Input):
    """A single JMESPath assertion within JsonCheckCriterion."""

    expression: str = Field(description="JMESPath expression to evaluate against the parsed JSON")
    operator: JsonOperator = Field(default="equals", description="Comparison operator (default: 'equals')")
    expected: Any = Field(
        default=None,
        description=(
            "Expected value. Not required when operator is 'exists'. For 'type': one of string, number, boolean, "
            + "array, object, null. For 'gt', 'gte', 'lt' and 'lte': a number or a string, never null, a boolean, "
            + "a list, an object, NaN or infinity. For 'regex': a pattern string. A boolean never equals, "
            + "contains or orders as a number, at any depth (`true` is not `1`); `1` equals `1.0`."
        ),
    )

    @model_validator(mode="after")
    def validate_expected_for_operator(self) -> JMESPathAssertion:
        """Enforce that 'expected' is provided for operators that require it.

        Uses model_fields_set to distinguish 'expected' not provided from
        explicitly set to None (valid JSON null).
        """
        expected_provided = "expected" in self.model_fields_set
        if self.operator != "exists" and not expected_provided:
            raise ValueError(f"'expected' is required when operator is '{self.operator}'")
        return self

    @model_validator(mode="after")
    def validate_expression_and_regex_compile(self) -> JMESPathAssertion:
        """Refuse an ``expression`` that JMESPath cannot parse, and a ``regex`` ``expected`` that does
        not compile or is not a string. A dataset task validates before ``${row.x}`` is filled in, so
        an expression that holds one is compiled after the substitution, when the row re-validates."""
        try:
            if ROW_PLACEHOLDER not in self.expression:
                jmespath.compile(self.expression)
        except (jmespath.exceptions.ParseError, jmespath.exceptions.LexerError) as exc:
            raise ValueError(f"json_check.assertions[].expression {self.expression!r} is not JMESPath: {exc}") from exc
        if self.operator == "regex":
            if not isinstance(self.expected, str):
                raise ValueError("json_check.assertions[].expected must be a string when operator is 'regex'")
            require_regex(self.expected, 0, "json_check.assertions[].expected")
        return self

    @model_validator(mode="after")
    def validate_expected_compares(self) -> JMESPathAssertion:
        """Refuse an ``expected`` its operator can never compare: a ``type`` that is not a JSON type
        name, or an ordering bound that is null, a boolean, a list, an object, NaN or infinite. A ``${row.x}`` type
        is checked after the fill, when the row re-validates."""
        expected = self.expected
        if self.operator == "type" and not (
            isinstance(expected, str) and (expected in JSON_TYPES or ROW_PLACEHOLDER in expected)
        ):
            raise ValueError(
                f"json_check.assertions[].expected must be one of {list(JSON_TYPES)} when operator is 'type'; "
                + f"got {expected!r}"
            )
        if self.operator in _ORDERING_OPERATORS and (
            isinstance(expected, bool)
            or not isinstance(expected, int | float | str)
            or (isinstance(expected, float) and not math.isfinite(expected))
        ):
            raise ValueError(
                f"json_check.assertions[].expected: operator {self.operator!r} cannot order against {expected!r}; "
                + "use a number or a string"
            )
        return self

    @model_validator(mode="after")
    def reject_brittle_substring_contains(self) -> JMESPathAssertion:
        """Reject `operator: contains` with a literal `expected` shorter than 8 stripped characters.

        A short `contains` substring against an agent-paraphrased JSON value
        flakes when the agent's wording shifts (e.g. `"scalat"` chosen as
        a fragment of "escalation" misses when the agent writes "review"
        instead). Whitespace-only literals (e.g. `"        "`) are equally
        brittle — they match almost any non-empty string — so length is
        measured after `.strip()`.

        Scope is deliberately narrow:
        - `regex` and `equals` are not validated: those operators are explicit
          author signals that brittle short matching is intentional (e.g. an
          anchored regex or a canonical machine name).
        - Non-string `expected` (numeric, list) is not validated: `contains`
          against a list is exact element equality, not substring matching.
        """
        if (
            self.operator == "contains"
            and isinstance(self.expected, str)
            and len(self.expected.strip()) < _MIN_CONTAINS_LITERAL_LEN
        ):
            raise ValueError(
                f"Brittle 'contains' assertion: expected literal {self.expected!r}"
                + f" has {len(self.expected.strip())} non-whitespace characters; short"
                + " substrings of paraphrased JSON values flake when agent wording varies."
                + " Use operator='regex' with an anchored pattern, or"
                + " operator='equals' with a canonical machine name."
            )
        return self


class JsonCheckCriterion(BaseSuccessCriterion):
    """Validate a JSON file: existence, parseability, schema conformance, and JMESPath assertions.

    Fractional scoring. File missing or invalid JSON -> 0.0.
    Only active categories (schema, assertions) contribute to the average.
    """

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["json_check"] = "json_check"
    path: str = Field(
        description="Path to the JSON file (relative to sandbox root); may be a glob matching exactly one file"
    )
    json_schema: str | None = Field(
        default=None,
        description=(
            "Path to a JSON Schema file. `$REFERENCE_DIR/...` reads it from the task's reference, "
            + "out of the agent's reach under docker (a local-driver agent can write the reference); "
            + "any other path is relative to the sandbox root and the agent can rewrite it (plan warns). "
            + "A sandbox path may be a glob matching exactly one file"
        ),
    )
    assertions: list[JMESPathAssertion] = Field(
        default_factory=list, description="JMESPath assertions to evaluate against the parsed JSON"
    )

    @model_validator(mode="after")
    def validate_bare_tokens(self) -> JsonCheckCriterion:
        """Refuse a ``json_schema`` that spells ``${REFERENCE_DIR}``."""
        if self.json_schema is not None:
            require_bare_tokens(self.json_schema, "json_check.json_schema")
        return self

    def token_fields(self, token: str) -> tuple[str, ...]:
        return ("json_schema",) if self.json_schema is not None and path_uses_token(self.json_schema, token) else ()

    def host_files(self, reference_dir: Path | None) -> tuple[Path, ...]:
        return host_paths([self.json_schema] if self.json_schema is not None else [], reference_dir)


class FileCheckCriterion(BaseSuccessCriterion):
    """Unified file check: existence + string includes/excludes + regex patterns.

    Existence is implicit — if the file doesn't exist, all checks fail (score 0.0).
    All other fields are optional: if none are specified, this is a pure existence check.

    Scoring: fractional, computed as the average of active sub-check scores
    (includes score, excludes score, and patterns score). Only categories with
    non-empty lists contribute to the average, preventing score inflation.

    Example YAML:
        success_criteria:
          - type: "file_check"
            path: "main.py"
            includes: ["from uipath import UiPath"]
            excludes: ["import os"]
            patterns:
              - pattern: "def main\\(.*\\):"
                must_match: true
            description: "main.py exists with correct imports and structure"
    """

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["file_check"] = "file_check"
    path: str = Field(
        description="Path to the file to check (relative to sandbox root); may be a glob matching exactly one file"
    )
    includes: list[str] = Field(default_factory=list, description="Strings that must be present in the file")
    excludes: list[str] = Field(default_factory=list, description="Strings that must NOT be present in the file")
    patterns: list[RegexPattern] = Field(
        default_factory=list, description="Regex patterns to check against file content"
    )

    @model_validator(mode="after")
    def validate_no_empty_string(self) -> FileCheckCriterion:
        """Refuse an empty string in ``includes`` or ``excludes``: every file contains it."""
        _refuse_empty_strings(self.type, self.includes, self.excludes)
        return self


def canonicalize(value: str, allowed: list[str], *, case_sensitive: bool) -> str:
    """Map a raw string to its canonical spelling in ``allowed``, or return it unchanged."""
    value = value.strip()
    if case_sensitive:
        return value
    lower_map = {label.lower(): label for label in allowed}
    return lower_map.get(value.lower(), value)


SENTINEL_NONE = "(none)"
"""The observed label when the file is missing or empty."""

SENTINEL_OTHER = "(other)"
"""The observed label when the content canonicalises to nothing in ``allowed_labels``, or when the
path matches several files."""


class ClassificationMatchCriterion(BaseSuccessCriterion):
    """Match a single label written by the agent to a file against ground truth.

    Reads the file, normalizes the content (strip + optional lowercase), and
    compares it to ``expected_label``. The observed label is the canonical form
    from ``allowed_labels`` when it matches; otherwise ``'(none)'`` when the
    file is missing / empty and ``'(other)'`` when the content is not in the
    allowed set. Both are recorded as sentinels so the suite rollup can show
    them as real failure classes in the confusion matrix.

    The checker returns a ``CriterionResult`` whose ``detail`` is a
    ``ClassificationDetail`` (observed and expected labels), which the
    suite aggregator reads to compute P/R/F1 per class and a confusion matrix.

    Example YAML:

        success_criteria:
          - type: "classification_match"
            path: "result.txt"
            expected_label: "positive"
            allowed_labels: [positive, negative]
            description: "Sentiment label matches ground truth"
    """

    supports_post_failure_evaluation: ClassVar[bool] = True
    type: Literal["classification_match"] = "classification_match"
    path: str = Field(
        description=(
            "Path to the file (relative to sandbox) containing the agent's predicted label; "
            "may be a glob matching exactly one file"
        )
    )
    expected_label: str = Field(description="Ground-truth label for this row")
    allowed_labels: list[str] = Field(
        min_length=1,
        description="Canonical label set. File content not in this set is treated as '(other)'.",
    )
    case_sensitive: bool = Field(
        default=False,
        description="When False (default), matching is case-insensitive and labels are canonicalised.",
    )

    @model_validator(mode="after")
    def refuse_a_sentinel_label(self) -> ClassificationMatchCriterion:
        """Refuse ``(none)`` or ``(other)`` as the expected label or an allowed one, in any spelling the
        checker would canonicalise to it (surrounding whitespace, any case)."""
        for label in (self.expected_label, *self.allowed_labels):
            if label.strip().lower() in (SENTINEL_NONE, SENTINEL_OTHER):
                raise ValueError(
                    f"classification_match label {label!r} is a sentinel the checker writes for a missing "
                    + "or unknown answer; use another label"
                )
        return self

    @model_validator(mode="after")
    def refuse_a_label_outside_the_set(self) -> ClassificationMatchCriterion:
        """Refuse an ``expected_label`` that does not canonicalise into ``allowed_labels``: no answer can
        match it. A label that holds ``${row.x}`` is checked after the fill, when the row re-validates."""
        if any(ROW_PLACEHOLDER in label for label in (self.expected_label, *self.allowed_labels)):
            return self
        if canonicalize(self.expected_label, self.allowed_labels, case_sensitive=self.case_sensitive) not in (
            self.allowed_labels
        ):
            raise ValueError(
                f"classification_match expected_label {self.expected_label!r} is not in allowed_labels "
                + f"{self.allowed_labels} (case_sensitive={self.case_sensitive}), so no answer can match it"
            )
        return self

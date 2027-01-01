"""``json_check``: a workspace file parsed as JSON, checked against a JSON Schema and JMESPath assertions.

`load_host_schema` is the one loader of a task file's JSON Schema, for plan and grade.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import jmespath
import jsonschema
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource, Unresolvable

from coder_eval.grading.checkers import CheckerMisuseError, Evidence, result, scored_zero
from coder_eval.grading.files import missing_file, read_or_none, resolved_label, scored_details, with_resolved
from coder_eval.schema.inputs.container_paths import REFERENCE_DIR_TOKEN, path_uses_token, resolve_host_path
from coder_eval.schema.inputs.criteria import JMESPathAssertion, JsonCheckCriterion
from coder_eval.schema.inputs.criteria.files import JSON_TYPES, JsonOperator
from coder_eval.schema.records.grade import CriterionResult


def _json_equals(a: Any, b: Any) -> bool:
    """JSON equality, at any depth: a boolean equals only a boolean, and ``1`` equals ``1.0``.

    Python's ``True == 1`` would let ``{"enabled": 1}`` pass ``expected: true``.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equals(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equals(a[k], b[k]) for k in a)
    return a == b


def _json_contains(actual: Any, expected: Any) -> bool:
    """A list holds an item that `_json_equals` ``expected``; any other value keeps Python's ``in``."""
    if isinstance(actual, list):
        return any(_json_equals(item, expected) for item in actual)
    return expected in actual


def _json_ordered(compare: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    """``compare``, which fails when either side is a boolean."""
    return lambda actual, expected: (
        not isinstance(actual, bool) and not isinstance(expected, bool) and compare(actual, expected)
    )


def _refuse_constant(token: str) -> Any:
    """Refuse the tokens that `json.loads` reads and JSON does not have; ``NaN < minimum`` is false."""
    raise ValueError(f"{token} is not a JSON value")


_OPERATORS: dict[JsonOperator, Callable[[Any, Any], bool]] = {
    "equals": _json_equals,
    "not_equals": lambda actual, expected: not _json_equals(actual, expected),
    "contains": _json_contains,
    "gt": _json_ordered(lambda actual, expected: actual > expected),
    "gte": _json_ordered(lambda actual, expected: actual >= expected),
    "lt": _json_ordered(lambda actual, expected: actual < expected),
    "lte": _json_ordered(lambda actual, expected: actual <= expected),
    "type": lambda actual, expected: (
        expected in JSON_TYPES
        and (
            (isinstance(actual, bool) and expected == "boolean")
            or (not isinstance(actual, bool) and isinstance(actual, JSON_TYPES[expected]))
        )
    ),
    "regex": lambda actual, expected: bool(re.search(expected, actual)),
    "exists": lambda actual, _: actual is not None,
}


class JsonCheck:
    """``json_check``: parses, then averages the schema and assertion categories that are set."""

    async def check(self, criterion: JsonCheckCriterion, ev: Evidence) -> CriterionResult:
        content, reason = await read_or_none(ev.workspace, criterion.path, missing=missing_file(criterion.path))
        if content is None:
            return scored_zero(criterion, error=reason)

        try:
            data = json.loads(content, parse_constant=_refuse_constant)
        except (ValueError, RecursionError) as exc:
            return scored_zero(criterion, error=f"Invalid JSON in '{criterion.path}': {exc}")

        has_schema = criterion.json_schema is not None
        has_assertions = len(criterion.assertions) > 0
        resolved = await resolved_label(ev.workspace, criterion.path)

        if not has_schema and not has_assertions:
            return result(criterion, score=1.0, details=with_resolved(f"'{criterion.path}' is valid JSON", resolved))

        scores: list[float] = []
        details_parts: list[str] = []

        if criterion.json_schema is not None:
            schema_score, schema_detail = await _check_schema(criterion.json_schema, data, ev)
            scores.append(schema_score)
            details_parts.append(schema_detail)
            if schema_score == 0.0 and has_assertions:
                details_parts.append("Assertions: skipped (schema failed)")
                return result(criterion, score=0.0, details=scored_details(resolved, details_parts, 0.0))

        if has_assertions:
            assertions_score, assertions_detail = _check_assertions(criterion.assertions, data)
            scores.append(assertions_score)
            details_parts.append(assertions_detail)

        score = sum(scores) / len(scores)
        return result(criterion, score=score, details=scored_details(resolved, details_parts, score))


async def _check_schema(schema_path: str, data: Any, ev: Evidence) -> tuple[float, str]:
    """Validate the parsed document against its JSON Schema.

    A ``$REFERENCE_DIR`` schema is read on the host and escalates when it will not load
    (:func:`_host_schema_verdict`); any other path is read from the workspace, where a missing or
    bad schema is a scored 0.0.
    """
    _require_reference(schema_path, ev)
    host = resolve_host_path(schema_path, ev.reference_dir)
    if host is not None:
        return await _host_schema_verdict(schema_path, host, data)
    content, reason = await read_or_none(ev.workspace, schema_path, missing=f"Schema file '{schema_path}' not found")
    if content is None:
        return 0.0, reason
    try:
        schema = json.loads(content)
    except (ValueError, RecursionError) as exc:
        return 0.0, f"Invalid JSON in schema file '{schema_path}': {exc}"
    try:
        return _schema_verdict(data, schema)
    except jsonschema.SchemaError as exc:
        return 0.0, f"Schema: malformed schema — {exc.message}"
    except Unresolvable as exc:
        return 0.0, f"Schema: a $ref that does not resolve — {exc}"


def _refuse_retrieval(uri: str) -> Resource:
    raise NoSuchResource(ref=uri)


_SCHEMA_ONLY = Registry(retrieve=_refuse_retrieval)


def _validate_against(data: Any, schema: Any) -> None:
    """``jsonschema.validate`` that fetches nothing: a ``$ref`` resolves inside ``schema`` or not at all.

    A workspace schema is the agent's text, so a remote or ``file:`` ``$ref`` would make the grader
    host send a request or read a host file.

    Raises:
        jsonschema.SchemaError: ``schema`` is not a valid JSON Schema.
        jsonschema.ValidationError: ``data`` does not match; the best match of its errors.
        Unresolvable: a ``$ref`` names anything outside ``schema``.
    """
    validator = validator_for(schema)
    validator.check_schema(schema)
    error = best_match(validator(schema, registry=_SCHEMA_ONLY).iter_errors(data))
    if error is not None:
        raise error


def _schema_verdict(data: Any, schema: Any) -> tuple[float, str]:
    """``(1.0, "Schema: valid")``, or ``(0.0, "Schema: …")`` when ``data`` does not match.

    ``data`` that nests deeper than the validator can recurse, or a workspace ``schema`` that nests
    or refers to itself that deep, is a 0.0, not an error. `load_host_schema` refuses a host schema
    that does this.

    Raises:
        jsonschema.SchemaError: ``schema`` is not a valid JSON Schema.
        Unresolvable: a ``$ref`` names anything outside ``schema``.
    """
    try:
        _validate_against(data, schema)
    except jsonschema.ValidationError as exc:
        return 0.0, f"Schema: invalid — {exc.message}"
    except RecursionError:
        return 0.0, "Schema: the data or the schema nests too deep to check"
    return 1.0, "Schema: valid"


def _require_reference(schema_path: str, ev: Evidence) -> None:
    """Refuse a ``$REFERENCE_DIR`` path when the plan has no reference, before it resolves to a bare relative path.

    Raises:
        CheckerMisuseError: ``schema_path`` names ``$REFERENCE_DIR`` and this plan has no reference directory.
    """
    if ev.reference_dir is None and path_uses_token(schema_path, REFERENCE_DIR_TOKEN):
        raise CheckerMisuseError(
            f"json_check schema {schema_path!r} names {REFERENCE_DIR_TOKEN}, but the reference directory is "
            + "unknown for this plan"
        )


async def _host_schema_verdict(schema_path: str, host: Path, data: Any) -> tuple[float, str]:
    """The document checked against the JSON Schema a task file holds.

    Raises:
        CheckerMisuseError: the file does not load (`load_host_schema`), or has a ``$ref`` that
            does not resolve. The task author wrote it, so none of these is a verdict about the agent.
    """
    try:
        schema = await asyncio.to_thread(load_host_schema, schema_path, host)
    except HostSchemaError as exc:
        raise CheckerMisuseError(str(exc)) from exc
    try:
        return _schema_verdict(data, schema)
    except Unresolvable as exc:
        raise CheckerMisuseError(
            f"json_check schema {schema_path!r} at {host} has a $ref that does not resolve: {exc}"
        ) from exc


class HostSchemaError(ValueError):
    """A ``$REFERENCE_DIR`` JSON Schema that will not load; the message says why."""


def load_host_schema(written: str, host: Path) -> dict[str, Any] | bool:
    """The JSON Schema at ``host``, which the task wrote as ``written``: read, parsed and checked.

    Plan and grade both load a task file's schema through it. A trial check of ``null`` against it
    follows each ``$ref`` inside the schema and fetches nothing; a ``$ref`` that does not resolve is
    left to the grade.

    Raises:
        HostSchemaError: the file is unreadable, not JSON, or not a valid JSON Schema, or it nests
            or refers to itself too deep to check.
    """
    try:
        schema = json.loads(host.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise HostSchemaError(f"json_check schema {written!r} is not readable at {host}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise HostSchemaError(f"json_check schema {written!r} at {host} is not JSON: {exc}") from exc
    if isinstance(schema, bool):
        return schema
    invalid = f"json_check schema {written!r} at {host} is not a valid JSON Schema"
    if not isinstance(schema, dict):
        raise HostSchemaError(f"{invalid}: {schema!r} is not an object or a boolean")
    try:
        with contextlib.suppress(jsonschema.ValidationError, Unresolvable):
            _validate_against(None, schema)
    except jsonschema.SchemaError as exc:
        raise HostSchemaError(f"{invalid}: {exc.message}") from exc
    except RecursionError as exc:
        raise HostSchemaError(f"{invalid}: it nests or refers to itself too deep to check") from exc
    return cast("dict[str, Any]", schema)


def _check_assertions(assertions: list[JMESPathAssertion], data: Any) -> tuple[float, str]:
    """The fraction of JMESPath assertions that hold, and why the others did not."""
    passed = 0
    failed_details: list[str] = []
    for assertion in assertions:
        try:
            actual = jmespath.search(assertion.expression, data)
            if _OPERATORS[assertion.operator](actual, assertion.expected):
                passed += 1
            else:
                failed_details.append(
                    f"'{assertion.expression}' {assertion.operator}: "
                    + f"expected {assertion.expected!r}, got {actual!r}"
                )
        except Exception as exc:  # noqa: BLE001 — one bad expression fails its own assertion, not the check
            failed_details.append(f"'{assertion.expression}': error — {exc}")
    score = passed / len(assertions)
    detail = f"Assertions: {passed}/{len(assertions)} passed"
    if failed_details:
        detail += f" ({'; '.join(failed_details)})"
    return score, detail

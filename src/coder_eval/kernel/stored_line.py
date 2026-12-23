"""The total readers a plugin decoder parses one stored line with, and the fresh-input rule, defined once.

Each answers ``None`` or an empty object where the line carries a value it cannot read, rather
than raising on it: ``json.loads`` reads a bare ``NaN`` and ``Infinity``, and a decoder is pure
(R10), so one malformed value costs one value rather than the decode of the whole stream. A line
nested too deep for ``json.loads`` is not JSON.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any, Literal

from coder_eval.schema.records.extension import ObservationStatus


def token_count(value: Any, *, absent: Literal[0] | None) -> int | None:
    """One reported token count: ``absent`` for ``None``, and ``None`` for anything no bucket can hold.

    A ``bool``, a value that is not a number, a non-finite or fractional float and a negative
    number are unmeasured (R04). ``absent`` is the decoder's own reading of an omitted bucket.
    """
    if value is None:
        return absent
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        return None
    return int(value) if value >= 0 else None


def usd_amount(value: Any) -> float | None:
    """One reported price in USD, or ``None`` for anything no price can be.

    A ``bool``, a value that is not a number, a number that is not finite as a float and a
    negative number are unmeasured (R04).
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        amount = float(value)
    except OverflowError:
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def fresh_input(total: int | None, *cache: int | None) -> int | None:
    """The fresh slice of an input count that holds the cache: ``total`` less each ``cache`` bucket.

    ``None`` when ``total`` or a bucket is unmeasured, and when the buckets exceed ``total``: a
    negative difference means that the source changed what it counts, so it is never clipped to
    ``0`` (R04). Pass each bucket that the source counts inside ``total``, and no other.
    """
    if total is None:
        return None
    fresh = total
    for bucket in cache:
        if bucket is None:
            return None
        fresh -= bucket
    return fresh if fresh >= 0 else None


def json_object(text: str) -> dict[str, Any] | None:
    """One stored line as an object, or ``None`` when it is not JSON or is not an object."""
    parsed = json_value(text)
    return parsed if isinstance(parsed, dict) else None


def as_object(value: Any) -> dict[str, Any]:
    """One nested object with ``str`` keys, or an empty one where the line carried something else."""
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def json_value(text: str) -> Any:
    """Any JSON value one stored line holds, or ``None`` when it is not JSON or nests past the parser's depth."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def text_field(node: Mapping[str, Any], key: str) -> str:
    """``node[key]`` when it is a string, else ``""``."""
    value = node.get(key)
    return value if isinstance(value, str) else ""


def renamed_args(values: Mapping[str, Any], rename: Mapping[str, str]) -> dict[str, Any]:
    """A call's arguments with each key ``rename`` lists under its canonical name, order kept."""
    return {rename.get(key, key): value for key, value in values.items()}


def permission_status(failed: bool, text: str, words: tuple[str, ...]) -> ObservationStatus:
    """How a tool call ended: ``permission_denied`` when it failed and ``text`` names one of ``words``.

    The match ignores case on both sides. Each harness passes its own ``words``.
    """
    if not failed:
        return "success"
    lowered = text.lower()
    return "permission_denied" if any(word.lower() in lowered for word in words) else "error"


def refusal_status(failed: bool, text: str, refusal: re.Pattern[str]) -> ObservationStatus:
    """How a tool call ended, for a CLI whose refusals have a fixed text: ``permission_denied`` when
    it failed and ``refusal`` matches the start of ``text`` with the outer white space removed.

    Anchor ``refusal`` with ``\\Z`` when the whole text must match.
    """
    if not failed:
        return "success"
    return "permission_denied" if refusal.match(text.strip()) else "error"

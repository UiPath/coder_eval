"""The tool-execution union replayed from the corpus that owns its numbers.

``fixtures/timing_union_cases.json`` is the shared replay corpus: neither this
implementation nor any consumer owns the answers, the file does. The three arrays cover the
clipped union (``busy_ms``), the derived extent (``union_ms``) and the policy that a call the
harness timed but never bounded contributes nothing (``bounded_spans``).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from coder_eval.kernel.timing import bounded_spans, busy_ms, union_ms
from tests.unit.kernel.conftest import at


_FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "timing_union_cases.json"

_CORPUS = json.loads(_FIXTURE.read_text(encoding="utf-8"))
_CASES = _CORPUS["cases"]
_UNION_CASES = _CORPUS["union_cases"]
_UNBOUNDED_CASES = _CORPUS["unbounded_cases"]


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_busy_ms_matches_the_shared_corpus(case: dict[str, Any]) -> None:
    lo, hi = case["window"]
    spans = [(at(s), at(e)) for s, e in case["spans"]]
    assert busy_ms(spans, at(lo), at(hi)) == pytest.approx(case["expected_ms"])


@pytest.mark.parametrize("case", _UNION_CASES, ids=[c["name"] for c in _UNION_CASES])
def test_union_ms_matches_the_shared_corpus(case: dict[str, Any]) -> None:
    """The same union, with the extent derived rather than handed in.

    That derivation is the only part of the union rule the ``cases`` array cannot reach.
    """
    spans = [(at(s), at(e)) for s, e in case["spans"]]
    assert union_ms(spans) == pytest.approx(case["expected_ms"])


@pytest.mark.parametrize("case", _UNBOUNDED_CASES, ids=[c["name"] for c in _UNBOUNDED_CASES])
def test_an_unbounded_call_contributes_nothing_to_the_union(case: dict[str, Any]) -> None:
    """The policy half, replayed through the production selector.

    ``union_ms`` alone cannot pin this: by the time a span list reaches it the unbounded calls
    are already gone. The decision lives one layer up, in ``bounded_spans``.
    """
    pairs: list[tuple[datetime | None, datetime | None]] = [(at(s), at(e)) for s, e in case["spans"]]
    # Timed, never bounded: the shape a CLI that reports only a duration records.
    pairs += [(None, None) for _ in case["unbounded_ms"]]
    assert union_ms(bounded_spans(pairs)) == pytest.approx(case["expected_ms"])

"""The static-analysis scorers (arch#values-reference-and-judge).

A short file scores the 0.12.7 value. Up to `EXACT_SIMILARITY_LIMIT` elements the scorers count
every element, where 0.12.7 applied difflib's autojunk from 200 elements, so a longer file scores
differently from 0.12.7.
"""

from __future__ import annotations

import ast
import tokenize
from collections.abc import Callable
from difflib import SequenceMatcher
from io import BytesIO

import pytest

from coder_eval.grading import scoring
from coder_eval.grading.scoring import (
    SequenceRatio,
    score_ast_similarity,
    score_token_similarity,
)


BODY_SHAPES = (
    "    x = a + {i}\n    return x\n",
    "    if a > {i}:\n        return [a, b]\n    return None\n",
    "    for item in range({i}):\n        a = a * item\n    return a\n",
    '    return {{"k": a, "v": b + {i}}}\n',
    "    while a < {i}:\n        a += b\n    print(a, b)\n    return a\n",
)
LONG_SOURCE = "".join(f"def f{i}(a, b):\n" + BODY_SHAPES[i * i % 5].format(i=i) + "\n" for i in range(20))
LONG_AGENT = ast.unparse(ast.Module(body=ast.parse(LONG_SOURCE).body[::-1], type_ignores=[]))
Scorer = Callable[[str, str], SequenceRatio]


def _node_types(source: str) -> list[str]:
    return [type(node).__name__ for node in ast.walk(ast.parse(source))]


def _token_types(source: str) -> list[str]:
    return [tokenize.tok_name[tok.type] for tok in tokenize.tokenize(BytesIO(source.encode()).readline)]


SCORERS = pytest.mark.parametrize(
    ("scorer", "elements"),
    [(score_ast_similarity, _node_types), (score_token_similarity, _token_types)],
    ids=["ast", "token"],
)


def _ratios(elements: Callable[[str], list[str]]) -> tuple[float, float]:
    agent, reference = elements(LONG_AGENT), elements(LONG_SOURCE)
    assert len(reference) >= 200
    exact = SequenceMatcher(None, agent, reference, autojunk=False).ratio()
    heuristic = SequenceMatcher(None, agent, reference).ratio()
    assert exact != heuristic
    return exact, heuristic


class TestAutojunk:
    @SCORERS
    def test_a_long_reference_under_the_limit_counts_every_element(
        self, scorer: Scorer, elements: Callable[[str], list[str]]
    ) -> None:
        exact, _ = _ratios(elements)
        scored = scorer(LONG_AGENT, LONG_SOURCE)
        assert (scored.value, scored.autojunk) == (exact, False)

    @SCORERS
    def test_a_sequence_over_the_limit_is_scored_with_autojunk(
        self, scorer: Scorer, elements: Callable[[str], list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, heuristic = _ratios(elements)
        monkeypatch.setattr(scoring, "EXACT_SIMILARITY_LIMIT", 100)
        scored = scorer(LONG_AGENT, LONG_SOURCE)
        assert (scored.value, scored.autojunk) == (heuristic, True)

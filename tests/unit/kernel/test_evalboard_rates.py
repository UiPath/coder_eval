"""The Evalboard's rate table holds each rate of the built-in card, or the card's row is in a list here."""

from __future__ import annotations

import re
from pathlib import Path

from coder_eval.kernel.pricing import builtin_rates


TABLE = Path(__file__).resolve().parents[3] / "evalboard" / "lib" / "pricing.generated.ts"
ROW = re.compile(
    r'"([^"]+)": \{ inputPerMTok: ([\d.]+), outputPerMTok: ([\d.]+), '
    r"cacheWritePerMTok: ([\d.]+), cacheReadPerMTok: ([\d.]+) \}"
)

NOT_ON_THE_BOARD = {"gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.4-pro", "gpt-5.5-pro"}
"""Priced for the `max_usd` check only: no harness runs them on the board."""


def _board() -> dict[str, tuple[float, ...]]:
    return {model: tuple(map(float, rates)) for model, *rates in ROW.findall(TABLE.read_text(encoding="utf-8"))}


def test_each_built_in_rate_is_on_the_board() -> None:
    expected = {
        model: (rate.input_per_mtok, rate.output_per_mtok, rate.cache_write_per_mtok, rate.cache_read_per_mtok)
        for model, rate in builtin_rates().items()
        if not rate.per_request_billing and model not in NOT_ON_THE_BOARD
    }
    board = _board()
    assert {model: board.get(model) for model in expected} == expected


def test_a_model_billed_per_request_or_left_out_has_no_rate_on_the_board() -> None:
    per_request = {model for model, rate in builtin_rates().items() if rate.per_request_billing}
    assert not (per_request | NOT_ON_THE_BOARD) & _board().keys()

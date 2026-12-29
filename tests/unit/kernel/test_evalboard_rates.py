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

BOARD_ONLY = {
    "glm-5-3-flash",
    "grok-4.7",
    "jev-1.13.0",
    "jev-latest",
    "kimi-k2-7-code",
    "virtuoso-1-5",
    "virtuoso-2-0",
}
"""On the board with no built-in rate, under any spelling: nothing here checks their rates."""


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


def test_a_hyphen_spelling_of_a_card_model_has_the_rates_of_the_card() -> None:
    board, card = _board(), builtin_rates()
    spelled = {model.replace(".", "-"): model for model in card if "." in model}
    twins = {twin: model for twin, model in spelled.items() if twin in board and twin not in card}
    assert twins
    assert {twin: board[twin] for twin in twins} == {twin: board.get(model) for twin, model in twins.items()}
    assert board.keys() - card.keys() - twins.keys() == BOARD_ONLY


def test_a_model_billed_per_request_or_left_out_has_no_rate_on_the_board() -> None:
    per_request = {model for model, rate in builtin_rates().items() if rate.per_request_billing}
    assert not (per_request | NOT_ON_THE_BOARD) & _board().keys()

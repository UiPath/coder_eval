"""``kernel/attempt_state.py``: the roll-up's residual note and the model a generation is booked under."""

from __future__ import annotations

import pytest

from coder_eval.kernel.attempt_state import (
    BILLED_NOTE,
    RESIDUAL_NOTE,
    ModelTrail,
    OpenAttempt,
    generation_model,
    sum_residuals,
)
from coder_eval.schema.records.common import Reconciliation, Usage
from tests.unit.kernel.conftest import BASE


_MAIN = "gpt-5.4"
_SUB = "gpt-5.4-mini"


class TestTheRollUpsNote:
    """A replicate's residual is labelled by its own signs, not by the first turn's."""

    def test_a_roll_up_that_nets_negative_takes_the_over_reported_note(self) -> None:
        parts = [
            Reconciliation(uncached_input=5, output=0, cache_creation=0, cache_read=0, note=BILLED_NOTE),
            Reconciliation(uncached_input=-50, output=0, cache_creation=0, cache_read=0, note=RESIDUAL_NOTE),
        ]
        rolled = sum_residuals(parts)
        assert rolled is not None
        assert rolled.uncached_input == -45
        assert "over-reports" in rolled.note

    def test_a_roll_up_that_stays_positive_keeps_the_billed_note(self) -> None:
        parts = [
            Reconciliation(uncached_input=5, output=0, cache_creation=0, cache_read=0, note=BILLED_NOTE),
            Reconciliation(uncached_input=50, output=0, cache_creation=0, cache_read=0, note=BILLED_NOTE),
        ]
        rolled = sum_residuals(parts)
        assert rolled is not None
        assert "billed but never surfaced" in rolled.note

    def test_nothing_to_roll_up_books_nothing(self) -> None:
        assert sum_residuals([None, None]) is None


class TestGenerationModel:
    """``generation_model`` is the expression the reducer used inline for ``Step.model_name``."""

    @pytest.mark.parametrize("model", ["own-model", None])
    @pytest.mark.parametrize("thread", [None, "t1"])
    def test_it_is_the_old_inline_expression(self, model: str | None, thread: str | None) -> None:
        trail = ModelTrail(start="start-model", last="last-model")
        requested = "requested-model"
        old = model or (trail.last if thread is None else None) or requested
        assert generation_model(model, thread, trail, requested) == old

    def test_a_sub_agent_without_a_model_skips_the_main_trail(self) -> None:
        assert generation_model(None, "t1", ModelTrail(last="main"), "requested") == "requested"

    def test_deltas_are_summed_by_the_model_each_step_names(self) -> None:
        current = OpenAttempt(turn=1, attempt=1, started_at=BASE)
        current.add_delta(_MAIN, Usage(uncached_input=1, output=1))
        current.add_delta(_SUB, Usage(output=2))
        current.add_delta(_MAIN, Usage(uncached_input=3, output=1))
        assert current.deltas_by_model == {
            _MAIN: Usage(uncached_input=4, output=2),
            _SUB: Usage(output=2),
        }
        assert current.delta_sum == Usage(uncached_input=4, output=4)

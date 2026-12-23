"""The LiteLLM cost tag: the one header an agent sends, and its parse."""

from __future__ import annotations

import pytest

from coder_eval.kernel.cost_tag import COST_HEADER, CostTag, parse_cost_tag
from coder_eval.schema.records.common import ReplicateKey


KEY = ReplicateKey(variant_id="v", task_id="t", replicate=1)
RUN = "R"
NONCE = "n1"


class TestCostTag:
    def test_one_header_whose_value_round_trips(self) -> None:
        header, value = CostTag(RUN, KEY, NONCE, 3, 2).header()
        assert header == COST_HEADER == "x-ce-cost"
        assert value == "run=R;key=v/t/1;nonce=n1;turn=3;attempt=2"
        assert parse_cost_tag(value) == CostTag(run_id=RUN, key=KEY, nonce=NONCE, turn=3, attempt=2)

    def test_the_value_is_one_ascii_line(self) -> None:
        _, value = CostTag("run-2026", ReplicateKey(variant_id="a b", task_id="c d", replicate=2), "0f", 1, 1).header()
        assert "\n" not in value
        assert "\r" not in value
        assert value.isascii()

    @pytest.mark.parametrize("task_id", ["a\nb", "a\rb", "café"])
    def test_a_task_id_that_cannot_travel_as_one_line_is_refused(self, task_id: str) -> None:
        with pytest.raises(ValueError, match="single-line ASCII"):
            CostTag(RUN, ReplicateKey(variant_id="v", task_id=task_id, replicate=1), NONCE, 1, 1).header()

    @pytest.mark.parametrize("run_id", ["r\nx", "r\rx", "ünïcode"])
    def test_a_run_id_that_cannot_travel_as_one_line_is_refused(self, run_id: str) -> None:
        with pytest.raises(ValueError, match="single-line ASCII"):
            CostTag(run_id, KEY, NONCE, 1, 1).header()

    @pytest.mark.parametrize("task_id", ["c;d", "c=d"])
    def test_a_grammar_character_inside_an_identifier_is_refused(self, task_id: str) -> None:
        """Both parsers would read such a tag as no tag, and the bill would fall silently back to the estimate."""
        with pytest.raises(ValueError, match="cannot hold"):
            CostTag(RUN, ReplicateKey(variant_id="v", task_id=task_id, replicate=1), NONCE, 1, 1).header()

    def test_a_slash_inside_the_variant_id_is_refused(self) -> None:
        with pytest.raises(ValueError, match="cannot hold"):
            CostTag(RUN, ReplicateKey(variant_id="v/w", task_id="t", replicate=1), NONCE, 1, 1).header()

    def test_a_grouped_task_id_round_trips(self) -> None:
        """A dataset row's task id is ``<task>/<row>``; the key's first and last parts stay fixed."""
        grouped = ReplicateKey(variant_id="v", task_id="suite/row-7", replicate=2)
        _, value = CostTag(RUN, grouped, NONCE, 1, 1).header()
        assert parse_cost_tag(value) == CostTag(run_id=RUN, key=grouped, nonce=NONCE, turn=1, attempt=1)

    @pytest.mark.parametrize("run_id", ["r;x", "r/x"])
    def test_a_grammar_character_inside_the_run_id_is_refused(self, run_id: str) -> None:
        with pytest.raises(ValueError, match="cannot hold"):
            CostTag(run_id, KEY, NONCE, 1, 1).header()

    @pytest.mark.parametrize(
        "value",
        [None, "", "garbage", "run=R;key=v/t;nonce=n;turn=1;attempt=1", "run=R;key=v/t/x;nonce=n;turn=1;attempt=1"],
    )
    def test_anything_that_is_not_a_tag_parses_to_none(self, value: str | None) -> None:
        assert parse_cost_tag(value) is None

    def test_a_non_integer_turn_parses_to_none(self) -> None:
        assert parse_cost_tag("run=R;key=v/t/1;nonce=n;turn=one;attempt=1") is None

"""``kernel/stored_line.py`` — the total readers every plugin decoder parses a stored line with."""

from __future__ import annotations

import math
import re
from typing import Any, Literal

import pytest

from coder_eval.kernel.stored_line import (
    as_object,
    fresh_input,
    json_object,
    json_value,
    permission_status,
    refusal_status,
    renamed_args,
    text_field,
    token_count,
    usd_amount,
)


class TestTokenCount:
    @pytest.mark.parametrize("absent", [0, None])
    def test_an_absent_value_is_what_the_decoder_says_absent_means(self, absent: Literal[0] | None) -> None:
        assert token_count(None, absent=absent) == absent

    @pytest.mark.parametrize(("value", "expected"), [(3, 3), (3.0, 3), (0, 0), (0.0, 0), (10**400, 10**400)])
    def test_a_non_negative_whole_number_is_its_integer(self, value: float, expected: int) -> None:
        assert token_count(value, absent=0) == expected

    @pytest.mark.parametrize(
        "value",
        [-1, -0.5, 3.9, math.nan, math.inf, -math.inf, True, False, "3", [3], {"n": 3}],
        ids=["negative", "negative-float", "fraction", "nan", "inf", "-inf", "true", "false", "str", "list", "dict"],
    )
    def test_a_value_no_bucket_can_hold_is_unmeasured_and_does_not_raise(self, value: Any) -> None:
        assert token_count(value, absent=0) is None


class TestUsdAmount:
    @pytest.mark.parametrize(("value", "expected"), [(0.25, 0.25), (3, 3.0), (0, 0.0), (0.0, 0.0)])
    def test_a_finite_non_negative_number_is_its_float(self, value: float, expected: float) -> None:
        amount = usd_amount(value)
        assert amount == expected
        assert isinstance(amount, float)

    @pytest.mark.parametrize(
        "value",
        [None, -0.01, -1, math.nan, math.inf, -math.inf, True, False, "0.5", [0.5], {"usd": 0.5}, 10**400],
        ids=["none", "negative", "negative-int", "nan", "inf", "-inf", "true", "false", "str", "list", "dict", "huge"],
    )
    def test_a_value_no_price_can_be_is_unmeasured_and_does_not_raise(self, value: Any) -> None:
        assert usd_amount(value) is None


class TestFreshInput:
    @pytest.mark.parametrize(
        ("total", "cache", "expected"),
        [(100, (), 100), (100, (30,), 70), (100, (30, 20), 50), (100, (100,), 0), (0, (), 0)],
        ids=["no-bucket", "one-bucket", "two-buckets", "bucket-equals-total", "zero-total"],
    )
    def test_the_fresh_slice_is_the_total_less_each_bucket(
        self, total: int, cache: tuple[int, ...], expected: int
    ) -> None:
        assert fresh_input(total, *cache) == expected

    @pytest.mark.parametrize(("total", "cache"), [(30, (100,)), (100, (60, 50))], ids=["one-bucket", "two-buckets"])
    def test_a_negative_difference_is_unmeasured_not_zero(self, total: int, cache: tuple[int, ...]) -> None:
        assert fresh_input(total, *cache) is None

    @pytest.mark.parametrize(
        "counts",
        [(None,), (None, 5), (100, None), (100, 5, None)],
        ids=["total", "total-and-bucket", "bucket", "second-bucket"],
    )
    def test_an_unmeasured_count_or_bucket_is_unmeasured(self, counts: tuple[int | None, ...]) -> None:
        assert fresh_input(*counts) is None


class TestJsonObject:
    def test_a_json_object_is_returned(self) -> None:
        assert json_object('{"type": "turn_end", "n": 1}') == {"type": "turn_end", "n": 1}

    @pytest.mark.parametrize("text", ["[1, 2]", "3", '"text"', "null"])
    def test_json_that_is_not_an_object_is_none(self, text: str) -> None:
        assert json_object(text) is None

    @pytest.mark.parametrize("text", ["Warning: not json", "", "{broken"])
    def test_text_that_is_not_json_is_none(self, text: str) -> None:
        assert json_object(text) is None

    @pytest.mark.parametrize("text", [' {"type": "result"}', '\t\n{"type": "result"}'], ids=["space", "tab-newline"])
    def test_whitespace_before_the_brace_still_reads_the_object(self, text: str) -> None:
        """``json.loads`` skips the whitespace, so a Claude stored line with it decodes."""
        assert json_object(text) == {"type": "result"}

    def test_an_object_nested_past_the_parsers_depth_is_none(self) -> None:
        """A line that opens like an object and then raises ``RecursionError`` costs one line, not the decode."""
        depth = 100_000
        assert json_object('{"a": ' + "[" * depth + "]" * depth + "}") is None

    def test_a_nan_inside_an_object_is_read_as_a_float(self) -> None:
        """``json.loads`` accepts a bare ``NaN``; `token_count` is what turns it into ``None``."""
        parsed = json_object('{"output": NaN}')
        assert parsed is not None
        assert math.isnan(parsed["output"])


class TestAsObject:
    def test_a_dict_is_copied_with_str_keys(self) -> None:
        source = {1: "a", "b": 2}
        copied = as_object(source)
        assert copied == {"1": "a", "b": 2}
        assert copied is not source

    @pytest.mark.parametrize("value", [[1, 2], None, "text", 3])
    def test_anything_else_is_an_empty_object(self, value: Any) -> None:
        assert as_object(value) == {}


class TestJsonValue:
    @pytest.mark.parametrize(("text", "expected"), [('{"a": 1}', {"a": 1}), ("[1]", [1]), ("3", 3), ("null", None)])
    def test_any_json_value_is_returned(self, text: str, expected: Any) -> None:
        assert json_value(text) == expected

    @pytest.mark.parametrize("text", ["not json", "", "{broken"])
    def test_text_that_is_not_json_is_none(self, text: str) -> None:
        assert json_value(text) is None

    def test_a_line_nested_past_the_parsers_depth_is_none(self) -> None:
        """``json.loads`` raises ``RecursionError`` there, and one stored line must not crash a decode."""
        depth = 100_000
        assert json_value("[" * depth + "]" * depth) is None
        assert json_object("[" * depth + "]" * depth) is None


class TestRenamedArgs:
    def test_a_listed_key_is_renamed_and_the_order_is_kept(self) -> None:
        renamed = renamed_args({"path": "a.py", "limit": 3, "cmd": "ls"}, {"path": "file_path", "cmd": "command"})
        assert list(renamed.items()) == [("file_path", "a.py"), ("limit", 3), ("command", "ls")]

    def test_an_empty_map_copies_the_values(self) -> None:
        values = {"path": "a.py"}
        renamed = renamed_args(values, {})
        assert renamed == values
        assert renamed is not values

    def test_no_values_is_an_empty_object(self) -> None:
        assert renamed_args({}, {"path": "file_path"}) == {}


WORDS = ("permission", "denied")


class TestPermissionStatus:
    def test_a_call_that_did_not_fail_is_a_success_whatever_it_says(self) -> None:
        assert permission_status(False, "Permission denied", WORDS) == "success"

    def test_a_failure_that_names_a_word_in_any_case_is_a_denial(self) -> None:
        assert permission_status(True, "PERMISSION DENIED for Bash", WORDS) == "permission_denied"

    def test_a_failure_that_names_no_word_is_an_error(self) -> None:
        assert permission_status(True, "exit code 1", WORDS) == "error"

    def test_an_empty_text_is_an_error(self) -> None:
        assert permission_status(True, "", WORDS) == "error"

    def test_a_word_with_an_upper_case_letter_still_matches(self) -> None:
        assert permission_status(True, "permission denied for Bash", ("Permission Denied",)) == "permission_denied"


REFUSAL = re.compile(r"No\Z|Refused")


class TestRefusalStatus:
    def test_a_call_that_did_not_fail_is_a_success_whatever_it_says(self) -> None:
        assert refusal_status(False, "Refused", REFUSAL) == "success"

    def test_a_refusal_with_white_space_around_it_is_a_denial(self) -> None:
        assert refusal_status(True, "  Refused by rule\n", REFUSAL) == "permission_denied"

    @pytest.mark.parametrize(("text", "expected"), [("No", "permission_denied"), ("No way", "error")])
    def test_an_anchored_refusal_must_be_the_whole_text(self, text: str, expected: str) -> None:
        assert refusal_status(True, text, REFUSAL) == expected

    def test_a_refusal_after_the_start_is_an_error(self) -> None:
        assert refusal_status(True, "it was Refused", REFUSAL) == "error"

    def test_an_empty_text_is_an_error(self) -> None:
        assert refusal_status(True, "", REFUSAL) == "error"


class TestTextField:
    def test_a_string_value_is_returned(self) -> None:
        assert text_field({"name": "Bash"}, "name") == "Bash"

    @pytest.mark.parametrize(
        "node", [{}, {"name": None}, {"name": 3}, {"name": ["a"]}], ids=["missing", "none", "int", "list"]
    )
    def test_a_missing_or_non_string_value_is_empty(self, node: dict[str, Any]) -> None:
        assert text_field(node, "name") == ""

"""The argv matching engine: flag splitting, the predicates, and first-match rule selection."""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.schema.inputs.argv_match import (
    FlagPredicate,
    MatchSpec,
    ResponseRule,
    argv_matches,
    flag_matches,
    is_number,
    predicate_needs_value,
    select_rule,
    split_flags,
)


def predicate(**fields: Any) -> FlagPredicate:
    base: dict[str, Any] = {
        "equals": None,
        "contains": None,
        "matches_regex": None,
        "any_of": None,
        "absent": False,
        "present": False,
        "aliases": [],
        "flags": 0,
    }
    return {**base, **fields}  # type: ignore[typeddict-item]


def spec(**fields: Any) -> MatchSpec:
    base: dict[str, Any] = {
        "verb_spellings": [],
        "positional": None,
        "flags": None,
        "value_flags": [],
        "ignore_flags": [],
    }
    return {**base, **fields}  # type: ignore[typeddict-item]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1", True), ("-1", True), ("-1.5", True), ("1e3", True), ("x", False), ("", False), ("--", False)],
)
def test_is_number(text: str, expected: bool) -> None:
    assert is_number(text) is expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [({}, True), ({"present": True}, False), ({"absent": True}, False), ({"equals": "a"}, True)],
    ids=["bare", "present", "absent", "equals"],
)
def test_a_presence_predicate_never_makes_a_flag_value_bearing(fields: dict[str, Any], expected: bool) -> None:
    assert predicate_needs_value(predicate(**fields)) is expected


def test_a_switch_does_not_swallow_the_next_positional() -> None:
    matched = argv_matches(
        spec(positional=["proj-1"], flags={"yes": predicate(present=True)}),
        ["--yes", "proj-1"],
    )
    assert matched is True


@pytest.mark.parametrize(
    ("fields", "values", "expected"),
    [
        ({"absent": True}, None, True),
        ({"absent": True}, ["x"], False),
        ({"present": True}, [""], True),
        ({"present": True}, None, False),
        ({"equals": "a"}, ["b", "a"], True),
        ({"equals": "a"}, ["b"], False),
        ({"contains": "an"}, ["banana"], True),
        ({"contains": "an"}, ["apple"], False),
        ({"any_of": ["a", "b"]}, ["b"], True),
        ({"any_of": ["a", "b"]}, ["c"], False),
        ({"matches_regex": r"^v\d+$"}, ["v2"], True),
        ({"matches_regex": r"^v\d+$"}, ["w2"], False),
        ({"equals": "a"}, None, False),
    ],
)
def test_flag_matches(fields: dict[str, Any], values: list[str] | None, expected: bool) -> None:
    assert flag_matches(predicate(**fields), values) is expected


def test_a_predicate_with_no_arm_fails_loudly() -> None:
    with pytest.raises(AssertionError, match="no matcher arm"):
        flag_matches(predicate(), ["x"])


def test_an_alias_spelling_satisfies_the_predicate() -> None:
    assert argv_matches(spec(flags={"model": predicate(equals="pro", aliases=["m"])}), ["-m", "pro"]) is True


def test_a_repeated_flag_is_satisfied_by_any_value() -> None:
    assert argv_matches(spec(flags={"tag": predicate(equals="b", aliases=[])}), ["--tag", "a", "--tag", "b"]) is True


def test_an_ignored_switch_does_not_consume_the_next_token() -> None:
    matched = argv_matches(spec(positional=["proj-1"], ignore_flags=["quiet"]), ["--quiet", "proj-1"])
    assert matched is True


def test_a_longer_verb_never_satisfies_a_shorter_one() -> None:
    assert argv_matches(spec(verb_spellings=[["projects", "list"]]), ["projects", "lists"]) is False


def test_the_positional_offset_follows_the_spelling_that_matched() -> None:
    matcher = spec(verb_spellings=[["get"], ["projects", "get"]], positional=["p1"])
    assert argv_matches(matcher, ["get", "p1"]) is True
    assert argv_matches(matcher, ["projects", "get", "p1"]) is True


def test_no_verb_matches_means_no_match() -> None:
    assert argv_matches(spec(verb_spellings=[["get"]]), ["list"]) is False


def _rule(verb: str, code: int) -> ResponseRule:
    return {"when": spec(verb_spellings=[verb.split()]), "exit": code, "stdout": verb, "stderr": ""}


def test_select_rule_returns_the_first_match_with_its_index() -> None:
    rules = [_rule("projects get", 0), _rule("projects", 1)]
    assert select_rule(rules, ["projects", "get", "p1"]) == (0, rules[0])


def test_select_rule_falls_through_to_the_general_rule() -> None:
    rules = [_rule("projects get", 0), _rule("projects", 1)]
    assert select_rule(rules, ["projects", "list"]) == (1, rules[1])


def test_select_rule_returns_none_when_nothing_matches() -> None:
    assert select_rule([_rule("projects get", 0)], ["other"]) is None


def test_select_rule_over_no_rules_is_none() -> None:
    assert select_rule([], ["anything"]) is None


@pytest.mark.parametrize(
    ("argv", "expected_positional", "expected_flags"),
    [
        (["get", "--model", "pro"], ["get"], {"model": ["pro"]}),
        (["get", "--model=pro"], ["get"], {"model": ["pro"]}),
        (["get", "-m", "pro"], ["get"], {"m": ["pro"]}),
        (["get", "--force"], ["get"], {"force": [""]}),
        (["get", "--", "--model"], ["get", "--model"], {}),
        (["get", "-1"], ["get", "-1"], {}),
        (["get", "-"], ["get", "-"], {}),
        (["-rf", "path"], ["path"], {"r": [""], "f": [""]}),
    ],
    ids=["value", "equals", "short", "switch", "end-of-flags", "negative", "dash", "clustered"],
)
def test_split_flags(argv: list[str], expected_positional: list[str], expected_flags: dict[str, list[str]]) -> None:
    positional, flags = split_flags(argv, frozenset(), frozenset({"model", "m"}))
    assert positional == expected_positional
    assert flags == expected_flags


def test_an_ignored_flag_leaves_no_trace() -> None:
    positional, flags = split_flags(["get", "--output", "json"], frozenset({"output"}), frozenset({"output"}))
    assert positional == ["get"]
    assert "output" not in flags

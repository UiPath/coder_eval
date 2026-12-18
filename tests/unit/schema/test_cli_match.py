"""``CliMatch`` lowers to the spec ``argv_match`` evaluates, and rejects a pattern that cannot match.

``cli_called`` declares the same facets with the same texts and lowers them the same way.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.argv_match import FlagPredicate, MatchSpec, argv_matches
from coder_eval.schema.inputs.cli_match import ArgvFacets, CliMatch, FlagMatch
from coder_eval.schema.inputs.criteria.trajectory import CliCalledCriterion


# The argv facets every matching surface must offer. `cli_called` declares them
# itself rather than inheriting, so a facet added to one surface and forgotten on
# the other is caught by the facet tests below.
MATCH_FACET_FIELDS: tuple[str, ...] = ("verb", "verb_any_of", "positional", "flags", "value_flags", "ignore_flags")


CASES: list[tuple[dict[str, Any], list[str], bool]] = [
    ({"verb": "ixp dummy1"}, ["ixp", "dummy1"], True),
    ({"verb": "ixp dummy1"}, ["ixp", "dummy2"], False),
    ({"verb": "ixp dummy1"}, ["ixp", "dummy1", "extra"], True),
    ({"verb": "projects list"}, ["projects", "lists"], False),
    ({"verb_any_of": ["projects list", "projects get"]}, ["projects", "get", "p1"], True),
    ({"positional": ["proj-1"]}, ["proj-1", "tail"], True),
    ({"verb": "projects get", "positional": ["proj-1"]}, ["projects", "get", "proj-2"], False),
    ({"verb": "projects get", "flags": {"model": "pro"}}, ["projects", "get", "--model", "pro"], True),
    ({"verb": "projects get", "flags": {"model": "pro"}}, ["projects", "get", "--model", "lite"], False),
    ({"flags": {"force": {"present": True}}}, ["delete", "--force", "proj-1"], True),
    ({"flags": {"force": {"absent": True}}}, ["delete", "proj-1"], True),
    ({"flags": {"force": {"absent": True}}}, ["delete", "--force", "proj-1"], False),
]


@pytest.mark.parametrize(("pattern", "argv", "expected"), CASES)
def test_a_lowered_pattern_matches_what_it_says(pattern: dict[str, Any], argv: list[str], expected: bool) -> None:
    assert argv_matches(CliMatch.model_validate(pattern).match_spec, argv) is expected


def test_the_facet_tuple_is_exactly_the_model_fields() -> None:
    assert set(CliMatch.model_fields) == set(MATCH_FACET_FIELDS)


def test_every_matching_surface_has_every_facet() -> None:
    assert set(MATCH_FACET_FIELDS) <= set(CliMatch.model_fields)
    assert set(MATCH_FACET_FIELDS) <= set(CliCalledCriterion.model_fields)


def test_the_shared_readers_declare_no_field() -> None:
    """Pydantic collects a mixin's annotations as fields, which would move each model's facets first."""
    assert inspect.get_annotations(ArgvFacets) == {}


# The facets the two models share through one text each; `ignore_flags` differs on purpose.
SHARED_TEXT_FACETS: tuple[str, ...] = ("verb", "verb_any_of", "positional", "flags", "value_flags")


@pytest.mark.parametrize("name", SHARED_TEXT_FACETS)
def test_the_facet_texts_are_one(name: str) -> None:
    text = CliMatch.model_fields[name].description
    assert text
    assert text == CliCalledCriterion.model_fields[name].description


@pytest.mark.parametrize(
    "facets",
    [
        {"verb": "projects get", "positional": ["proj-1"], "flags": {"model": "pro"}, "value_flags": ["folder"]},
        {"verb_any_of": ["projects list", "projects get"], "flags": {"force": {"present": True}}},
        {"positional": ["proj-1"], "ignore_flags": ["output", "trace"]},
    ],
    ids=["verb-positional-flags", "verb-any-of", "positional-ignored"],
)
def test_both_matchers_lower_one_argv_the_same_way(facets: dict[str, Any]) -> None:
    pattern = {"ignore_flags": [], **facets}
    rule = CliMatch.model_validate(pattern)
    criterion = CliCalledCriterion.model_validate({"type": "cli_called", "description": "argv", **pattern})
    assert rule.verb_spellings == criterion.verb_spellings
    assert rule.match_spec == criterion.match_spec


def test_a_rule_ignores_no_flag_by_default() -> None:
    assert CliMatch(verb="get").ignore_flags == []


@pytest.mark.parametrize("verb", ["ixp projects get --output json", "ixp projects get -o", "delete --yes"])
def test_a_flag_inside_a_verb_is_rejected(verb: str) -> None:
    with pytest.raises(ValidationError, match="looks like a flag"):
        CliMatch(verb=verb)
    with pytest.raises(ValidationError, match="looks like a flag"):
        CliMatch(verb_any_of=[verb])


@pytest.mark.parametrize("verb", ["ixp projects get", "head -1", "seek -1.5"])
def test_a_token_the_matcher_would_see_stays_legal(verb: str) -> None:
    assert CliMatch(verb=verb).verb_spellings == [verb.split()]


def test_verb_and_verb_any_of_together_are_rejected() -> None:
    with pytest.raises(ValidationError):
        CliMatch(verb="get", verb_any_of=["get", "list"])


def test_a_verb_only_pattern_ignores_every_flag() -> None:
    assert argv_matches(CliMatch(verb="whatever").match_spec, ["whatever", "--flag"]) is True


def test_the_flag_predicate_keys_are_exactly_the_model_fields() -> None:
    assert set(FlagPredicate.__annotations__) == set(FlagMatch.model_fields)


def test_the_match_spec_keys_are_exactly_what_lowering_emits() -> None:
    assert set(CliMatch(verb="ixp dummy1").match_spec) == set(MatchSpec.__annotations__)


def test_a_bare_scalar_is_shorthand_for_equals() -> None:
    assert CliMatch(flags={"model": "pro"}).match_spec == CliMatch(flags={"model": {"equals": "pro"}}).match_spec


@pytest.mark.parametrize(
    "predicate",
    [{"equals": "a", "contains": "b"}, {}, {"any_of": []}],
    ids=["two-predicates", "none", "empty-any-of"],
)
def test_a_malformed_flag_predicate_is_rejected(predicate: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CliMatch(flags={"model": predicate})


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ({"verb": "get", "verb_any_of": ["get"]}, "not both"),
        ({"verb_any_of": []}, "must not be empty"),
        ({"verb": ""}, "must not be blank"),
        ({"verb": "   "}, "must not be blank"),
        ({"verb_any_of": ["get", "get"]}, "twice"),
        ({"verb_any_of": ["projects", "projects get"]}, "is a prefix of"),
        ({"positional": []}, "must not be empty"),
        ({}, "at least one of"),
    ],
    ids=[
        "both-verb-fields",
        "empty-verb-any-of",
        "blank-verb",
        "whitespace-verb",
        "duplicate-verb",
        "prefix-verb",
        "empty-positional",
        "no-facet",
    ],
)
def test_a_pattern_that_cannot_mean_what_it_says_is_rejected(pattern: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CliMatch.model_validate(pattern)


def test_a_bare_string_names_the_fix() -> None:
    with pytest.raises(ValidationError, match="must be a mapping, not a bare string"):
        CliMatch.model_validate("ixp dummy1")


def test_a_flag_claimed_by_two_predicates_is_rejected() -> None:
    pattern = {"flags": {"model": {"equals": "a", "aliases": ["m"]}, "mode": {"equals": "b", "aliases": ["m"]}}}
    with pytest.raises(ValidationError, match="can belong to only one predicate"):
        CliMatch.model_validate(pattern)


def test_a_flag_that_aliases_itself_is_rejected() -> None:
    with pytest.raises(ValidationError, match="lists itself in aliases"):
        CliMatch.model_validate({"flags": {"model": {"equals": "a", "aliases": ["model"]}}})


@pytest.mark.parametrize("name", ["model", "m"], ids=["key", "alias"])
def test_a_predicate_on_an_ignored_flag_is_rejected(name: str) -> None:
    pattern = {"flags": {"model": {"equals": "a", "aliases": ["m"]}}, "ignore_flags": [name]}
    with pytest.raises(ValidationError, match="also listed in ignore_flags"):
        CliMatch.model_validate(pattern)


def test_an_invalid_regex_is_rejected_at_load() -> None:
    with pytest.raises(ValidationError, match="not a valid regex"):
        CliMatch.model_validate({"flags": {"model": {"matches_regex": "[unclosed"}}})


def test_regex_flags_beside_another_predicate_are_rejected() -> None:
    with pytest.raises(ValidationError, match="applies only to matches_regex"):
        CliMatch.model_validate({"flags": {"model": {"equals": "a", "flags": 16}}})


def test_a_regex_with_flags_compiles() -> None:
    pattern = CliMatch.model_validate({"flags": {"body": {"matches_regex": "a.b", "flags": 16}}})
    assert argv_matches(pattern.match_spec, ["--body", "a\nb"]) is True


def test_an_ignored_flag_is_dropped_before_matching() -> None:
    pattern = CliMatch.model_validate({"verb": "get", "ignore_flags": ["output"], "value_flags": ["output"]})
    assert argv_matches(pattern.match_spec, ["get", "--output", "json"]) is True

"""``record_cli``: the tool name rules, and the response rules that must stay reachable."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.inputs.recorded_cli import (
    RECORD_CLI_DIR,
    RECORD_CLI_LOG,
    RECORD_CLI_LOG_NAME,
    RECORD_CLI_RESERVED_TOOLS,
    CliResponse,
    RecordedCli,
)


def recorded(**fields: Any) -> RecordedCli:
    return RecordedCli.model_validate({"tool": "uip", **fields})


def test_the_log_path_is_built_from_its_two_parts() -> None:
    assert RECORD_CLI_LOG == RECORD_CLI_DIR + "/" + RECORD_CLI_LOG_NAME


def test_the_log_directory_is_not_hidden() -> None:
    """CI artifact upload skips hidden files, and this log is the evidence `cli_called` reads."""
    assert not RECORD_CLI_DIR.startswith(".")


def test_the_defaults_make_an_unconfigured_tool_look_like_a_failing_one() -> None:
    entry = recorded()
    assert entry.exit_code == 1
    assert entry.stdout == ""
    assert entry.stderr == ""
    assert entry.responses == []


def test_a_response_defaults_to_success() -> None:
    assert CliResponse(when={"verb": "get"}).exit_code == 0


@pytest.mark.parametrize("tool", sorted(RECORD_CLI_RESERVED_TOOLS))
def test_a_reserved_tool_is_rejected(tool: str) -> None:
    with pytest.raises(ValidationError, match="reserved"):
        recorded(tool=tool)


def test_a_reserved_tool_is_rejected_case_folded_and_with_an_exe_suffix() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        recorded(tool="Python3.exe")


@pytest.mark.parametrize("tool", ["a/b", "a\\b", ".", ".."])
def test_a_path_shaped_tool_name_is_rejected(tool: str) -> None:
    with pytest.raises(ValidationError):
        recorded(tool=tool)


def test_a_tool_named_after_the_log_is_rejected() -> None:
    with pytest.raises(ValidationError, match="invocation log"):
        recorded(tool=RECORD_CLI_LOG_NAME.upper())


def test_a_tool_named_like_the_matcher_is_no_longer_a_collision() -> None:
    """There is no sidecar to clobber: the shim carries the matcher's own source."""
    assert recorded(tool="argv_match.py").tool == "argv_match.py"


@pytest.mark.parametrize("tool", ["uip.cmd", "uip.bat"])
def test_a_windows_twin_name_is_rejected(tool: str) -> None:
    with pytest.raises(ValidationError, match="Windows twin"):
        recorded(tool=tool)


def test_an_exact_duplicate_rule_is_rejected() -> None:
    with pytest.raises(ValidationError, match="exact duplicate"):
        recorded(responses=[{"when": {"verb": "get"}}, {"when": {"verb": "get"}}])


def test_a_rule_a_more_general_one_already_claims_is_rejected() -> None:
    with pytest.raises(ValidationError, match="already claimed by the more general"):
        recorded(responses=[{"when": {"verb": "projects"}}, {"when": {"verb": "projects get"}}])


def test_the_specific_rule_above_the_general_one_is_accepted() -> None:
    entry = recorded(responses=[{"when": {"verb": "projects get"}}, {"when": {"verb": "projects"}}])
    assert len(entry.responses) == 2


def test_two_rules_that_differ_by_a_flag_predicate_are_both_reachable() -> None:
    entry = recorded(
        responses=[
            {"when": {"verb": "get", "flags": {"model": "pro"}}},
            {"when": {"verb": "get", "flags": {"model": "lite"}}},
        ]
    )
    assert len(entry.responses) == 2


def test_every_rule_is_proved_evaluable_at_load() -> None:
    """A matcher fault inside the sandbox can only score 0.0, so it must be caught here."""
    entry = recorded(responses=[{"when": {"verb": "get", "flags": {"body": {"matches_regex": "a.b", "flags": 16}}}}])
    assert len(entry.responses) == 1


def test_an_invalid_regex_is_rejected_at_load() -> None:
    with pytest.raises(ValidationError, match="not a valid regex"):
        recorded(responses=[{"when": {"verb": "get", "flags": {"body": {"matches_regex": "[unclosed"}}}}])


def test_a_rule_the_matcher_cannot_evaluate_is_rejected_at_load(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("coder_eval.schema.inputs.recorded_cli.select_rule", boom)
    with pytest.raises(ValidationError, match=r"cannot be evaluated \(RuntimeError: boom\)"):
        recorded(responses=[{"when": {"verb": "get"}}])


@pytest.mark.parametrize("tool", ["", " uip", "uip "])
def test_a_blank_or_padded_tool_name_is_rejected(tool: str) -> None:
    """The field's pattern refuses it before the name validator runs."""
    with pytest.raises(ValidationError, match="should match pattern"):
        recorded(tool=tool)


def test_an_unknown_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="exit_cde"):
        recorded(exit_cde=2)


def test_an_entry_round_trips() -> None:
    entry = recorded(stdout="hello", responses=[{"when": {"verb": "get"}, "stdout": "one"}])
    assert RecordedCli.model_validate(entry.model_dump()) == entry

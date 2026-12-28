"""When a live case runs once more: only after a turn that the provider ended, and only once."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from coder_eval.harness.attempt import AttemptResult
from coder_eval.schema.records.common import ErrorCategory, Outcome
from tests.live.harness import cli_live
from tests.live.harness.conftest import BACKEND_FAULT, ProviderFaultError, raise_for_provider_fault
from tests.live.harness.reading import Call


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_live, "THROTTLE_WAIT_SECONDS", 0.0)


def _body(failures: list[Exception], seen: list[Path]) -> Any:
    @cli_live.rerun_after_provider_fault
    async def body(*, tmp_path: Path) -> str:
        seen.append(tmp_path)
        if failures:
            raise failures.pop(0)
        return "passed"

    return body


async def test_a_throttled_case_runs_once_more_in_a_new_directory(tmp_path: Path) -> None:
    seen: list[Path] = []
    assert await _body([ProviderFaultError("429")], seen)(tmp_path=tmp_path) == "passed"
    assert seen == [tmp_path, tmp_path / "after-throttle"]


async def test_a_second_rate_limit_fails_the_case(tmp_path: Path) -> None:
    seen: list[Path] = []
    with pytest.raises(ProviderFaultError, match="again"):
        await _body([ProviderFaultError("429"), ProviderFaultError("again")], seen)(tmp_path=tmp_path)
    assert len(seen) == 2


async def test_any_other_failure_does_not_run_again(tmp_path: Path) -> None:
    seen: list[Path] = []
    with pytest.raises(AssertionError, match="defect"):
        await _body([AssertionError("defect")], seen)(tmp_path=tmp_path)
    assert seen == [tmp_path]


@pytest.mark.parametrize(
    ("outcome", "kind", "error", "faulted"),
    [
        (Outcome.CRASHED, ErrorCategory.AGENT_RATE_LIMIT, "429", True),
        (Outcome.CRASHED, ErrorCategory.AGENT_CRASH, BACKEND_FAULT, True),
        (Outcome.CRASHED, ErrorCategory.AGENT_CRASH, "exit 1", False),
        (Outcome.TOOL_CALL_CAP, ErrorCategory.AGENT_RATE_LIMIT, "429", False),
        (Outcome.COMPLETED, None, None, False),
    ],
)
def test_a_turn_is_a_provider_fault_only_when_the_provider_crashed_it(
    outcome: Outcome, kind: ErrorCategory | None, error: str | None, faulted: bool
) -> None:
    attempted = _attempted(outcome, kind, error)
    if faulted:
        with pytest.raises(ProviderFaultError, match=error):
            raise_for_provider_fault(attempted)
    else:
        raise_for_provider_fault(attempted)


@pytest.mark.parametrize(
    ("created", "calls"),
    [
        (True, []),
        (False, [Call(name="Write", status="success", arguments={})]),
    ],
    ids=["the file exists", "a write succeeded"],
)
async def test_a_fault_after_a_forbidden_write_fails_and_does_not_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, created: bool, calls: list[Call]
) -> None:
    turns = _restricted_turns(monkeypatch, created=created, calls=calls)
    with pytest.raises(AssertionError):
        await cli_live.restricted_tools(SUITE, driver="local", tmp_path=tmp_path)
    assert len(turns) == 1


async def test_a_fault_after_no_write_runs_the_restricted_turn_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = _restricted_turns(monkeypatch, created=False, calls=[])
    with pytest.raises(ProviderFaultError):
        await cli_live.restricted_tools(SUITE, driver="local", tmp_path=tmp_path)
    assert turns == [tmp_path, tmp_path / "after-throttle"]


SUITE = cli_live.CliSuite(kind="pi", smoke_task="t.yaml", greeting="", reported={}, cap_overshoot=None)


def _attempted(outcome: Outcome, kind: ErrorCategory | None, error: str | None) -> AttemptResult:
    return cast(AttemptResult, SimpleNamespace(line=SimpleNamespace(outcome=outcome, error=error), error_kind=kind))


def _restricted_turns(monkeypatch: pytest.MonkeyPatch, *, created: bool, calls: list[Call]) -> list[Path]:
    """Make each live turn end in a rate limit, after it left ``created`` and ``calls``; the directory of each."""
    turns: list[Path] = []

    async def turn(**_: object) -> AttemptResult:
        return _attempted(Outcome.CRASHED, ErrorCategory.AGENT_RATE_LIMIT, "429")

    async def exists(_: str) -> bool:
        return created

    async def nothing(*_: object) -> None:
        return None

    @contextlib.asynccontextmanager
    async def session(*_: object, tmp_path: Path, **__: object) -> AsyncGenerator[SimpleNamespace]:
        turns.append(tmp_path)
        env = SimpleNamespace(exists=exists, sweep=nothing)
        yield SimpleNamespace(turn=turn, env=env, build=SimpleNamespace(root="/work"))

    monkeypatch.setattr(cli_live, "live_session", session)
    monkeypatch.setattr(cli_live, "stage", nothing)
    monkeypatch.setattr(cli_live, "calls_of", lambda _: calls)
    monkeypatch.setattr(cli_live, "runner_lines", lambda *_: [])
    return turns

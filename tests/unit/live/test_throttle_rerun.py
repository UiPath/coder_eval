"""When a live case runs once more: only after a turn that a rate limit ended, and only once."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from coder_eval.schema.records.common import ErrorCategory, Outcome
from tests.live.harness import cli_live
from tests.live.harness.conftest import LiveSession, ProviderThrottledError


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_live, "THROTTLE_WAIT_SECONDS", 0.0)


def _body(failures: list[Exception], seen: list[Path]) -> Any:
    @cli_live.rerun_when_throttled
    async def body(*, tmp_path: Path) -> str:
        seen.append(tmp_path)
        if failures:
            raise failures.pop(0)
        return "passed"

    return body


async def test_a_throttled_case_runs_once_more_in_a_new_directory(tmp_path: Path) -> None:
    seen: list[Path] = []
    assert await _body([ProviderThrottledError("429")], seen)(tmp_path=tmp_path) == "passed"
    assert seen == [tmp_path, tmp_path / "after-throttle"]


async def test_a_second_rate_limit_fails_the_case(tmp_path: Path) -> None:
    seen: list[Path] = []
    with pytest.raises(ProviderThrottledError, match="again"):
        await _body([ProviderThrottledError("429"), ProviderThrottledError("again")], seen)(tmp_path=tmp_path)
    assert len(seen) == 2


async def test_any_other_failure_does_not_run_again(tmp_path: Path) -> None:
    seen: list[Path] = []
    with pytest.raises(AssertionError, match="defect"):
        await _body([AssertionError("defect")], seen)(tmp_path=tmp_path)
    assert seen == [tmp_path]


@pytest.mark.parametrize(
    ("outcome", "kind", "throttled"),
    [
        (Outcome.CRASHED, ErrorCategory.AGENT_RATE_LIMIT, True),
        (Outcome.CRASHED, ErrorCategory.AGENT_CRASH, False),
        (Outcome.TOOL_CALL_CAP, ErrorCategory.AGENT_RATE_LIMIT, False),
        (Outcome.COMPLETED, None, False),
    ],
)
async def test_a_turn_is_throttled_only_when_a_rate_limit_crashed_it(
    outcome: Outcome, kind: ErrorCategory | None, throttled: bool
) -> None:
    attempted = SimpleNamespace(line=SimpleNamespace(outcome=outcome, error="429"), error_kind=kind)

    async def run_turn(_: object) -> object:
        return attempted

    session = cast(
        LiveSession,
        SimpleNamespace(
            entry=SimpleNamespace(task=SimpleNamespace(initial_prompt="p")),
            runner=SimpleNamespace(session=None, run_turn=run_turn),
            spec_for=lambda *_: None,
        ),
    )
    if throttled:
        with pytest.raises(ProviderThrottledError, match="429"):
            await LiveSession.turn(session)
    else:
        assert await LiveSession.turn(session) is attempted

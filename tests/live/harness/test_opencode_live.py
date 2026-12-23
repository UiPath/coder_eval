"""OpenCode against a real model, on every driver, one scenario per behaviour that must hold.

Every case body lives in `tests.live.harness.cli_live`: OpenCode and Pi assert the same six
things and differ only in the task, the greeting and the buckets the CLI reports. What is
OpenCode's alone is here — the built-in `azure` provider it reads straight from the environment,
and the model `OPENCODE_SPIKE_MODEL` names.

A model that declined to attempt a restricted tool records an `xfail` and never a skip, so a run
that could not reach the CLI's refusal still says so in its own summary line.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.live.harness import cli_live
from tests.live.harness.cli_live import ALL_BUCKETS, CliSuite


pytestmark = pytest.mark.live

LIVE_KIND = "opencode"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

SUITE = CliSuite(
    kind=LIVE_KIND,
    smoke_task="opencode_smoke_test.yaml",
    greeting="Hello, OpenCode!",
    reported=ALL_BUCKETS,
    cap_overshoot=None,
)
"""OpenCode fills every bucket of a ``step_finish`` tokens object; a bucket it omits is unmeasured."""


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        await cli_live.smoke(SUITE, driver=driver, tmp_path=tmp_path)


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_process(
        self, driver: str, tmp_path: Path
    ) -> None:
        await cli_live.deadline(SUITE, driver=driver, tmp_path=tmp_path)


class TestTheCooperativeStop:
    async def test_the_tool_call_cap_stops_the_turn_within_one_generation(self, driver: str, tmp_path: Path) -> None:
        await cli_live.tool_call_cap(SUITE, driver=driver, tmp_path=tmp_path)


class TestRestrictedTools:
    async def test_an_allowlist_of_read_leaves_no_way_to_write(self, driver: str, tmp_path: Path) -> None:
        await cli_live.restricted_tools(SUITE, driver=driver, tmp_path=tmp_path)


class TestPlanMode:
    async def test_plan_mode_writes_nothing(self, driver: str, tmp_path: Path) -> None:
        await cli_live.plan_mode(SUITE, driver=driver, tmp_path=tmp_path)


class TestResumeIntoANewProcess:
    async def test_a_second_process_recalls_the_first_turns_code_word(self, driver: str, tmp_path: Path) -> None:
        await cli_live.resume(SUITE, driver=driver, tmp_path=tmp_path)

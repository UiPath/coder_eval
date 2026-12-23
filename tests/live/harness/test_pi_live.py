"""Pi against a real model, on every driver, one scenario per behaviour that must hold.

Every case body lives in `tests.live.harness.cli_live`: Pi and OpenCode assert the same six
things and differ only in the task, the greeting and the buckets the CLI reports. What is Pi's
alone is here — the provider file the conftest materialises, and the model `PI_SPIKE_MODEL` names.

A model that declined to attempt a restricted tool records an `xfail` and never a skip, so a run
that could not reach the CLI's refusal still says so in its own summary line.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.kernel import pricing
from coder_eval.schema.records.common import Cost, Outcome
from tests.live.harness import cli_live
from tests.live.harness.cli_live import ALL_BUCKETS, CliSuite
from tests.live.harness.conftest import live_session
from tests.live.models import LIVE_MODELS


pytestmark = pytest.mark.live

LIVE_KIND = "pi"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

SUITE = CliSuite(
    kind=LIVE_KIND,
    smoke_task="pi_smoke_test.yaml",
    greeting="Hello, Pi!",
    reported=ALL_BUCKETS,
    cap_overshoot=1,
)
"""Pi requires every bucket of a ``turn_end`` usage object but ``reasoning``; an omitted one is unmeasured."""


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        await cli_live.smoke(SUITE, driver=driver, tmp_path=tmp_path)


class TestSkills:
    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        await cli_live.skills(SUITE.kind, driver=driver, tmp_path=tmp_path)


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


class TestCost:
    """Pi reports ``cost.total: 0`` on every turn; only the rate card can price one."""

    async def _smoke_cost(self, driver: str, tmp_path: Path) -> Cost:
        if driver != "local":
            pytest.skip("the rate card is the same on every driver")
        async with live_session(SUITE.smoke_task, kind=SUITE.kind, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        [turn] = session.totals.turns
        assert turn.usage.uncached_input, turn.usage
        assert turn.usage.output, turn.usage
        assert turn.cost is not None
        return turn.cost

    async def test_a_model_the_rate_card_does_not_price_books_no_cost(
        self, driver: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The bare name goes, so the provider-prefix rate fallback finds nothing either."""
        model = (LIVE_MODELS["pi"].resolve() or "").rpartition("/")[2]
        monkeypatch.delitem(pricing._PRICING, model)  # pyright: ignore[reportPrivateUsage]
        cost = await self._smoke_cost(driver, tmp_path)
        assert (cost.usd, cost.source, cost.complete) == (None, "none", False)

    async def test_a_priced_model_is_priced_from_the_rate_card(self, driver: str, tmp_path: Path) -> None:
        """The case above is not vacuous: the same turn on the card has a real price."""
        cost = await self._smoke_cost(driver, tmp_path)
        assert cost.source == "rate_card"
        assert cost.usd is not None
        assert cost.usd > 0

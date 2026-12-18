"""The agentless harness's own suite: what it declares, and that it runs nothing at all.

The template a third-party harness copies, so it imports `coder_eval.spi` and
`coder_eval.testing` only — never a layer of the framework.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.spi import SPI_VERSION, Enforcement, Outcome, Settings, UsageGranularity
from coder_eval.testing import assert_identities, assert_turn_outcomes, replay
from coder_eval.testing.conformance import (
    RunnerBudgets,
    assert_every_enforced_row_probed,
    conformance_environment,
    conformance_spec,
    run_conformance,
)
from coder_eval_none.config import NoneAgentConfig
from coder_eval_none.harness import NoneHarness


def test_the_config_declares_the_kind_and_is_agentless() -> None:
    assert NoneAgentConfig(type="none").type == "none"
    assert NoneAgentConfig.agentless is True


def test_the_config_forbids_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="nonesuch"):
        NoneAgentConfig(type="none", nonesuch=1)


def test_the_harness_declares_the_kind_its_config_names() -> None:
    assert NoneHarness.kind == "none"
    assert NoneHarness.config_model is NoneAgentConfig
    assert NoneHarness.spi_version == SPI_VERSION


def test_the_contract_honours_nothing_and_exempts_the_empty_turn() -> None:
    contract = NoneHarness.contract
    assert contract.system_prompt is Enforcement.UNSUPPORTED
    assert contract.cooperative_stop is False
    assert contract.usage_granularity is UsageGranularity.TURN
    assert contract.empty_turn_exempt is True
    assert contract.reports_cost is True


def test_nothing_is_launched_probed_or_decoded() -> None:
    harness = NoneHarness()
    assert NoneHarness.preflight(NoneAgentConfig(type="none"), Settings(), None) == []
    assert harness.launch(None) is None  # type: ignore[arg-type]
    assert list(harness.decode(None)) == []  # type: ignore[arg-type]
    assert list(harness.finish(Outcome.COMPLETED)) == []


async def test_probe_finds_no_version_without_an_environment() -> None:
    assert await NoneHarness().probe(None) is None  # type: ignore[arg-type]


REPO = Path(__file__).resolve().parents[3]
FIXTURE = REPO / "tests" / "contract" / "harness" / "none" / "a_empty_turn.jsonl"


def test_the_recorded_empty_turn_replays_to_one_completed_turn() -> None:
    trajectory = replay(FIXTURE, NoneHarness())
    assert_turn_outcomes(trajectory, [Outcome.COMPLETED])
    assert_identities(trajectory)


def test_the_contract_enforces_no_row_so_no_probe_is_owed() -> None:
    assert_every_enforced_row_probed(NoneHarness.contract, {})


async def test_a_conformance_run_spawns_nothing_and_completes(tmp_path: Path) -> None:
    async with conformance_environment(tmp_path, task_id="plugin/none") as environment:
        spec = conformance_spec(NoneAgentConfig(type="none"), workspace_cwd=str(environment.workspace_root), prompt="")
        result = await run_conformance(
            NoneHarness(),
            spec,
            env=environment,
            fake_dir=tmp_path / "fake-bin",
            budgets=RunnerBudgets(),
        )
        assert result.audit is None
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert [line.event for line in result.lines if hasattr(line, "event")] == [
            "stream_opened",
            "attempt_started",
            "attempt_ended",
        ]


def test_the_kind_hosts_no_in_process_tool() -> None:
    """An agent judge cannot ride this kind: `resolve/checks.py` refuses it at `plan` (arch#judges)."""
    assert NoneHarness.hosts_in_process_tools is False

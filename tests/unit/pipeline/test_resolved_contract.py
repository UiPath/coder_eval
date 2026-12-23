"""`plan` resolves the contract once for each task and variant, records it, and checks the task against it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coder_eval.harness.registry import HarnessRegistryError
from coder_eval.pipeline.environments import launch_credentials, withheld_credentials
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import PlanErrors, compile_plan
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.harness_contract import HarnessContract, UsageGranularity
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.settings import HarnessSettings, Settings
from tests.unit.harness.fake_harness import FAKE_KIND, RESOLVED_MODEL, ResolvingHarness
from tests.unit.pipeline.conftest import FAKE_CRITERIA, compile_fake, fake_task
from tests.unit.resolve.conftest import REPO


_RESOLVED_AGENT = {"type": FAKE_KIND, "model": RESOLVED_MODEL}
_OTHER_AGENT = {"type": FAKE_KIND, "model": "fake/other"}


@pytest.fixture(autouse=True)
def _resolving_kind(fake_kind: Callable[[str], None]) -> None:
    fake_kind("ResolvingHarness")


def _compile(files: list[Path], options: PlanOptions, settings: Settings) -> Plan | PlanErrors:
    experiment, default_experiment = load_experiments(None, environ={})
    return compile_plan(
        files,
        experiment=experiment,
        default_experiment=default_experiment,
        options=options,
        settings=settings,
        run_id="2026-03-05_10-00-00",
        created_at=datetime(2026, 3, 5, 10, 0, tzinfo=UTC),
    )


def _patch_contract_for(
    monkeypatch: pytest.MonkeyPatch,
    body: Callable[[BaseAgentConfig, Settings, HarnessSettings | None], HarnessContract],
) -> None:
    def contract_for(
        cls: type[ResolvingHarness],
        config: BaseAgentConfig,
        settings: Settings,
        harness_settings: HarnessSettings | None,
    ) -> HarnessContract:
        del cls
        return body(config, settings, harness_settings)

    monkeypatch.setattr(ResolvingHarness, "contract_for", classmethod(contract_for))


def _resolved_copy() -> HarnessContract:
    return ResolvingHarness.contract_for(
        ResolvingHarness.config_model(type=FAKE_KIND, model=RESOLVED_MODEL), Settings(), None
    )


def test_the_plan_records_the_resolved_contract(tmp_path: Path) -> None:
    resolved = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT)]).tasks[0]
    other = compile_fake([fake_task(tmp_path / "other", agent=_OTHER_AGENT)]).tasks[0]

    assert resolved.harness.contract is not None
    assert resolved.harness.contract.credential_variables == tuple(
        reversed(ResolvingHarness.contract.credential_variables)
    )
    assert resolved.harness.contract.usage_granularity is UsageGranularity.TURN
    assert other.harness.contract == ResolvingHarness.contract


def test_the_plan_resolves_once_per_task_and_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _resolved_copy()
    calls: list[BaseAgentConfig] = []

    def counting(
        config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        del settings, harness_settings
        calls.append(config)
        return resolved

    _patch_contract_for(monkeypatch, counting)
    plan = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT)], repeats=3)

    assert len(calls) == 1
    assert [entry.harness.contract for entry in plan.tasks] == [resolved] * 3


def test_a_check_reads_the_resolved_contract(tmp_path: Path) -> None:
    limited: dict[str, Any] = {"run_limits": {"max_turns": 3}}
    refused = _compile(
        [fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT, **limited)],
        PlanOptions(environ={}, cwd=REPO, strict=True),
        Settings(anthropic_api_key="test-key"),
    )
    planned = compile_fake([fake_task(tmp_path / "other", agent=_OTHER_AGENT, **limited)], strict=True)

    assert isinstance(refused, PlanErrors)
    message = " ".join(error.message for error in refused.errors)
    assert "run_limits.max_turns is set but" in message
    assert "reports no per-response turn boundary" in message
    assert len(planned.tasks) == 1


def test_lenient_mode_drops_by_the_resolved_contract(tmp_path: Path) -> None:
    plan = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT, run_limits={"max_turns": 3})])

    assert [ignored.path for ignored in plan.tasks[0].ignored] == ["run_limits.max_turns"]


def test_the_budget_check_reads_the_resolved_contract(tmp_path: Path) -> None:
    """The resolved contract reports cost, so an unpriced model may carry a `max_usd`; the class constant does not."""
    budgeted: dict[str, Any] = {"run_limits": {"max_usd": 1.0}}
    planned = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT, **budgeted)])
    refused = _compile(
        [fake_task(tmp_path / "other", agent=_OTHER_AGENT, **budgeted)],
        PlanOptions(environ={}, cwd=REPO),
        Settings(anthropic_api_key="test-key"),
    )

    assert len(planned.tasks) == 1
    assert isinstance(refused, PlanErrors)
    assert "run_limits.max_usd" in " ".join(error.message for error in refused.errors)


def test_the_early_stop_check_reads_the_resolved_contract(tmp_path: Path) -> None:
    """The resolved contract stops no turn cooperatively, so an armed criterion is refused under it only."""
    armed = {
        "success_criteria": [
            *FAKE_CRITERIA,
            {
                "type": "command_executed",
                "description": "armed",
                "tool_name": "Bash",
                "command_pattern": "true",
                "stop_early": {"on_pass": "stop"},
            },
        ]
    }
    refused = _compile(
        [fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT, **armed)],
        PlanOptions(environ={}, cwd=REPO),
        Settings(anthropic_api_key="test-key"),
    )
    planned = compile_fake([fake_task(tmp_path / "other", agent=_OTHER_AGENT, **armed)])

    assert isinstance(refused, PlanErrors)
    assert "supports cooperative stopping" in " ".join(error.message for error in refused.errors)
    assert len(planned.tasks) == 1


def test_the_agent_route_follows_the_resolved_contract(tmp_path: Path) -> None:
    """The resolved contract reads no route, so its entry has no agent route; the class constant's has one."""
    resolved = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT)]).tasks[0]
    other = compile_fake([fake_task(tmp_path / "other", agent=_OTHER_AGENT)]).tasks[0]

    assert resolved.routes.agent is None
    assert other.routes.agent is not None


def test_the_agent_gets_the_first_name_of_the_resolved_order(tmp_path: Path) -> None:
    entry = compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT)]).tasks[0]
    environ = {"FAKE_PRIMARY_KEY": "primary", "FAKE_TERTIARY_TOKEN": "tertiary"}

    assert launch_credentials(entry, environ) == {"FAKE_TERTIARY_TOKEN": "tertiary"}
    assert withheld_credentials(entry, environ) == ("FAKE_PRIMARY_KEY",)


def test_contract_for_gets_the_backend_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Settings] = []

    def recording(
        config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        del config, harness_settings
        seen.append(settings)
        return ResolvingHarness.contract

    _patch_contract_for(monkeypatch, recording)
    settings = Settings.model_validate(
        {"aws_bearer_token_bedrock": "test-token", "aws_region": "us-east-1", "bedrock_model": "fake-bedrock-model"}
    )
    result = _compile(
        [fake_task(tmp_path / "tasks", agent=_OTHER_AGENT)],
        PlanOptions(environ={}, cwd=REPO, backend=ApiBackend.BEDROCK),
        settings,
    )

    assert isinstance(result, Plan), result
    assert [s.api_backend for s in seen] == [ApiBackend.BEDROCK]


def test_contract_for_gets_the_kinds_own_harness_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[HarnessSettings | None] = []

    def recording(
        config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        del config, settings
        seen.append(harness_settings)
        return ResolvingHarness.contract

    _patch_contract_for(monkeypatch, recording)
    mine, other = HarnessSettings.model_construct(), HarnessSettings.model_construct()
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        [fake_task(tmp_path / "tasks", agent=_OTHER_AGENT)],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO),
        settings=Settings(anthropic_api_key="test-key"),
        harness_settings={FAKE_KIND: mine, "another-kind": other},
        run_id="2026-03-05_10-00-00",
        created_at=datetime(2026, 3, 5, 10, 0, tzinfo=UTC),
    )

    assert isinstance(result, Plan), result
    assert len(seen) == 1
    assert seen[0] is mine


def test_a_value_error_from_contract_for_refuses_only_that_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refusing(
        config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        del settings, harness_settings
        if config.model == RESOLVED_MODEL:
            raise ValueError("not this config")
        return ResolvingHarness.contract

    _patch_contract_for(monkeypatch, refusing)
    files = [
        fake_task(tmp_path / "tasks", task_id="refused", agent=_RESOLVED_AGENT),
        fake_task(tmp_path / "tasks", task_id="planned", agent=_OTHER_AGENT),
    ]
    plan = compile_fake(files, refusals_as_rows=True)

    resolved = [entry for entry in plan.tasks if entry.task is not None]
    refused = [entry for entry in plan.tasks if entry.task is None]
    assert [entry.key.task_id for entry in resolved] == ["planned"]
    assert len(refused) == 1
    assert refused[0].load_error is not None
    assert "not this config" in refused[0].load_error


def test_a_resolution_that_breaks_a_rule_stops_the_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    widened = ResolvingHarness.contract.model_copy(
        update={"credential_variables": (*ResolvingHarness.contract.credential_variables, "FAKE_EXTRA_KEY")}
    )
    _patch_contract_for(monkeypatch, lambda config, settings, harness_settings: widened)

    with pytest.raises(HarnessRegistryError, match=FAKE_KIND):
        compile_fake([fake_task(tmp_path / "tasks", agent=_RESOLVED_AGENT)])

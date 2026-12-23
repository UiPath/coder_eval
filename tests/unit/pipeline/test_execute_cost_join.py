"""`execute()` is the call site of the LiteLLM actual-cost join (ADR 0008).

The whole execute phase runs over the fake CLI, with the route patched to a
gateway and the nonce fixed, so the tag the proxy would log is known in advance.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker_proc import write_env_file
from coder_eval.grading.live_cases import trajectory_of
from coder_eval.harness.launch import launch_spec
from coder_eval.kernel.cost_tag import CostTag
from coder_eval.pipeline.execute import ExecutedReplicate, execute, finalize
from coder_eval.pipeline.execute_records import joined_cost
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import ROWS_JSONL
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import Cost, Outcome, ReplicateKey, Usage
from coder_eval.schema.records.extension import TurnEntry, with_extension
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import Plan, Routes
from coder_eval.schema.records.views import trajectory_extension, turn_entries
from coder_eval.schema.settings import Settings
from coder_eval.testing.conformance import read_audit
from coder_eval_claude.launch import overlay
from tests.unit.harness.conftest import install_fake
from tests.unit.harness.fake_harness import TagEchoingHarness
from tests.unit.harness.fake_simulator import ScriptedGrader, ScriptedUserSimulator
from tests.unit.pipeline.conftest import SIMULATION, compile_fake, fake_environ, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind")

NONCE = "0123abcd"
RUN_ID = "2026-03-05_10-00-00"


def _gateway_plan(tmp_path: Path) -> Plan:
    plan = compile_fake([fake_task(tmp_path / "tasks")])
    entry = plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
    return plan.model_copy(update={"tasks": [entry]})


def _row(turn: int, attempt: int, cost: float, **extra: Any) -> str:
    record = {
        "run_id": RUN_ID,
        "key": "default/fake_task/0",
        "nonce": NONCE,
        "turn": turn,
        "attempt": attempt,
        "cost": cost,
        **extra,
    }
    return json.dumps(record)


async def _execute(
    tmp_path: Path, plan: Plan, *, cost_log: Path | None, scenario: str = "clean"
) -> tuple[RunStore, ExecutedReplicate]:
    fake_dir = tmp_path / "fake-bin"
    install_fake(fake_dir, scenario)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        plan.tasks[0],
        session=Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"),
            settings=Settings(litellm_cost_log=str(cost_log) if cost_log is not None else None),
            host_home=tmp_path / "home",
        ),
        store=store,
        nonce_factory=lambda _bytes: NONCE,
    )
    await finalize(
        executed.env, plan.tasks[0].key, store=store, preservation=plan.tasks[0].preservation, keep=frozenset()
    )
    return store, executed


def _last_row(store: RunStore) -> RowSummary:
    lines = (store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()
    return RowSummary.model_validate_json(lines[-1])


async def test_noop_off_litellm_route(tmp_path: Path) -> None:
    """No gateway, no nonce and no join: the record keeps the harness's own pricing."""
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.09) + "\n", encoding="utf-8")
    _, executed = await _execute(tmp_path, compile_fake([fake_task(tmp_path / "tasks")]), cost_log=log)
    assert executed.execution.identity.execution_nonce is None
    assert executed.execution.cost.source != "proxy_actual"


async def test_joins_on_litellm_route(tmp_path: Path) -> None:
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.09, cache_read=5) + "\n", encoding="utf-8")
    store, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log)
    assert executed.execution.identity.execution_nonce == NONCE
    assert (executed.execution.cost.source, executed.execution.cost.usd) == ("proxy_actual", pytest.approx(0.09))
    assert executed.trajectory is not None
    entry = turn_entries(executed.trajectory)[0]
    assert entry.provider_calls is not None
    assert entry.provider_calls[0].usage.cache_read == 5
    assert _last_row(store).agent_cost_usd == pytest.approx(0.09)


async def test_an_unreadable_cost_log_keeps_the_estimate_and_the_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def denied(_path: object) -> list[object]:
        raise PermissionError("denied")

    monkeypatch.setattr("coder_eval.pipeline.execute_records.load_cost_records", denied)
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.09) + "\n", encoding="utf-8")
    _, static = await _execute(tmp_path / "static", _gateway_plan(tmp_path / "static"), cost_log=None)
    with caplog.at_level(logging.ERROR):
        _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log)
    assert executed.execution.outcome is Outcome.COMPLETED
    assert executed.trajectory is not None
    assert executed.execution.cost == static.execution.cost
    assert executed.execution.cost.source != "proxy_actual"
    assert "could not be read" in caplog.text


async def test_join_never_raises_on_bad_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.09, output="many") + "\n", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log)
    assert executed.execution.cost.source != "proxy_actual"
    malformed = [record for record in caplog.records if "malformed row" in record.getMessage()]
    assert malformed
    assert malformed[0].exc_info is not None


async def test_run_total_rederives_from_actual_after_join(tmp_path: Path) -> None:
    """Two attempts, each credited with its own call: the record's total is their sum."""
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.03) + "\n" + _row(1, 2, 0.05) + "\n", encoding="utf-8")
    _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log, scenario="crash_then_clean")
    assert executed.trajectory is not None
    assert [entry.attempt for entry in turn_entries(executed.trajectory)] == [1, 2]
    assert executed.execution.cost.usd == pytest.approx(0.08)


async def test_an_empty_log_keeps_the_estimate(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    log = tmp_path / "costs.jsonl"
    log.write_text("", encoding="utf-8")
    with caplog.at_level(logging.INFO):
        _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log)
    assert executed.execution.cost.source != "proxy_actual"
    assert "credited no turn" in caplog.text


async def test_spend_that_matched_no_turn_keeps_the_estimate_and_marks_it_incomplete(tmp_path: Path) -> None:
    """The orphan's spend is not booked, so the static estimate that stays is a floor (ADR 0008)."""
    estimate = Cost(usd=0.5, source="rate_card")
    base = trajectory_of([])
    extension = trajectory_extension(base)
    assert extension is not None
    entry = TurnEntry(turn=1, attempt=1, outcome=Outcome.COMPLETED, usage=Usage(uncached_input=100), cost=estimate)
    trajectory = base.model_copy(
        update={"extra": with_extension(None, extension.model_copy(update={"turns": [entry], "cost": estimate}))}
    )
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(7, 1, 0.09) + "\n", encoding="utf-8")
    key = ReplicateKey(variant_id="default", task_id="fake_task", replicate=0)
    kept, cost = await joined_cost(
        trajectory, run_id=RUN_ID, key=key, nonce=NONCE, settings=Settings(litellm_cost_log=str(log))
    )
    assert kept is trajectory
    assert (cost.usd, cost.source, cost.complete) == (0.5, "rate_card", False)


async def test_a_row_of_another_nonce_credits_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    log = tmp_path / "costs.jsonl"
    log.write_text(_row(1, 1, 0.09).replace(NONCE, "ffffffff") + "\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=log)
    assert executed.execution.cost.source != "proxy_actual"
    assert "other nonce" in caplog.text


async def test_a_gateway_without_a_cost_log_still_tags_and_prices_statically(tmp_path: Path) -> None:
    _, executed = await _execute(tmp_path, _gateway_plan(tmp_path), cost_log=None)
    assert executed.execution.identity.execution_nonce == NONCE
    assert executed.execution.cost.source in {"rate_card", "none"}


def test_the_claude_header_line_passes_the_docker_env_file(tmp_path: Path) -> None:
    """`--env-file` refuses a newline; the tagged Claude overlay is written by the real writer."""
    plan = compile_fake([fake_task(tmp_path / "tasks", agent={"type": "claude-code"})])
    entry = plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
    build = WorkspaceBuild(root=PurePosixPath("/work"), scratch=PurePosixPath("/scratch"), ignore=frozenset())
    tag = CostTag(RUN_ID, entry.key, NONCE, 1, 1)
    spec = launch_spec(entry, build, prompt="go", settings=Settings(), isolation="container", cost_tag=tag)
    written = write_env_file(overlay(spec), tmp_path / "env")
    lines = written.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("ANTHROPIC_CUSTOM_HEADERS=")] == [
        f"ANTHROPIC_CUSTOM_HEADERS=x-ce-cost: run={RUN_ID};key=default/fake_task/0;nonce={NONCE};turn=1;attempt=1"
    ]


async def test_every_dialog_turn_sends_its_own_turn_number(tmp_path: Path, fake_kind: Callable[[str], None]) -> None:
    fake_kind("TagEchoingHarness")
    TagEchoingHarness.specs.clear()
    plan = compile_fake([fake_task(tmp_path / "tasks", simulation=SIMULATION)])
    entry = plan.tasks[0].model_copy(update={"routes": Routes(agent=LiteLLMRoute())})
    plan = plan.model_copy(update={"tasks": [entry]})
    fake_dir = tmp_path / "fake-bin"
    install_fake(fake_dir, "clean")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        entry,
        session=Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
        ),
        store=store,
        nonce_factory=lambda _bytes: NONCE,
        simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
        grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
    )
    await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
    tags = [spec.cost_tag for spec in TagEchoingHarness.specs]
    assert [(tag.turn, tag.attempt) for tag in tags if tag is not None] == [(1, 1), (2, 1)]
    assert read_audit(fake_dir).env["ANTHROPIC_CUSTOM_HEADERS"].endswith(f"nonce={NONCE};turn=2;attempt=1")


@pytest.mark.parametrize(("simulation", "dialog"), [(SIMULATION, [True, True]), (None, [False])])
async def test_a_spec_is_a_dialog_turn_only_when_a_simulated_user_drives_the_task(
    tmp_path: Path, fake_kind: Callable[[str], None], simulation: dict[str, Any] | None, dialog: list[bool]
) -> None:
    fake_kind("TagEchoingHarness")
    TagEchoingHarness.specs.clear()
    plan = compile_fake([fake_task(tmp_path / "tasks", simulation=simulation)])
    entry = plan.tasks[0]
    fake_dir = tmp_path / "fake-bin"
    install_fake(fake_dir, "clean")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    executed = await execute(
        entry,
        session=Session.from_environ(
            fake_environ(fake_dir, tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
        ),
        store=store,
        simulator_factory=lambda _plan, _session: ScriptedUserSimulator(["and again"]),
        grader_for=lambda _env, _build, _snapshot: ScriptedGrader(),
    )
    await finalize(executed.env, entry.key, store=store, preservation=entry.preservation, keep=frozenset())
    assert [spec.dialog for spec in TagEchoingHarness.specs] == dialog

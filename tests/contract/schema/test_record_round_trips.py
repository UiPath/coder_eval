"""Every record file round-trips, refuses an unknown major, refuses a stray key and is frozen."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, JsonValue, ValidationError

import coder_eval.schema.records
from coder_eval.pipeline.legacy.execution import execution_record
from coder_eval.schema.inputs.criteria import ClassificationMatchCriterion, RunCommandCriterion
from coder_eval.schema.inputs.harness_contract import TimingBasis
from coder_eval.schema.records.common import (
    PRICED_BUCKETS,
    Cost,
    ErrorCategory,
    FailureBoundary,
    Measured,
    Outcome,
    Reconciliation,
    ReplicateKey,
    Timing,
    Unmeasured,
    Usage,
    reports_tokens,
    score_value,
)
from coder_eval.schema.records.execution import (
    CommandResult,
    DialogInfo,
    EarlyStopInfo,
    EnvironmentInfo,
    ExecutionError,
    ExecutionRecord,
    Identity,
    PhaseTiming,
    Versions,
    WorkspaceInfo,
)
from coder_eval.schema.records.extension import (
    Applied,
    Block,
    HarnessInfo,
    HarnessRef,
    ProviderRetry,
    Requested,
    SimulatorInfo,
    TrajectoryExtension,
    TurnEntry,
)
from coder_eval.schema.records.grade import (
    PLUGIN_DATA_MAX_LEVELS,
    ClassificationDetail,
    CommandDetail,
    Gate,
    Grade,
    Grader,
    Integrity,
    JudgeDetail,
    PluginDetail,
)
from coder_eval.schema.records.grade import CriterionResult as GradeCriterionResult
from coder_eval.schema.records.index import IterationDigest, RowSummary, RunIndex, Tallies, Tally
from coder_eval.schema.records.plan import (
    IgnoredInput,
    ImageRef,
    LineageEntry,
    Plan,
    Routes,
    StagedPlugins,
    TaskPlan,
    plan_digest,
)
from coder_eval.schema.records.suite import SuiteVerdict
from coder_eval.schema.status import FinalStatus
from tests import factories


def _full_execution() -> ExecutionRecord:
    return factories.execution(
        outcome=Outcome.STOPPED_EARLY,
        error=ExecutionError(
            category=ErrorCategory.AGENT_CRASH,
            message="boom",
            retryable=True,
            component="runner",
            attempt=2,
            exception_type="RuntimeError",
            stack_trace="Traceback…",
            stdout_tail="out",
            stderr_tail="err",
            error_tip="retry it",
            retry_delay_seconds=1.5,
            disk_usage_gb=1.0,
            memory_usage_gb=2.0,
            occurred_at=factories.T0,
        ),
        log_tail="…",
        started_at=factories.T0,
        ended_at=factories.T0,
        timing=PhaseTiming(setup_ms=1.0, agent_ms=2.0, teardown_ms=3.0, total_ms=6.0),
        environment=EnvironmentInfo(
            kind="docker",
            isolation="container",
            image="coder-eval-agent:1.0",
            image_digest="sha256:abc",
            user="root",
            versions=Versions(
                coder_eval="1.0.0",
                python="3.13.11",
                harness_cli="2.1.0",
                git_commit="abc123",
                skills_git_commit="def456",
                tool_plugins={"uipath": "1.0"},
                packages={"uv": "0.9"},
                installed_tools={"@uipath/uipath-typescript": "1.6.2"},
            ),
            reported={"pi_session_id": "s1", "codex_wire_api": True, "aws_region": None},
        ),
        harness=HarnessInfo(
            kind="claude-code",
            version="2.1.0",
            requested=Requested(model="haiku", allowed_tools=["Read"], skills_offered=["s"]),
            applied=Applied(
                model="haiku",
                skills_listed=["s"],
                tools_listed=["Bash", "Read"],
                system_prompt_semantics="append",
                launch_options={"cwd": "/w"},
            ),
        ),
        pre_run=[CommandResult(command="echo hi", exit_code=0, stdout="hi", duration_ms=1.0)],
        post_run=[CommandResult(command="echo bye", exit_code=1, stderr="no", error="failed")],
        early_stop=EarlyStopInfo(
            reason="criterion_failed",
            deciding_criterion_type="file_exists",
            deciding_criterion_description="the file",
            armed_criteria=["file_exists: the file"],
            sdk_turn_index=1,
            tool_call_index=2,
            elapsed_seconds=3.5,
            tool_calls_remaining_at_stop=8,
            gate_threshold=0.9,
        ),
        dialog=DialogInfo(
            n_trials=2,
            trial_index=1,
            total_turns=3,
            stop_reason="stop_token",
            simulator_model="haiku",
            simulator_usage=Usage(uncached_input=1, output=2),
            simulator_failures=0,
            cost=Cost(usd=0.01, source="rate_card"),
        ),
        workspace=WorkspaceInfo(
            path="/w",
            snapshot_ref="snap",
            tree_digest="sha256:def",
            changed_files=3,
            plugin_root="/opt/coder-eval/scratch/plugins",
        ),
        model_turns=4,
        usage=Usage(uncached_input=1, output=2, cache_creation=3, cache_read=4, reasoning=5),
        cost=Cost(usd=0.5, source="native", complete=False, provider_call_id="gen-1"),
    )


def _full_grade() -> Grade:
    return factories.grade(
        grader=Grader(
            where="environment",
            trigger="evaluate",
            workspace="snapshot",
            success_criteria=[
                RunCommandCriterion(description="the command", command="true", suite_thresholds={"mean": 0.5}),
                ClassificationMatchCriterion(
                    description="the label", path="out.txt", expected_label="b", allowed_labels=["a", "b"]
                ),
            ],
        ),
        duration_ms=10.0,
        integrity=Integrity(toolset="grader_layer", changed_outside_workspace=["/etc/hosts"]),
        criteria=[
            GradeCriterionResult(
                type="llm_judge",
                description="is it good",
                weight=1.0,
                pass_threshold=0.9,
                gating=True,
                score=Measured(value=0.95),
                passed=True,
                status="evaluated",
                details="looks good",
                detail=JudgeDetail(
                    findings=["a"],
                    transcript_file="judge/1-1.yaml",
                ),
                usage=Usage(output=1),
                cost=Cost(usd=0.1, source="native"),
                duration_ms=5.0,
            ),
            GradeCriterionResult(
                type="classification_match",
                description="the label",
                weight=0.0,
                pass_threshold=1.0,
                gating=False,
                score=Unmeasured(),
                status="not_evaluated",
                detail=ClassificationDetail(observed_label="a", expected_label="b"),
            ),
        ],
        diagnostics=[
            GradeCriterionResult(
                type="run_command",
                description="the command",
                weight=0.0,
                pass_threshold=1.0,
                gating=False,
                score=Measured(value=0.0),
                passed=False,
                status="error",
                error="exit 1",
                detail=CommandDetail(exit_code=1, stdout_tail="o", stderr_tail="e"),
            )
        ],
        reference_similarity=Measured(value=0.25),
    )


def _full_plan() -> Plan:
    return factories.plan(
        tasks=[
            factories.task_plan(
                authored={"task_id": "smoke"},
                source_yaml="task_id: smoke\n",
                source_file="tasks/smoke.yaml",
                lineage={"agent.model": LineageEntry(value="haiku", source="variant", source_detail="v1")},
                routes=Routes(),
                staged_plugins=StagedPlugins(sources=["/p"], skills_offered=["s"], digests={"s": "sha256:1"}),
                template_digest="sha256:2",
                image=ImageRef(name="coder-eval-agent:1.0", digest="sha256:abc"),
                tags=["smoke"],
                task_path="tasks/smoke.yaml",
                preservation="MOVE_ON_WRITE",
                ignored=[IgnoredInput(path="max_iterations", value=2, layer="task", reason="It has no effect.")],
            )
        ],
        max_parallel=4,
    )


def _full_index() -> RunIndex:
    row = RowSummary(
        key=factories.KEY,
        row_id="r1",
        suite_id="s1",
        category="succeeded",
        outcome=Outcome.COMPLETED,
        harness_kind="claude-code",
        harness_version="2.1.0",
        quarantine=None,
        task_id="smoke",
        variant_id="default",
        replicate_index=0,
        status=FinalStatus.SUCCESS,
        weighted_score=Measured(value=1.0),
        duration=1.5,
        iteration_count=1,
        tags=["smoke"],
        iterations=[
            IterationDigest(iteration=1, duration_seconds=1.0, command_count=2, assistant_turn_count=3, crashed=False)
        ],
    )
    return RunIndex(
        run_id="2026-03-01_10-00-00",
        experiment_id="default",
        created_at=factories.T0,
        plan_digest="0" * 64,
        rows=[row],
        tallies=Tallies(
            run=Tally(rows=1, succeeded=1, measured=1, graded=1, pass_rate=Measured(value=1.0)),
            by_variant_suite={
                "default/s1": Tally(
                    rows=1,
                    succeeded=1,
                    graded=1,
                    suite=SuiteVerdict(passed=False, not_evaluated_reason="the graded rows ran different criteria"),
                )
            },
        ),
    )


def _full_trajectory():
    return factories.trajectory(
        [factories.user_step(1, 1), factories.tool_step(2, 1)],
        timing_basis=TimingBasis.CLI_EPOCH_MS,
        reconciliation=Reconciliation(uncached_input=0, output=0, cache_creation=0, cache_read=0, note="none"),
        turns=[
            factories.turn_entry(
                1,
                attempt=2,
                started_at=factories.T0,
                ended_at=factories.T0,
                outcome=Outcome.CRASHED,
                stop_reason="end_turn",
                error="boom",
                usage=Usage(output=1),
                cost=Cost(usd=0.1, source="native"),
                timing=Timing(head_ms=1.0, generation_ms=2.0, tool_ms=3.0, tail_ms=4.0),
                model="haiku",
                result_subtype="error_during_execution",
                is_error=True,
                agent_output="text",
            )
        ],
    )


RECORDS: dict[str, Any] = {
    "plan": _full_plan(),
    "execution": _full_execution(),
    "grade": _full_grade(),
    "index": _full_index(),
}


@pytest.mark.parametrize("name", sorted(RECORDS), ids=sorted(RECORDS))
def test_a_fully_populated_record_round_trips(name: str) -> None:
    record = RECORDS[name]
    assert type(record).model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize("name", sorted(RECORDS), ids=sorted(RECORDS))
def test_a_future_major_is_refused(name: str) -> None:
    record = RECORDS[name]
    payload = record.model_dump(mode="json") | {"schema_version": "2"}
    with pytest.raises(ValidationError, match="schema_version"):
        type(record).model_validate(payload)


@pytest.mark.parametrize("name", sorted(RECORDS), ids=sorted(RECORDS))
def test_an_unknown_key_is_refused(name: str) -> None:
    record = RECORDS[name]
    with pytest.raises(ValidationError, match="not_a_field"):
        type(record).model_validate(record.model_dump(mode="json") | {"not_a_field": 1})


@pytest.mark.parametrize("name", sorted(RECORDS), ids=sorted(RECORDS))
def test_a_record_cannot_be_mutated(name: str) -> None:
    with pytest.raises(ValidationError, match="frozen"):
        RECORDS[name].schema_version = "2"


def test_a_grade_that_records_no_criteria_validates() -> None:
    """A migrated 0.12.7 grade has no criteria."""
    payload = _full_grade().model_dump(mode="json")
    del payload["grader"]["success_criteria"]
    assert Grade.model_validate(payload).grader.success_criteria is None


def test_the_trajectory_extension_round_trips_through_atif() -> None:
    trajectory = _full_trajectory()
    reloaded = type(trajectory).model_validate_json(trajectory.model_dump_json())
    assert reloaded == trajectory
    assert TrajectoryExtension.model_validate(reloaded.extra["coder_eval"]).turns[0].agent_output == "text"


def test_the_timing_basis_dumps_its_value() -> None:
    """A typed basis writes the same string the record carried as a literal."""
    payload = _full_trajectory().model_dump(mode="json")["extra"]["coder_eval"]
    assert payload["timing_basis"] == "cli_epoch_ms"
    assert TrajectoryExtension.model_validate(payload).timing_basis is TimingBasis.CLI_EPOCH_MS


def test_the_trajectory_extension_carries_the_same_major() -> None:
    assert TrajectoryExtension(harness=HarnessRef(kind="claude-code")).schema_version == "1"
    with pytest.raises(ValidationError, match="schema_version"):
        TrajectoryExtension.model_validate({"harness": {"kind": "x"}, "schema_version": "2"})


def test_a_score_outside_the_unit_interval_is_refused() -> None:
    for bad in (1.2, -0.1, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            Measured(value=bad)


@pytest.mark.parametrize(("weight", "gating"), [(1.0, False), (0.0, True)])
def test_a_criterion_result_whose_gating_disagrees_with_its_weight_is_refused(weight: float, gating: bool) -> None:
    """``gating`` IS ``weight > 0`` (the criterion's own rule); a result that says otherwise cannot exist."""
    with pytest.raises(ValidationError, match="disagrees with weight"):
        GradeCriterionResult(
            type="file_exists",
            description="x",
            weight=weight,
            pass_threshold=1.0,
            gating=gating,
            score=Unmeasured(),
            status="not_evaluated",
        )


def test_an_unmeasured_score_is_not_a_zero() -> None:
    assert score_value(Unmeasured()) is None
    assert score_value(Measured(value=0.0)) == 0.0


@pytest.mark.parametrize(
    ("usage", "billed", "prompt", "unreported", "traffic"),
    [
        (Usage(), (None, None, None, None), None, True, False),
        (Usage(reasoning=4), (None, None, None, None), None, True, False),
        (Usage(output=0), (None, 0, None, None), None, False, False),
        (Usage(uncached_input=3, output=7, cache_creation=0, cache_read=5, reasoning=2), (3, 7, 0, 5), 8, False, True),
    ],
    ids=["all-none", "reasoning-only", "a-zero", "mixed"],
)
def test_usage_methods_read_the_four_billed_buckets(
    usage: Usage, billed: tuple[int | None, ...], prompt: int | None, unreported: bool, traffic: bool
) -> None:
    assert usage.billed() == billed == tuple(getattr(usage, bucket) for bucket in PRICED_BUCKETS)
    assert usage.prompt_total() == prompt
    assert usage.is_unreported() is unreported
    assert reports_tokens(usage) is traffic


def test_a_score_is_discriminated_on_its_kind() -> None:
    payload = _full_index().model_dump(mode="json")
    assert payload["rows"][0]["weighted_score"] == {"kind": "measured", "value": 1.0}


def test_a_part_is_frozen_too() -> None:
    gate = Gate(kind="all", passed=True, threshold=1.0)
    with pytest.raises(ValidationError, match="frozen"):
        gate.passed = False


def test_a_task_plan_needs_exactly_one_of_task_and_load_error() -> None:
    with pytest.raises(ValidationError, match="exactly one of task or load_error"):
        TaskPlan(
            key=factories.KEY,
            harness=HarnessRef(kind="claude-code"),
            preservation="NONE",
        )


def test_a_task_plan_ignores_nothing_by_default() -> None:
    assert factories.task_plan().ignored == []


def test_an_ignored_input_refuses_a_stray_key_and_an_assignment() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        IgnoredInput.model_validate({"path": "max_iterations", "reason": "r", "stray": 1})
    ignored = IgnoredInput(path="max_iterations", reason="r")
    with pytest.raises(ValidationError, match="frozen"):
        ignored.path = "llm_reviewer"


def test_a_block_keeps_its_own_thinking_text() -> None:
    block = Block(kind="thinking", sequence=0, signature="sig", content="the thought")
    assert Block.model_validate_json(block.model_dump_json()) == block


def test_a_simulator_info_round_trips() -> None:
    info = SimulatorInfo(model="haiku", input_tokens=1, output_tokens=2, stop_requested=False)
    assert SimulatorInfo.model_validate_json(info.model_dump_json()) == info


def test_a_simulator_info_with_failed_is_refused() -> None:
    """A failed simulator call writes no user step, so no record can say one failed (arch#dialog)."""
    with pytest.raises(ValidationError, match="failed"):
        SimulatorInfo.model_validate({"model": "haiku", "failed": False})


def test_an_execution_record_with_soft_targets_is_refused() -> None:
    """The field does not exist, and no upgrade code reads it."""
    dumped = factories.execution().model_dump(mode="json") | {"soft_targets": {"expected_commands": 3}}
    with pytest.raises(ValidationError, match="soft_targets"):
        ExecutionRecord.model_validate(dumped)


@pytest.mark.parametrize(
    ("row_tags", "task_tags", "shown"),
    [([], ["smoke"], []), (None, ["smoke"], ["smoke"]), (["old"], ["smoke"], ["old"])],
    ids=["an-empty-old-row-wins", "no-old-row-reads-the-task", "an-old-row-wins"],
)
def test_a_rows_tags_are_the_old_rows_when_migrate_kept_them(
    row_tags: list[str] | None, task_tags: list[str], shown: list[str]
) -> None:
    """``tags`` is set only by `migrate`, and an old row's empty list is a value."""
    entry = factories.task_plan(task=factories.task(tags=task_tags), load_error=None, tags=row_tags)
    assert entry.row_tags == shown


def test_a_load_error_entry_has_no_tags_and_runs_on_a_tempdir() -> None:
    entry = factories.task_plan(source_file="tasks/smoke.yaml")
    assert (entry.row_tags, entry.driver, entry.task_dir) == ([], "tempdir", Path("tasks"))
    assert entry.row_task_path == "tasks/smoke.yaml"


def test_a_task_plan_with_a_driver_is_refused() -> None:
    """The driver is read off the task."""
    dumped = factories.task_plan().model_dump(mode="json") | {"driver": "docker"}
    with pytest.raises(ValidationError, match="driver"):
        TaskPlan.model_validate(dumped)


def test_the_harness_info_round_trips_with_the_ref_fields_first() -> None:
    info = HarnessInfo(kind="claude-code", version="2.1.0", requested=Requested(model="haiku"))
    dumped = info.model_dump_json()
    assert HarnessInfo.model_validate_json(dumped) == info
    assert list(info.model_dump())[:3] == list(HarnessRef.model_fields) == ["kind", "version", "contract"]


def test_every_record_root_declares_a_version() -> None:
    for record in RECORDS.values():
        assert isinstance(record, BaseModel)
        assert record.schema_version == "1"


def test_a_turn_entry_round_trips() -> None:
    entry = TurnEntry(turn=1, outcome=Outcome.TIMEOUT)
    assert TurnEntry.model_validate_json(entry.model_dump_json()) == entry


@pytest.mark.parametrize("outcome", [Outcome.BUILD_FAILED, Outcome.ENDED_BEFORE_FIRST_TURN])
def test_an_attempt_row_refuses_an_outcome_only_a_phase_has(outcome: Outcome) -> None:
    with pytest.raises(ValidationError, match="outcome"):
        TurnEntry(turn=1, outcome=outcome)


def test_an_execution_written_with_attempts_is_refused() -> None:
    """The attempts are the trajectory's turn entries and the stream's ``attempt_ended`` lines."""
    written = _full_execution().model_dump(mode="json")
    written["attempts"] = []
    with pytest.raises(ValidationError, match="attempts"):
        ExecutionRecord.model_validate(written)


def test_an_execution_error_written_with_a_kind_is_refused() -> None:
    """``category`` names the agent error; a record written before the attempt outcome is refused."""
    with pytest.raises(ValidationError, match="kind"):
        ExecutionError.model_validate({"kind": "agent_auth_error", "message": "401"})


def test_a_provider_retry_takes_the_category_value() -> None:
    retry = ProviderRetry.model_validate({"kind": "agent_rate_limit", "message": "slow down"})
    assert retry.kind is ErrorCategory.AGENT_RATE_LIMIT
    with pytest.raises(ValidationError, match="kind"):
        ProviderRetry.model_validate({"kind": "RATE_LIMIT", "message": "slow down"})


def test_a_completed_entry_may_carry_the_tool_call_cap_latched_on_its_last_line() -> None:
    """The latch on the fact that ended the attempt leaves it COMPLETED.

    It is the latched-stop row of arch#turn-runner.
    """
    entry = TurnEntry(turn=1, outcome=Outcome.COMPLETED, hit_tool_call_cap=True)
    assert TurnEntry.model_validate_json(entry.model_dump_json()) == entry


def test_a_turn_entry_written_with_a_status_is_refused() -> None:
    """A trajectory written before the attempt outcome is refused, not upgraded."""
    with pytest.raises(ValidationError, match="status"):
        TurnEntry.model_validate({"turn": 1, "status": "completed"})


def test_two_equal_plans_hash_equal() -> None:
    assert plan_digest(_full_plan()) == plan_digest(_full_plan())


def test_one_changed_field_changes_the_digest() -> None:
    changed = _full_plan().model_copy(update={"max_parallel": 8})
    assert plan_digest(_full_plan()) != plan_digest(changed)


def test_the_digest_is_a_sha256_hex() -> None:
    digest = plan_digest(_full_plan())
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")


def _record_models() -> list[type[BaseModel]]:
    """Every Pydantic model defined under ``schema/records``, except the vendored ATIF schema."""
    package = Path(coder_eval.schema.records.__file__).parent
    models: list[type[BaseModel]] = []
    for path in sorted(package.glob("*.py")):
        if path.stem in {"__init__", "atif"}:
            continue
        module = importlib.import_module(f"coder_eval.schema.records.{path.stem}")
        models += [
            value
            for value in vars(module).values()
            if isinstance(value, type) and issubclass(value, BaseModel) and value.__module__ == module.__name__
        ]
    return models


@pytest.mark.parametrize("model", _record_models(), ids=lambda model: f"{model.__module__}.{model.__name__}")
def test_every_record_model_is_frozen_and_closed(model: type[BaseModel]) -> None:
    assert model.model_config.get("frozen") is True
    expected = "allow" if model.__name__ == "RunnerLine" else "forbid"
    assert model.model_config.get("extra") == expected


def test_an_execution_nonce_is_unset_unless_a_gateway_route_tagged_the_calls() -> None:
    identity = Identity(run_id="r", task_id="t", variant_id="default", replicate=0)
    assert identity.execution_nonce is None
    tagged = identity.model_copy(update={"execution_nonce": "0123abcd"})
    assert Identity.model_validate_json(tagged.model_dump_json()).execution_nonce == "0123abcd"


def test_a_migrated_execution_carries_no_nonce() -> None:
    """0.12.7 sends no tag, so a record rebuilt from an old ``task.json`` has nothing to join."""
    key = ReplicateKey(variant_id="default", task_id="t", replicate=0)
    record = execution_record({}, row={}, key=key, run_id="r", environment={}, task=None)
    assert record.identity.execution_nonce is None


@pytest.mark.parametrize("boundary", list(FailureBoundary))
def test_an_execution_error_round_trips_each_boundary(boundary: FailureBoundary) -> None:
    error = ExecutionError(category=ErrorCategory.UNKNOWN, boundary=boundary, message="x")
    assert ExecutionError.model_validate_json(error.model_dump_json()).boundary is boundary


def test_an_unknown_boundary_is_refused() -> None:
    with pytest.raises(ValidationError, match="boundary"):
        ExecutionError.model_validate({"message": "x", "boundary": "weather"})


def test_a_migrated_execution_error_carries_no_boundary() -> None:
    """0.12.7 never classifies whose fault a failure was; a guess would be a fabrication (R04)."""
    key = ReplicateKey(variant_id="default", task_id="t", replicate=0)
    record = execution_record(
        {"error_details": {"error_category": "agent_crash", "error_message": "boom"}},
        row={},
        key=key,
        run_id="r",
        environment={},
        task=None,
    )
    assert record.error is not None
    assert (record.error.category, record.error.boundary) == (ErrorCategory.AGENT_CRASH, None)


def test_a_plugin_detail_round_trips_its_own_json() -> None:
    detail = PluginDetail(
        data={"case": "c1", "files": {"a.json": "ab12"}, "seconds": 1.5, "absent": None, "n": [1, True]}
    )
    graded = GradeCriterionResult(
        type="demo",
        description="d",
        weight=1.0,
        pass_threshold=0.9,
        gating=True,
        score=Measured(value=1.0),
        status="evaluated",
        detail=detail,
    )
    assert GradeCriterionResult.model_validate_json(graded.model_dump_json()).detail == detail


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1, 2}, object()], ids=["nan", "inf", "set", "object"])
def test_a_plugin_detail_refuses_a_value_that_json_cannot_hold(value: object) -> None:
    """A NaN is written as ``null``, so the line that is read back would not be the one that was graded."""
    with pytest.raises(ValidationError):
        PluginDetail(data={"x": value})  # type: ignore[dict-item]


def _nested(levels: int) -> dict[str, JsonValue]:
    value: JsonValue = 1
    for _ in range(levels - 1):
        value = [value]
    return {"x": value}


@pytest.mark.parametrize("place", ["criteria", "diagnostics"])
def test_the_deepest_plugin_detail_that_is_accepted_is_read_back(place: str) -> None:
    outcome = GradeCriterionResult(
        type="demo",
        description="d",
        weight=1.0,
        pass_threshold=0.9,
        gating=True,
        score=Measured(value=1.0),
        status="evaluated",
        detail=PluginDetail(data=_nested(PLUGIN_DATA_MAX_LEVELS)),
    )
    graded = factories.grade(**{place: [outcome]})
    assert Grade.model_validate_json(graded.model_dump_json()) == graded


def test_a_plugin_detail_too_deep_to_read_back_is_refused() -> None:
    """The reader takes a line it cannot parse for a torn one, so an earlier verdict would stay current."""
    with pytest.raises(ValidationError, match="nests more than"):
        PluginDetail(data=_nested(PLUGIN_DATA_MAX_LEVELS + 1))


def test_text_that_utf_8_cannot_hold_does_not_lose_the_grade() -> None:
    """An agent can write a lone surrogate, and a check can copy it into any text of its result."""
    bad = "x\udcff"
    for detail in (
        PluginDetail(data={bad: [bad, {"deep": bad}]}),
        JudgeDetail(findings=[bad]),
        ClassificationDetail(observed_label=bad, expected_label="a"),
        CommandDetail(stdout_tail=bad, stderr_tail=bad),
    ):
        graded = GradeCriterionResult(
            type="demo",
            description="d",
            weight=1.0,
            pass_threshold=0.9,
            gating=True,
            score=Measured(value=1.0),
            status="error",
            details=bad,
            error=bad,
            detail=detail,
        )
        assert GradeCriterionResult.model_validate_json(graded.model_dump_json()) == graded
        assert (graded.details, graded.error) == ("x\\udcff", "x\\udcff")
    assert len(PluginDetail(data={f"x{chr(code)}": code for code in (0xDCFE, 0xDCFF)}).data) == 2

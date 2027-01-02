"""``legacy_row`` and ``bridge_fields``: the old ``run.json`` keys the Evalboard reads."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.bridge import (
    LEGACY_RATES,
    LEGACY_TALLY_FIELDS,
    SCORE_FIELDS,
    bridge_fields,
    legacy_duration,
    legacy_row,
    run_elapsed_seconds,
)
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.compat_values import LEGACY_ROUTE_KINDS
from coder_eval.pipeline.legacy.rollups import legacy_rollups
from coder_eval.resolve.plan import PlanOptions, compile_plan
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.experiment import ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.records.common import FailureBoundary, Measured, ReplicateKey, Score, Unmeasured, zulu
from coder_eval.schema.records.execution import Versions
from coder_eval.schema.records.grade import Grade, Grader
from coder_eval.schema.records.index import RowSummary, RunIndex, not_started_row, row_summary
from coder_eval.schema.records.plan import Plan, Routes, SkippedTask
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.tally import tallies
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus, report_bucket
from tests.factories import T0, execution, grade, plan, task_plan, trajectory, turn_entry
from tests.unit.resolve.conftest import default_experiment, write_task_yaml


EVALBOARD_SKILL = re.compile(r"(?:^|/)tasks/([^/]+)/")
"""Evalboard's ``deriveSkill`` pattern (``evalboard/lib/runs.ts``): the first match wins."""


def _row(**overrides: Any) -> RowSummary:
    return row_summary(Replicate(task_plan(), execution(), None, (grade(),))).model_copy(update=overrides)


def _index(*rows: RowSummary) -> RunIndex:
    return RunIndex(
        run_id="r",
        experiment_id="default",
        created_at=T0,
        plan_digest="d",
        rows=list(rows),
        tallies=tallies(list(rows)),
    )


def _fields(*rows: RowSummary, versions: Versions | None = None, **plan_overrides: Any) -> dict[str, Any]:
    return bridge_fields(_index(*rows), plan(**plan_overrides), [None] * len(rows), versions)


def bridge_keys() -> set[str]:
    """Every key `bridge_fields` adds to ``run.json``."""
    return set(_fields())


@pytest.mark.parametrize("name", SCORE_FIELDS)
@pytest.mark.parametrize(("score", "expected"), [(Measured(value=0.25), 0.25), (Unmeasured(), None)])
def test_a_row_score_is_a_number_or_null(name: str, score: Score, expected: float | None) -> None:
    ungraded = _row(status=FinalStatus.NOT_GRADED, category="ungraded", **{name: score})
    assert legacy_row(ungraded, None)[name] == expected


_UNMEASURED_FAIL = grade(weighted_score=Unmeasured(), verdict="FAIL")


@pytest.mark.parametrize(
    ("status", "last_grade"),
    [
        (FinalStatus.TIMEOUT, _UNMEASURED_FAIL),
        (FinalStatus.ERROR, _UNMEASURED_FAIL),
        (FinalStatus.TOKEN_BUDGET_EXCEEDED, _UNMEASURED_FAIL),
        (FinalStatus.ERROR, None),
        (FinalStatus.BUILD_FAILED, None),
    ],
    ids=["timeout", "crash", "token budget", "a crash with no grade", "a build failure with no grade"],
)
def test_a_row_with_no_measured_score_is_the_baseline_s_zero(status: FinalStatus, last_grade: Grade | None) -> None:
    """0.12.7 wrote 0.0 for such a row in a graded run; the typed row keeps Unmeasured."""
    category = report_bucket(status, boundary=None)
    row = _row(status=status, category=category, weighted_score=Unmeasured(), error_boundary=FailureBoundary.AGENT)
    assert legacy_row(row, last_grade)["weighted_score"] == 0.0
    assert row.weighted_score == Unmeasured()


@pytest.mark.parametrize(
    ("status", "last_grade"),
    [
        (
            FinalStatus.TIMEOUT,
            _UNMEASURED_FAIL.model_copy(update={"grader": Grader(where="host", trigger="migrate", workspace="path")}),
        ),
        (FinalStatus.ERROR, None),
        (FinalStatus.NOT_GRADED, _UNMEASURED_FAIL),
        (FinalStatus.NOT_GRADED, None),
    ],
    ids=[
        "a migrated grade keeps its old null",
        "a migrated crash with no grade",
        "an ungraded row with its empty grade",
        "an ungraded row",
    ],
)
def test_a_row_the_baseline_did_not_score_keeps_a_null_weighted_score(
    status: FinalStatus, last_grade: Grade | None
) -> None:
    row = _row(status=status, category=report_bucket(status, boundary=None), weighted_score=Unmeasured())
    assert legacy_row(row, last_grade)["weighted_score"] is None


def test_a_timed_out_row_with_a_measured_score_keeps_it() -> None:
    row = _row(status=FinalStatus.TIMEOUT, category="failed", weighted_score=Measured(value=0.4))
    assert legacy_row(row, grade(weighted_score=Measured(value=0.4), verdict="FAIL"))["weighted_score"] == 0.4


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (FinalStatus.MODEL_TURNS_EXHAUSTED, "MAX_TURNS_EXHAUSTED"),
        (FinalStatus.TOOL_CALLS_EXHAUSTED, "TOOL_CALLS_EXHAUSTED"),
        (FinalStatus.SUCCESS, "SUCCESS"),
    ],
)
def test_a_row_status_is_in_the_old_spelling(status: FinalStatus, expected: str) -> None:
    assert legacy_row(_row(status=status), None)["status"] == expected


def test_a_legacy_row_keeps_every_row_field_name() -> None:
    assert set(legacy_row(_row(), None)) == set(RowSummary.model_fields)


def test_a_run_grade_adds_its_wall_clock_to_the_duration() -> None:
    assert legacy_row(_row(duration=2.0), grade(duration_ms=500.0))["duration"] == 2.5


@pytest.mark.parametrize(
    ("row", "last_grade"),
    [
        (
            _row(duration=2.0),
            grade(duration_ms=500.0, grader=Grader(where="host", trigger="migrate", workspace="path")),
        ),
        (_row(duration=2.0), None),
        (_row(duration=None), grade(duration_ms=500.0)),
        (_row(duration=2.0), grade(duration_ms=None)),
    ],
    ids=["a migrated grade", "no grade", "no duration", "no grading time"],
)
def test_the_duration_is_unchanged_when_there_is_no_grading_to_add(row: RowSummary, last_grade: Grade | None) -> None:
    assert legacy_row(row, last_grade)["duration"] == row.duration


def test_without_an_infra_row_every_counter_is_the_tally_field_it_maps_to() -> None:
    rows = [_row(), not_started_row(task_plan())]
    fields = _fields(*rows)
    tally = _index(*rows).tallies.run
    assert {old: fields[old] for old in LEGACY_TALLY_FIELDS} == {
        old: getattr(tally, field) for old, field in LEGACY_TALLY_FIELDS.items()
    }


COUNTERS = ("tasks_run", "tasks_succeeded", "tasks_failed", "tasks_error", "tasks_not_graded", "tasks_graded")
"""The header counters that a row's category decides."""


def _infra(**overrides: Any) -> RowSummary:
    return _row(status=FinalStatus.ERROR, category="infra_error", error_boundary=FailureBoundary.SANDBOX, **overrides)


def test_an_infra_error_row_counts_as_an_error_in_the_header() -> None:
    rows = [_row(), _infra()]
    fields = _fields(*rows)
    assert {name: fields[name] for name in (*COUNTERS, "tasks_measured", *LEGACY_RATES)} == {
        "tasks_run": 2,
        "tasks_succeeded": 1,
        "tasks_failed": 0,
        "tasks_error": 1,
        "tasks_not_graded": 0,
        "tasks_graded": 2,
        "tasks_measured": sum(1 for row in rows if row.has_grade),
        "pass_rate": 0.5,
        "error_share": 0.5,
    }


@pytest.mark.parametrize("boundary", [None, *FailureBoundary])
@pytest.mark.parametrize("status", list(FinalStatus))
def test_the_header_counters_add_up_for_every_status_and_boundary(
    status: FinalStatus, boundary: FailureBoundary | None
) -> None:
    fields = _fields(
        _row(), _row(status=status, category=report_bucket(status, boundary=boundary), error_boundary=boundary)
    )
    buckets = ("tasks_succeeded", "tasks_failed", "tasks_error", "tasks_not_graded")
    assert fields["tasks_run"] == sum(fields[name] for name in buckets)
    assert fields["tasks_graded"] == fields["tasks_run"] - fields["tasks_not_graded"]


def test_an_all_infra_execute_run_reads_as_0_12_7_did() -> None:
    """0.12.7 counted an infra fault as a graded error, so a run of nothing else has no pass and all errors."""
    fields = _fields(_infra(has_grade=False), _infra(has_grade=False))
    assert {name: fields[name] for name in LEGACY_RATES} == {"pass_rate": 0.0, "error_share": 1.0}
    assert fields["tasks_measured"] == 0


_NOT_GRADED = {"status": FinalStatus.NOT_GRADED, "category": "ungraded", "weighted_score": Unmeasured()}


@pytest.mark.parametrize(
    ("first", "first_grade", "crash_grade", "measured", "pass_rate"),
    [
        ({}, grade(), None, 1, 0.5),
        (_NOT_GRADED, None, None, 0, None),
        (_NOT_GRADED, None, grade(weighted_score=Unmeasured(), verdict="FAIL"), 1, 0.0),
    ],
    ids=[
        "a success and a crash",
        "an ungraded row and a crash",
        "an ungraded row and a graded crash",
    ],
)
def test_the_run_header_and_the_variant_rollup_agree(
    first: dict[str, Any],
    first_grade: Grade | None,
    crash_grade: Grade | None,
    measured: int,
    pass_rate: float | None,
) -> None:
    """With one variant and one replicate per task, the two views count the same rows."""
    keys = [ReplicateKey(variant_id="default", task_id=task_id, replicate=0) for task_id in ("a", "b")]
    rows = [
        _row(key=keys[0], task_id="a", has_grade=first_grade is not None, **first),
        _infra(key=keys[1], task_id="b", has_grade=crash_grade is not None, weighted_score=Unmeasured()),
    ]
    grades = [first_grade, crash_grade]
    index, run_plan = _index(*rows), plan(tasks=[task_plan(key=key) for key in keys])
    header = bridge_fields(index, run_plan, grades, None)
    aggregate = legacy_rollups(index, run_plan, grades, lambda key: key.task_id).experiment["variant_aggregates"]
    names = (*COUNTERS, "tasks_measured", "pass_rate")
    assert {name: header[name] for name in names} == {name: aggregate["default"][name] for name in names}
    assert (header["tasks_error"], header["tasks_measured"], header["pass_rate"]) == (1, measured, pass_rate)


def test_an_unmeasured_rate_is_null_and_a_measured_one_a_number() -> None:
    assert {name: _fields()[name] for name in LEGACY_RATES} == {"pass_rate": None, "error_share": None}
    assert {name: _fields(_row())[name] for name in LEGACY_RATES} == {"pass_rate": 1.0, "error_share": 0.0}


def test_the_times_run_from_the_plan_to_the_last_execute_end() -> None:
    fields = _fields(_row(ended_at=T0 + timedelta(seconds=30)), _row(ended_at=T0 + timedelta(seconds=90)))
    assert fields["start_time"] == zulu(T0)
    assert fields["start_time"].endswith("Z")
    assert fields["end_time"] == zulu(T0 + timedelta(seconds=90))
    assert fields["total_duration_seconds"] == 90.0


def test_no_end_stamp_leaves_the_end_and_the_duration_null() -> None:
    fields = _fields(_row(ended_at=None), not_started_row(task_plan()))
    assert fields["start_time"] == zulu(T0)
    assert (fields["end_time"], fields["total_duration_seconds"]) == (None, None)


def test_an_end_before_the_start_gives_no_duration_never_a_negative_one() -> None:
    fields = _fields(_row(ended_at=T0 - timedelta(hours=7)))
    assert fields["end_time"] == zulu(T0 - timedelta(hours=7))
    assert fields["total_duration_seconds"] is None


def test_the_skipped_tasks_and_the_concurrency_come_from_the_plan() -> None:
    skipped = SkippedTask(path="tasks/x.yaml", reason="skip: true")
    fields = _fields(skipped=[skipped], max_parallel=4)
    assert fields["skipped_tasks"] == [{"path": "tasks/x.yaml", "reason": "skip: true"}]
    assert fields["max_parallel"] == 4


def test_no_versions_leave_the_environment_and_the_framework_null() -> None:
    fields = _fields(_row())
    assert (fields["environment_info"], fields["framework_version"]) == (None, None)


def test_the_versions_give_the_environment_and_the_framework() -> None:
    versions = Versions(coder_eval="1.0.0", git_commit="abc", packages={"uv": "0.8"})
    fields = _fields(_row(), versions=versions)
    assert fields["framework_version"] == "1.0.0"
    assert fields["environment_info"] == {"coder_eval": "1.0.0", "git_commit": "abc", "uv": "0.8"}


def test_a_grade_list_of_the_wrong_length_is_refused() -> None:
    with pytest.raises(ValueError, match="1 grades for 2 rows"):
        bridge_fields(_index(_row(), _row()), plan(), [None], None)


def test_a_task_result_says_if_its_zero_has_a_grade() -> None:
    """The Evalboard reads ``has_grade``: the 0.0 of a crash that nobody graded is no evidence."""
    crashes = [_infra(has_grade=has_grade, weighted_score=Unmeasured()) for has_grade in (True, False)]
    results = _fields(*crashes)["task_results"]
    assert [(result["weighted_score"], result["has_grade"]) for result in results] == [(0.0, True), (0.0, False)]


def test_the_task_results_follow_the_rows_and_their_grades() -> None:
    rows = [_row(duration=1.0), not_started_row(task_plan())]
    fields = bridge_fields(_index(*rows), plan(), [grade(duration_ms=250.0), None], None)
    assert [result["duration"] for result in fields["task_results"]] == [1.25, None]
    assert [result["status"] for result in fields["task_results"]] == ["SUCCESS", "NOT_GRADED"]


def test_no_bridge_key_is_a_run_index_field() -> None:
    """A new ``RunIndex`` field with an old name would be replaced by the merge in silence."""
    assert bridge_keys().isdisjoint(RunIndex.model_fields)


def test_every_backend_has_the_route_kind_0_12_7_recorded() -> None:
    assert set(LEGACY_ROUTE_KINDS) == set(ApiBackend)


def test_the_bridge_writes_the_route_kinds_0_12_7_recorded() -> None:
    routes = Routes(agent=DirectRoute(), judge=BedrockRoute(region="eu-north-1"), simulator=LiteLLMRoute())
    environment = task_json_view(Replicate(task_plan(routes=routes), execution(), None, (grade(),)))["environment_info"]
    assert {key: environment[key] for key in ("api_routing", "eval_routing", "simulator_routing")} == {
        "api_routing": "anthropic_direct",
        "eval_routing": "aws_bedrock",
        "simulator_routing": "litellm",
    }


def test_the_cli_version_reaches_the_environment_info() -> None:
    fields = _fields(_row(), versions=Versions(tool_plugins={"cli": "1.2.0"}))
    assert fields["environment_info"] == {"cli_version": "1.2.0", "tool_plugins": {}}


def test_the_image_versions_join_the_plugin_map_and_a_measured_plugin_wins() -> None:
    versions = Versions(
        coder_eval="1.0.0", tool_plugins={"admin-tool": "1"}, image_versions={"flow-sdk": "6.84.0", "admin-tool": "0"}
    )
    fields = _fields(_row(), versions=versions)
    assert fields["environment_info"]["tool_plugins"] == {"flow-sdk": "6.84.0", "admin-tool": "1"}


def test_the_image_versions_alone_are_the_plugin_map() -> None:
    fields = _fields(_row(), versions=Versions(coder_eval="1.0.0", image_versions={"flow-sdk": "6.84.0"}))
    assert fields["environment_info"]["tool_plugins"] == {"flow-sdk": "6.84.0"}


def test_the_bridge_task_path_still_gives_evalboard_the_skill(tmp_path: Path) -> None:
    """The bridge's ``task_path`` is absolute; the normal layout still names the skill."""
    (tmp_path / "tasks" / "my-skill").mkdir(parents=True)
    write_task_yaml(tmp_path / "tasks" / "my-skill", "t", agent={"type": "claude-code"})
    compiled = compile_plan(
        [Path("tasks/my-skill/t.yaml")],
        experiment=ExperimentDefinition(experiment_id="exp", variants=[ExperimentVariant(variant_id="v")]),
        default_experiment=default_experiment(),
        options=PlanOptions(cwd=tmp_path),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="r",
        created_at=T0,
    )
    assert isinstance(compiled, Plan)
    task_path = legacy_row(not_started_row(compiled.tasks[0]), None)["task_path"]
    assert Path(task_path).is_absolute()
    match = EVALBOARD_SKILL.search(task_path)
    assert match is not None
    assert match.group(1) == "my-skill"


def test_a_windows_task_path_reaches_the_evalboard_with_forward_slashes() -> None:
    """Evalboard's skill pattern splits on ``/`` only."""
    task_path = legacy_row(_row(task_path=r"C:\r\tasks\t\a.yaml"), None)["task_path"]
    assert task_path == "C:/r/tasks/t/a.yaml"
    assert EVALBOARD_SKILL.search(task_path) is not None


def test_a_row_with_no_task_path_keeps_it_null() -> None:
    assert legacy_row(_row(task_path=None), None)["task_path"] is None


def test_a_native_row_gives_the_evalboard_its_agent_time_and_variant() -> None:
    """The Evalboard (old PR 198) sums ``iterations[].duration_seconds`` as agent time and filters
    on ``variant_id``, so a native row carries both in its ``task_results`` entry."""
    turns = [turn_entry(1, duration_ms=1500.0), turn_entry(2, duration_ms=500.0)]
    row = row_summary(Replicate(task_plan(), execution(), trajectory(turns=turns), (grade(),)))
    out = legacy_row(row, None)
    assert [iteration["duration_seconds"] for iteration in out["iterations"]] == [1.5, 0.5]
    assert out["variant_id"] == row.variant_id == "default"


def test_the_task_results_carry_the_agent_setup_and_grading_time() -> None:
    """The 0.12.7 agent-setup and grading-time keys reach ``run.json`` under their own names, with no mapping."""
    turns = [turn_entry(1, duration_ms=1500.0), turn_entry(2, duration_ms=500.0)]
    row = row_summary(Replicate(task_plan(), execution(), trajectory(turns=turns), (grade(duration_ms=250.0),)))
    (result,) = bridge_fields(_index(row), plan(), [None], None)["task_results"]
    assert (result["agent_wall_ms"], result["setup_ms"], result["grading_ms"]) == (2000.0, None, 250.0)


def test_the_old_expected_turns_is_the_tool_call_target() -> None:
    """The 0.12.7 ``expected_turns`` counts visible tool calls, which the current records call
    ``expected_tool_calls``."""
    row = _row(
        expected_tool_calls=5, expected_tool_calls_overage=[7, 5], expected_turns=2, expected_turns_overage=[3, 2]
    )
    out = legacy_row(row, None)
    assert (out["expected_turns"], out["expected_turns_overage"]) == (5, [7, 5])
    assert out["expected_tool_calls"] == 5


def test_a_row_with_no_tool_call_target_keeps_its_own_expected_turns() -> None:
    """A migrated row holds the old target in ``expected_turns``, so the Evalboard keeps its number."""
    out = legacy_row(_row(expected_tool_calls=None, expected_turns=300, expected_turns_overage=[35, 20]), None)
    assert (out["expected_turns"], out["expected_turns_overage"]) == (300, [35, 20])


def test_the_expected_pair_never_mixes_its_sources() -> None:
    out = legacy_row(_row(expected_tool_calls=5, expected_tool_calls_overage=None, expected_turns_overage=[3, 2]), None)
    assert out["expected_turns_overage"] is None


def test_legacy_duration_adds_the_grading_unless_migrated() -> None:
    row = _row(duration=2.0000004)
    migrated = grade(duration_ms=500.0, grader=Grader(where="host", trigger="migrate", workspace="path"))
    assert legacy_duration(row, grade(duration_ms=500.0)) == 2.5
    assert legacy_duration(row, migrated) == legacy_duration(row, None) == 2.0
    assert legacy_duration(_row(duration=None), None) is None


def test_run_elapsed_seconds_is_the_header_duration() -> None:
    rows = (_row(ended_at=T0 + timedelta(seconds=30)), _row(ended_at=T0 + timedelta(seconds=90)), _row(ended_at=None))
    assert run_elapsed_seconds(_index(*rows)) == _fields(*rows)["total_duration_seconds"] == 90.0
    assert run_elapsed_seconds(_index(_row(ended_at=None))) is None

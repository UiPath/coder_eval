"""The write rules every record file follows on disk, and the field-walk sensors that hold them."""

from __future__ import annotations

import json
import typing
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, PlainSerializer
from pydantic.fields import FieldInfo

from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, Timing, round_ms, round_seconds, zulu
from coder_eval.schema.records.execution import ExecutionRecord, PhaseTiming
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    ObservationExtension,
    ToolCallExtension,
    TrajectoryExtension,
    TurnEntry,
    UserStepExtension,
    extension_of,
    with_extension,
)
from coder_eval.schema.records.grade import Grade, JudgeTranscript
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.steps import user_step_of
from coder_eval.schema.records.stream import StreamLine
from coder_eval.schema.records.views import CommandStatistics, SlowestCommand
from tests import factories
from tests.contract.schema.test_record_round_trips import RECORDS


_PLUS_TWO = timezone(timedelta(hours=2))


EXTENSION_ROOTS: tuple[type[BaseModel], ...] = (
    TrajectoryExtension,
    AgentStepExtension,
    UserStepExtension,
    ToolCallExtension,
    ObservationExtension,
)
RECORD_ROOTS: tuple[Any, ...] = (Plan, ExecutionRecord, Trajectory, Grade, RunIndex, RowSummary, StreamLine)


def _models(annotation: Any, seen: set[type[BaseModel]]) -> None:
    for argument in typing.get_args(annotation):
        _models(argument, seen)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel) and annotation not in seen:
        seen.add(annotation)
        for field in annotation.model_fields.values():
            _models(field.annotation, seen)


def reachable(*roots: Any) -> set[type[BaseModel]]:
    """Every model the roots reach through their field annotations. ``extra: dict`` is not entered."""
    seen: set[type[BaseModel]] = set()
    for root in roots:
        _models(root, seen)
    return seen


def serializers(field: FieldInfo) -> list[PlainSerializer]:
    """The serializers on a bare ``Annotated`` field and on every ``Annotated`` member of its union."""
    found = [meta for meta in field.metadata if isinstance(meta, PlainSerializer)]
    for member in typing.get_args(field.annotation):
        if typing.get_origin(member) is Annotated:
            found += [meta for meta in member.__metadata__ if isinstance(meta, PlainSerializer)]
    return found


def _holds(annotation: Any, kind: type) -> bool:
    return annotation is kind or any(_holds(argument, kind) for argument in typing.get_args(annotation))


def _written(record: BaseModel) -> dict[str, Any]:
    return json.loads(record.model_dump_json())


def test_a_stamp_is_written_with_a_z() -> None:
    record = factories.execution(started_at=datetime(2026, 3, 6, 16, 32, 13, 562923))  # noqa: DTZ001 — naive UTC
    assert '"started_at":"2026-03-06T16:32:13.562923Z"' in record.model_dump_json()


def test_an_aware_stamp_is_read_as_naive_utc() -> None:
    payload = _written(factories.execution()) | {"started_at": "2026-03-06T18:32:13+02:00"}
    started_at = ExecutionRecord.model_validate(payload).started_at
    assert started_at == datetime(2026, 3, 6, 16, 32, 13)  # noqa: DTZ001 — naive UTC
    assert started_at is not None
    assert started_at.tzinfo is None


def test_a_z_stamp_is_read_as_naive_utc() -> None:
    graded_at = Grade.model_validate(_written(factories.grade()) | {"graded_at": "2026-03-06T16:32:13Z"}).graded_at
    assert graded_at == datetime(2026, 3, 6, 16, 32, 13)  # noqa: DTZ001 — naive UTC
    assert graded_at.tzinfo is None


def test_a_naive_stamp_is_read_unchanged() -> None:
    graded_at = Grade.model_validate(_written(factories.grade()) | {"graded_at": "2026-03-06T16:32:13.5"}).graded_at
    assert graded_at == datetime(2026, 3, 6, 16, 32, 13, 500000)  # noqa: DTZ001 — naive UTC
    assert graded_at.tzinfo is None


def test_an_absent_stamp_is_written_as_null() -> None:
    assert _written(factories.execution())["started_at"] is None


def test_python_mode_keeps_the_naive_datetime() -> None:
    stamp = datetime(2026, 3, 6, 16, 32, 13)  # noqa: DTZ001 — naive UTC
    assert factories.grade(graded_at=stamp).model_dump()["graded_at"] == stamp


@pytest.mark.parametrize("name", sorted(RECORDS), ids=sorted(RECORDS))
def test_every_stamp_a_full_record_writes_ends_in_z(name: str) -> None:
    stamps = [value for value in _strings(_written(RECORDS[name])) if _is_stamp(value)]
    assert stamps, f"{name} writes no stamp, so this case proves nothing"
    assert all(stamp.endswith("Z") for stamp in stamps), stamps


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return [value] if isinstance(value, str) else []


def _is_stamp(text: str) -> bool:
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return "T" in text


def test_every_record_stamp_is_a_stamp() -> None:
    stamp_fields: list[str] = []
    bare: list[str] = []
    for model in reachable(*RECORD_ROOTS, *EXTENSION_ROOTS):
        for name, field in model.model_fields.items():
            if _holds(field.annotation, datetime):
                where = f"{model.__name__}.{name}"
                stamp_fields.append(where)
                if not any(serializer.func is zulu for serializer in serializers(field)):
                    bare.append(where)
    assert bare == [], f"a record datetime must be a Stamp: {bare}"
    assert {
        "Plan.created_at",
        "ExecutionRecord.started_at",
        "ExecutionError.occurred_at",
        "Grade.graded_at",
        "RunIndex.created_at",
        "HarnessLine.t",
        "HarnessLine.recorded_at",
        "StreamOpened.t",
        "TurnEntry.started_at",
        "ObservationExtension.execution_completed_at",
    } <= set(stamp_fields)


def test_the_atif_step_timestamp_ends_in_z() -> None:
    step = user_step_of(
        UserStepExtension(turn=1),
        message="hi",
        at=datetime(2026, 3, 6, 16, 32, 13, 562923),  # noqa: DTZ001 — naive UTC
    )
    assert step.timestamp == "2026-03-06T16:32:13.562923Z"
    aware = user_step_of(UserStepExtension(turn=1), message="hi", at=datetime(2026, 3, 6, 18, 32, 13, tzinfo=_PLUS_TWO))
    assert aware.timestamp == "2026-03-06T16:32:13Z"


def test_the_in_memory_extension_holds_the_z_and_reads_back_naive() -> None:
    stamp = datetime(2026, 3, 6, 16, 32, 13)  # noqa: DTZ001 — naive UTC
    step = factories.agent_step(1, 1, started_at=stamp)
    assert step.extra is not None
    assert step.extra["coder_eval"]["started_at"] == "2026-03-06T16:32:13Z"
    assert AgentStepExtension.model_validate(step.extra["coder_eval"]).started_at == stamp


TOP_LEVEL_ROOTS: tuple[type[BaseModel], ...] = (ExecutionRecord, Grade, RunIndex, RowSummary, JudgeTranscript)


def _is_duration(name: str) -> bool:
    return name.endswith(("_ms", "_seconds")) or name == "duration"


def test_a_duration_is_written_to_the_microsecond() -> None:
    assert '"setup_ms":3460.046,' in PhaseTiming(setup_ms=3460.0460000000003).model_dump_json()


def test_a_seconds_duration_keeps_six_decimals() -> None:
    index = RECORDS["index"]
    assert isinstance(index, RunIndex)
    row = index.rows[0].model_copy(update={"duration": 10.301026000000001})
    assert '"duration":10.301026,' in row.model_dump_json()


def test_the_in_memory_value_is_not_rounded() -> None:
    timing = PhaseTiming(setup_ms=3460.0460000000003)
    assert timing.model_dump()["setup_ms"] == 3460.0460000000003
    assert timing.setup_ms == 3460.0460000000003


def test_an_absent_duration_is_written_as_null() -> None:
    assert _written(PhaseTiming())["setup_ms"] is None


def test_every_duration_is_rounded() -> None:
    durations: list[str] = []
    bare: list[str] = []
    for model in reachable(*TOP_LEVEL_ROOTS, *EXTENSION_ROOTS):
        for name, field in model.model_fields.items():
            if _holds(field.annotation, float) and _is_duration(name):
                where = f"{model.__name__}.{name}"
                durations.append(where)
                rounder = round_ms if name.endswith("_ms") else round_seconds
                if not any(serializer.func is rounder for serializer in serializers(field)):
                    bare.append(where)
    assert bare == [], f"a stored duration must be Millis (a _ms name) or Seconds (any other): {bare}"
    assert {
        "ExecutionError.retry_delay_seconds",
        "PhaseTiming.setup_ms",
        "PhaseTiming.total_ms",
        "CommandResult.duration_ms",
        "EarlyStopInfo.elapsed_seconds",
        "CriterionResult.duration_ms",
        "Grade.duration_ms",
        "JudgeTranscript.duration_seconds",
        "IterationDigest.duration_seconds",
        "RowSummary.duration",
        "RowSummary.startup_ms",
        "RowSummary.teardown_ms",
        "TurnEntry.duration_ms",
        "AgentStepExtension.generation_ms",
        "AgentStepExtension.first_output_latency_ms",
        "UserStepExtension.generation_ms",
        "ObservationExtension.duration_ms",
        "Timing.head_ms",
        "Timing.generation_ms",
        "Timing.tool_ms",
        "Timing.tail_ms",
    } <= set(durations)


def test_the_extension_durations_are_rounded() -> None:
    entry = TurnEntry(turn=1, outcome=Outcome.COMPLETED, duration_ms=2177.098000000001)
    assert with_extension(None, entry)["coder_eval"]["duration_ms"] == 2177.098


def test_the_command_statistics_durations_are_rounded_once_on_write() -> None:
    """A sum or a mean of durations is written rounded, not with the noise of the sum (arch#values-records)."""
    stats = CommandStatistics(
        total_commands=2,
        total_command_time_ms=0.1 + 0.2,
        avg_command_time_ms=(0.1 + 0.2) / 2,
        slowest_commands=[SlowestCommand(tool="Bash", duration_ms=2.0020000000000002)],
    )
    written = stats.model_dump(mode="json")
    assert (written["total_command_time_ms"], written["avg_command_time_ms"]) == (0.3, 0.15)
    assert written["slowest_commands"][0]["duration_ms"] == 2.002


def test_a_timing_block_is_rounded_on_write() -> None:
    timing = Timing(head_ms=1.0004999, generation_ms=None, tool_ms=2.0, tail_ms=0.1 + 0.2)
    assert timing.model_dump(mode="json") == {"head_ms": 1.0, "generation_ms": None, "tool_ms": 2.0, "tail_ms": 0.3}
    assert timing.head_ms == 1.0004999, "the in-memory value stays exact"


NULL_FREE_ROOTS: tuple[type[BaseModel], ...] = (ExecutionRecord, Trajectory, *EXTENSION_ROOTS)


def test_every_nullable_field_defaults_to_none() -> None:
    wrong: list[str] = []
    for model in reachable(*NULL_FREE_ROOTS):
        for name, field in model.model_fields.items():
            if type(None) in typing.get_args(field.annotation) and (
                field.default is not None or field.default_factory is not None
            ):
                wrong.append(f"{model.__name__}.{name}")
    assert wrong == [], f"a nullable field written without its null must default to None (arch#values-records): {wrong}"
    assert DirectRoute in reachable(*NULL_FREE_ROOTS)


def _three_kinds_of_step() -> Trajectory:
    return factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1), factories.tool_step(3, 1)])


@pytest.mark.parametrize(
    "record",
    [RECORDS["execution"], factories.execution(), _three_kinds_of_step()],
    ids=["full-execution", "minimal-execution", "trajectory"],
)
def test_a_record_round_trips_without_its_nulls(record: BaseModel) -> None:
    assert type(record).model_validate_json(record.model_dump_json(exclude_none=True)) == record


def _holds_a_null(value: Any) -> bool:
    if isinstance(value, dict):
        return any(item is None or _holds_a_null(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_a_null(item) for item in value)
    return False


def test_the_extension_dict_has_no_null_keys() -> None:
    entry = factories.turn_entry(model=None)
    payload = with_extension(None, entry)["coder_eval"]
    assert not _holds_a_null(payload)
    assert extension_of({"coder_eval": payload}, TurnEntry) == entry


def test_a_none_inside_a_json_dict_is_kept() -> None:
    step = factories.tool_step(1, 1, arguments={"path": None})
    assert '"path":null' in step.model_dump_json(exclude_none=True)
    assert '"aws_region":null' in RECORDS["execution"].model_dump_json(exclude_none=True)


def test_an_old_record_with_explicit_nulls_reads_the_same() -> None:
    record = factories.execution()
    written = record.model_dump_json()
    assert '"error":null' in written
    assert ExecutionRecord.model_validate_json(written) == record

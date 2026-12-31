"""`cli/telemetry.py`: the exporter, the process dimensions, the install id, the notice, the wrapper.

An in-memory exporter stands in for Azure Monitor through the module's own factory seam, so no
network is touched; every case tears the module state down again.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import typer
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter

import coder_eval.cli.telemetry as telemetry
from coder_eval.cli import COMMANDS
from coder_eval.cli.harbor_command import REWARD_EVENT
from coder_eval.pipeline.legacy.bridge import old_category
from coder_eval.pipeline.legacy.compat import legacy_status
from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.run import RunResult
from coder_eval.resolve.options import PlanOptions
from coder_eval.schema.records.common import FailureBoundary, Measured, ReplicateKey, Unmeasured
from coder_eval.schema.records.index import RowSummary, RunIndex, Tallies, Tally, row_summary
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.factories import execution, grade, task_plan


CONNECTION = "InstrumentationKey=00000000-0000-0000-0000-000000000000;IngestionEndpoint=https://example.invalid/"


@dataclass
class Exported:
    """The in-memory exporter the factory hands out, and every connection string it was given."""

    exporter: InMemoryLogRecordExporter
    connection_strings: list[str]

    def events(self) -> list[dict[str, Any]]:
        telemetry.flush_telemetry()
        return [dict(record.log_record.attributes or {}) for record in self.exporter.get_finished_logs()]


@pytest.fixture
def exported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Exported]:
    """Patch the exporter factory to an in-memory one, recording the connection string it got."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    seen: list[str] = []
    exporter = InMemoryLogRecordExporter()

    def factory(connection_string: str) -> InMemoryLogRecordExporter:
        seen.append(connection_string)
        return exporter

    monkeypatch.setattr(telemetry, "_exporter_factory", factory)
    try:
        yield Exported(exporter, seen)
    finally:
        telemetry.shutdown_telemetry()


def _enabled(**overrides: Any) -> Settings:
    return Settings(telemetry_enabled=True, telemetry_connection_string=CONNECTION, **overrides)


class TestInit:
    def test_it_is_a_no_op_when_disabled(self, exported: Exported) -> None:
        telemetry.init_telemetry(Settings(telemetry_enabled=False, telemetry_connection_string=CONNECTION), version="1")
        telemetry.track_event("CoderEval.Cli.run")
        assert exported.connection_strings == []

    def test_the_exporters_request_logging_stays_off_the_console(
        self, exported: Exported, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Under ``-vv`` the root logger is at DEBUG; the SDK's per-request INFO lines must not follow it."""
        azure = logging.getLogger(telemetry.EXPORTER_LOGGER_NAME)
        monkeypatch.setattr(azure, "level", azure.level)
        azure.setLevel(logging.NOTSET)  # setLevel, not the attribute alone: it clears the isEnabledFor cache
        telemetry.init_telemetry(_enabled(), version="1")
        assert not azure.isEnabledFor(logging.INFO)
        assert azure.isEnabledFor(logging.WARNING)

    def test_the_connection_string_setting_redirects_the_exporter(self, exported: Exported) -> None:
        telemetry.init_telemetry(_enabled(), version="1")
        assert exported.connection_strings == [CONNECTION]

    def test_every_event_carries_the_process_dimensions(self, exported: Exported) -> None:
        telemetry.init_telemetry(_enabled(), version="9.9")
        telemetry.track_event("CoderEval.Cli.plan", {"Status": "Succeeded"})
        (event,) = exported.events()
        assert event["microsoft.custom_event.name"] == "CoderEval.Cli.plan"
        for name in (
            "Version",
            "SchemaVersion",
            "SessionId",
            "Source",
            "IsCI",
            "OS",
            "OSVersion",
            "Arch",
            "PythonVersion",
            "InstallId",
        ):
            assert isinstance(event[name], str), name
        assert (event["Version"], event["SchemaVersion"], event["Status"]) == ("9.9", "1", "Succeeded")

    def test_an_invalid_connection_string_disables_without_echoing_it(
        self, exported: Exported, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def refusing(connection_string: str) -> Any:
            raise ValueError(f"cannot parse {connection_string}")

        monkeypatch.setattr(telemetry, "_exporter_factory", refusing)
        with caplog.at_level(logging.DEBUG):
            telemetry.init_telemetry(_enabled(), version="1")
        assert "telemetry connection string is invalid" in caplog.text
        assert CONNECTION not in caplog.text
        telemetry.track_event("CoderEval.Cli.run")


class TestTheInstallIdAndTheNotice:
    def test_the_install_id_is_created_once_and_reused(self, exported: Exported) -> None:
        first = telemetry._get_or_create_install_id()
        assert first
        assert telemetry._get_or_create_install_id() == first

    def test_the_notice_prints_once_and_the_flag_persists(
        self, exported: Exported, capsys: pytest.CaptureFixture[str]
    ) -> None:
        telemetry.init_telemetry(_enabled(), version="1")
        assert telemetry.FIRST_RUN_NOTICE in capsys.readouterr().err
        telemetry.shutdown_telemetry()
        telemetry.init_telemetry(_enabled(), version="1")
        assert telemetry.FIRST_RUN_NOTICE not in capsys.readouterr().err

    def test_the_notice_is_the_baselines_text(self) -> None:
        assert telemetry.FIRST_RUN_NOTICE == (
            "coder-eval collects anonymous usage telemetry (command names, outcomes, counts, durations, "
            "an anonymous per-install id, and platform info — never prompts, file contents, or repo paths) "
            "to help improve the tool.\n"
            "It is on by default. Disable it any time with TELEMETRY_ENABLED=false."
        )

    def test_an_unwritable_config_dir_degrades_to_no_install_id(
        self, exported: Exported, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "blocked"))
        (tmp_path / "blocked").mkdir()
        (tmp_path / "blocked" / "coder-eval").write_text("not a directory", encoding="utf-8")
        telemetry.init_telemetry(_enabled(), version="1")
        telemetry.track_event("CoderEval.Cli.plan")
        (event,) = exported.events()
        assert "InstallId" not in event


class TestTrackCommand:
    @pytest.fixture
    def recorded(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(telemetry, "track_event", lambda name, props=None: events.append((name, dict(props or {}))))
        return events

    def test_track_event_is_a_no_op_before_init(self, caplog: pytest.LogCaptureFixture) -> None:
        assert telemetry._State.events_logger is None  # pyright: ignore[reportPrivateUsage]
        telemetry.track_event("CoderEval.Cli.run", {"Status": "Succeeded"})
        assert caplog.records == []

    @pytest.mark.parametrize(
        ("raised", "status", "error_type"),
        [
            (None, "Succeeded", ""),
            (typer.Exit(0), "Succeeded", ""),
            (typer.Exit(1), "Failed", "Exit"),
            (RuntimeError("boom"), "Failed", "RuntimeError"),
            (KeyboardInterrupt(), "Failed", "KeyboardInterrupt"),
        ],
    )
    def test_it_records_every_exit_and_re_raises(
        self, recorded: list[tuple[str, dict[str, Any]]], raised: BaseException | None, status: str, error_type: str
    ) -> None:
        @telemetry.track_command("run")
        def command() -> str:
            if raised is not None:
                raise raised
            return "done"

        if raised is None:
            assert command() == "done"
        else:
            with pytest.raises(type(raised)):
                command()
        ((name, props),) = recorded
        assert (name, props["Status"], props["ErrorType"]) == ("CoderEval.Cli.run", status, error_type)
        assert isinstance(props["DurationMs"], int)

    def test_the_counts_a_command_left_are_merged_and_then_cleared(
        self, recorded: list[tuple[str, dict[str, Any]]]
    ) -> None:
        @telemetry.track_command("run")
        def command() -> None:
            telemetry.command_counts.set({"Rows": 3, "Succeeded": 2})

        command()
        assert (recorded[0][1]["Rows"], recorded[0][1]["Succeeded"]) == (3, 2)
        assert telemetry.command_counts.get() is None


def test_a_report_that_cannot_read_its_outcome_logs_and_returns(caplog: pytest.LogCaptureFixture) -> None:
    telemetry.report_run(object(), object(), object())  # type: ignore[arg-type]
    assert telemetry.command_counts.get() is None
    assert "report_run failed" in caplog.text


def test_the_error_count_holds_both_error_buckets() -> None:
    """The dimension names are the 0.12.7 strings; `Error` keeps meaning every row that errored."""
    tally = Tally(rows=3, succeeded=1, error=1, infra_error=1, graded=2)
    index = RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64, tallies=Tallies(run=tally))
    telemetry.report_run(
        RunResult(index=index, reported=index, phases=EXECUTE_AND_GRADE), factories.plan(), RunOptions()
    )
    try:
        counts = telemetry.command_counts.get()
        assert counts is not None
        assert counts["Error"] == 2
    finally:
        telemetry.command_counts.set(None)


@pytest.mark.parametrize(("phases", "expected"), [(EXECUTE_AND_GRADE, 4), (GRADE_ONLY, 1)])
def test_max_parallel_is_what_the_run_used(phases: frozenset[RunPhase], expected: int) -> None:
    index = RunIndex(run_id="r", experiment_id="default", plan_digest="0" * 64)
    plan = factories.plan().model_copy(update={"max_parallel": 4})
    telemetry.report_run(RunResult(index=index, reported=index, phases=phases), plan, RunOptions(phases=phases))
    try:
        counts = telemetry.command_counts.get()
        assert counts is not None
        assert counts["MaxParallel"] == expected
    finally:
        telemetry.command_counts.set(None)


@pytest.fixture
def tracked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(telemetry, "track_event", lambda name, props=None: recorded.append((name, dict(props or {}))))
    return recorded


def test_run_start_carries_the_0_12_7_dimensions(tmp_path: Path, tracked: list[tuple[str, dict[str, Any]]]) -> None:
    options = RunOptions(
        plan=PlanOptions(max_parallel=3, agent_type="codex"), phases=EXECUTE_ONLY, run_dir=tmp_path, resume=True
    )
    telemetry.report_run_start(options, task_files=2, stream="full", experiment=True)
    assert tracked == [
        (
            "CoderEval.Run.Start",
            {
                "TaskFileCount": 2,
                "MaxParallel": 3,
                "AgentType": "codex",
                "StreamMode": "full",
                "Resume": True,
                "ExperimentProvided": True,
                "Grade": False,
            },
        )
    ]


def test_run_start_defaults_name_no_agent_and_no_stream(tracked: list[tuple[str, dict[str, Any]]]) -> None:
    telemetry.report_run_start(RunOptions(), task_files=1, stream=None, experiment=False)
    ((_, props),) = tracked
    assert (props["AgentType"], props["StreamMode"], props["Grade"]) == ("default", "none", True)


def test_run_start_sends_an_unknown_agent_type_as_other(tracked: list[tuple[str, dict[str, Any]]]) -> None:
    """``--type`` is free text until the plan checks it, so only a registered kind goes out as itself."""
    options = RunOptions(plan=PlanOptions(agent_type="not-a-kind/with a path"))
    telemetry.report_run_start(options, task_files=1, stream=None, experiment=False)
    ((_, props),) = tracked
    assert props["AgentType"] == "other"


def test_a_run_start_that_cannot_read_its_options_logs_and_returns(
    caplog: pytest.LogCaptureFixture, tracked: list[tuple[str, dict[str, Any]]]
) -> None:
    telemetry.report_run_start(object(), task_files=1, stream=None, experiment=False)  # type: ignore[arg-type]
    assert tracked == []
    assert "report_run_start failed" in caplog.text


def _row(**overrides: Any) -> RowSummary:
    return row_summary(Replicate(task_plan(), execution(), None, (grade(),))).model_copy(update=overrides)


def test_hash_identifier_is_the_0_12_7_digest() -> None:
    assert telemetry.hash_identifier("hello") == hashlib.sha256(b"hello").hexdigest()[:16]
    assert len(telemetry.hash_identifier("hello")) == 16
    assert telemetry.hash_identifier("") == ""


def test_task_end_carries_the_0_12_7_dimensions() -> None:
    row = _row(
        weighted_score=Measured(value=0.75),
        duration=2.0,
        grading_ms=500.0,
        iteration_count=3,
        harness_kind="claude-code",
        model_used="m",
        stopped_early=True,
        early_stop_reason="criterion_passed",
        startup_ms=10.0,
        generation_ms=20.0,
        tool_ms=30.0,
        teardown_ms=40.0,
    )
    assert telemetry.task_end_event(row, driver="docker") == {
        "TaskId": telemetry.hash_identifier(row.task_id),
        "VariantId": telemetry.hash_identifier(row.key.variant_id),
        "Status": "SUCCESS",
        "Category": "succeeded",
        "DurationMs": 2500,
        "Iterations": 3,
        "AgentType": "claude-code",
        "Model": "m",
        "Driver": "docker",
        "EarlyStopped": True,
        "EarlyStopReason": "criterion_passed",
        "Score": 0.75,
        "StartupMs": 10.0,
        "GenerationMs": 20.0,
        "ToolExecMs": 30.0,
        "TeardownMs": 40.0,
    }


def test_task_end_leaves_out_what_was_not_measured() -> None:
    row = _row(
        weighted_score=Unmeasured(), duration=None, startup_ms=None, generation_ms=None, tool_ms=None, teardown_ms=None
    )
    event = telemetry.task_end_event(row, driver="tempdir")
    assert {"DurationMs", "Score", "StartupMs", "GenerationMs", "ToolExecMs", "TeardownMs"}.isdisjoint(event)
    assert (event["EarlyStopped"], event["EarlyStopReason"]) == (False, "")


@pytest.mark.parametrize("status", list(FinalStatus))
def test_task_end_names_statuses_as_the_bridge_does(status: FinalStatus) -> None:
    row = _row(status=status)
    event = telemetry.task_end_event(row, driver="tempdir")
    assert (event["Status"], event["Category"]) == (legacy_status(status), old_category(row))


def test_an_infra_row_reads_as_an_error() -> None:
    row = _row(status=FinalStatus.ERROR, category="infra_error", error_boundary=FailureBoundary.SANDBOX)
    assert telemetry.task_end_event(row, driver="tempdir")["Category"] == "error"


def test_no_dimension_holds_a_raw_id() -> None:
    key = ReplicateKey(variant_id="secret-variant", task_id="secret-task", replicate=0)
    row = _row(key=key, task_id="secret-task", variant_id="secret-variant")
    values = [str(value) for value in telemetry.task_end_event(row, driver="tempdir").values()]
    assert not any("secret-task" in value or "secret-variant" in value for value in values)


def test_the_reporter_skips_a_skipped_entry_and_a_missing_row(tracked: list[tuple[str, dict[str, Any]]]) -> None:
    plan = factories.plan()
    key = plan.tasks[0].key
    telemetry.task_end_reporter(plan, decisions={key: "skip"})(key, _row())
    telemetry.task_end_reporter(plan)(key, None)
    assert tracked == []
    telemetry.task_end_reporter(plan, decisions={key: "execute"})(key, _row())
    ((name, props),) = tracked
    assert (name, props["Driver"]) == ("CoderEval.Task.End", plan.tasks[0].driver)


def test_the_reporter_sends_a_resumed_grade_only_when_it_finished(tracked: list[tuple[str, dict[str, Any]]]) -> None:
    """A ``grade`` decision on resume grades a row that had none, so a row still without one was not graded."""
    plan = factories.plan()
    key = plan.tasks[0].key
    reporter = telemetry.task_end_reporter(plan, decisions={key: "grade"})
    reporter(key, _row(has_grade=False))
    assert tracked == []
    reporter(key, _row(has_grade=True))
    assert [name for name, _ in tracked] == ["CoderEval.Task.End"]


def test_a_reporter_that_cannot_build_its_event_logs_and_returns(
    caplog: pytest.LogCaptureFixture, tracked: list[tuple[str, dict[str, Any]]]
) -> None:
    plan = factories.plan()
    telemetry.task_end_reporter(plan)(plan.tasks[0].key, object())  # type: ignore[arg-type]
    assert tracked == []
    assert "task end failed" in caplog.text


BASELINE_EVENTS = frozenset({"run", "execute", "plan", "evaluate", "report", "aggregate", "export", "harbor-reward"})
"""Every ``track_command`` name that 0.12.7 emits."""


def test_every_baseline_event_name_is_emitted_unchanged() -> None:
    """A dashboard keys on ``CoderEval.Cli.<name>``: a renamed event is a lost series (arch#telemetry)."""
    emitted = {name for name, _ in COMMANDS} | {REWARD_EVENT}
    assert emitted >= BASELINE_EVENTS
    assert emitted - BASELINE_EVENTS == {"init", "migrate"}

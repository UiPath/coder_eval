"""`cli/console.py`: the CLI log handlers, their look and the progress bar.

ADR 0016 and ADR 0016#colour-added-after-redaction; arch#run-log.
"""

from __future__ import annotations

import io
import logging
import re
import sys
from pathlib import Path

import click
import pytest
import typer
from rich.console import Console

from coder_eval.cli.console import (
    LEVEL_COLORS,
    RESET,
    UNREADABLE_ROW_ICON,
    ConsoleFormatter,
    RunProgress,
    _CurrentStderr,
    configure_logging,
    echo_plan_warnings,
    exits_on,
    redact_output,
    session_of,
    stderr_is_terminal,
    wants_color,
)
from coder_eval.harness.registry import registry
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_store import current_replicate
from coder_eval.pipeline.session import Session
from coder_eval.reports.experiment_view import STATUS_ICONS
from coder_eval.resolve.checks import stop_gate_warnings
from coder_eval.resolve.render import restriction_warnings
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.plan import LineageEntry, TaskPlan
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.unit.reports.conftest import row


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _session(settings: Settings | None = None) -> Session:
    return Session.from_environ({}, settings=settings or Settings(), host_home=Path("/nonexistent"))


def _record(name: str = "coder_eval.demo", level: int = logging.INFO, msg: str = "hello") -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, msg, None, None)


class TestTheHandlers:
    @pytest.mark.parametrize(("verbose", "expected"), [(1, ["own"]), (2, ["third", "own"])])
    def test_a_third_party_debug_line_needs_vv(self, tmp_path: Path, verbose: int, expected: list[str]) -> None:
        log_file = tmp_path / "debug.log"
        configure_logging(_session(), verbose=verbose, log_file=log_file)
        logging.getLogger("thirdparty.demo").debug("third")
        logging.getLogger("coder_eval.demo").debug("own")
        assert [line.rsplit(": ", 1)[1] for line in log_file.read_text(encoding="utf-8").splitlines()] == expected

    @pytest.mark.parametrize("again", [0, 2])
    def test_a_second_configure_resets_the_own_loggers(self, again: int) -> None:
        configure_logging(_session(), verbose=1, log_file=None)
        configure_logging(_session(), verbose=again, log_file=None)
        assert logging.getLogger("coder_eval").level == logging.NOTSET

    def test_the_floor_keeps_an_info_line_out_of_the_handlers(self, tmp_path: Path) -> None:
        log_file = tmp_path / "floor.log"
        configure_logging(_session(Settings(log_level="INFO")), verbose=0, log_file=log_file, floor=logging.WARNING)
        logging.getLogger("coder_eval.demo").info("hidden")
        logging.getLogger("coder_eval.demo").warning("shown")
        assert [line.rsplit(": ", 1)[1] for line in log_file.read_text(encoding="utf-8").splitlines()] == ["shown"]

    def test_the_floor_does_not_lower_a_higher_level(self) -> None:
        configure_logging(_session(Settings(log_level="ERROR")), verbose=0, log_file=None, floor=logging.WARNING)
        assert logging.getLogger().level == logging.ERROR

    def test_a_line_inside_a_replicate_carries_its_label(self, tmp_path: Path) -> None:
        log_file = tmp_path / "debug.log"
        configure_logging(_session(), verbose=0, log_file=log_file)
        token = current_replicate.set(ReplicateKey(variant_id="default", task_id="t", replicate=0))
        try:
            logging.getLogger("coder_eval.demo").warning("inside")
        finally:
            current_replicate.reset(token)
        logging.getLogger("coder_eval.demo").warning("outside")
        inside, outside = log_file.read_text(encoding="utf-8").splitlines()
        assert inside.endswith("demo: [default/t/00] inside")
        assert outside.endswith("demo: outside")

    def test_the_log_file_has_the_padded_level_and_no_color(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", _Terminal())
        log_file = tmp_path / "debug.log"
        configure_logging(_session(), verbose=0, log_file=log_file)
        logging.getLogger("coder_eval.demo").warning("inside")
        (line,) = log_file.read_text(encoding="utf-8").splitlines()
        assert re.fullmatch(r"\d\d:\d\d:\d\d \[WARNING\] demo: inside", line)
        assert f"[{LEVEL_COLORS['WARNING']}WARNING{RESET}]" in sys.stderr.getvalue()

    def test_the_stderr_handler_writes_to_the_current_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        handler = logging.StreamHandler(_CurrentStderr())
        swapped = io.StringIO()
        monkeypatch.setattr(sys, "stderr", swapped)
        handler.stream.write("late\n")
        handler.flush()
        assert swapped.getvalue() == "late\n"
        assert handler.stream.isatty() is False


class TestTheLook:
    @pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
    def test_color_wraps_the_padded_level(self, level: str) -> None:
        text = ConsoleFormatter(Redactor(), color=True).format(_record(level=logging.getLevelName(level)))
        assert f"[{LEVEL_COLORS[level]}{level:<7}{RESET}]" in text

    def test_without_color_the_level_is_padded_and_plain(self) -> None:
        text = ConsoleFormatter(Redactor(), color=False).format(_record())
        assert "[INFO   ] demo: hello" in text
        assert "\033" not in text

    def test_a_level_with_no_color_is_left_as_it_is(self) -> None:
        record = _record(level=25)
        text = ConsoleFormatter(Redactor(), color=True).format(record)
        assert f"[{record.levelname:<7}]" in text
        assert "\033" not in text

    @pytest.mark.parametrize(
        ("name", "shown"),
        [("coder_eval.pipeline.run", "pipeline.run"), ("coder_eval", "coder_eval"), ("urllib3.x", "urllib3.x")],
    )
    def test_only_the_coder_eval_prefix_is_removed(self, name: str, shown: str) -> None:
        text = ConsoleFormatter(Redactor(), color=False).format(_record(name=name))
        assert f"] {shown}: hello" in text

    def test_a_bare_record_formats_and_keeps_its_own_name(self) -> None:
        record = _record(name="coder_eval.x")
        text = ConsoleFormatter(Redactor(), color=False).format(record)
        assert text.endswith("] x: hello")
        assert record.name == "coder_eval.x"
        assert not hasattr(record, "replicate")

    def test_a_secret_next_to_the_level_is_redacted_before_the_color(self) -> None:
        redactor = Redactor.from_environ({"MY_KEY": "sk-secret-123456"})
        record = _record(level=logging.WARNING, msg="sk-secret-123456 was used")
        text = ConsoleFormatter(redactor, color=True).format(record)
        assert "sk-secret-123456" not in text
        assert f"{REDACTED} was used" in text
        assert f"[{LEVEL_COLORS['WARNING']}WARNING{RESET}]" in text


class TestWantsColor:
    def test_a_terminal_without_no_color(self) -> None:
        assert wants_color(_Terminal(), {}) is True

    def test_no_color_with_a_value_turns_it_off(self) -> None:
        assert wants_color(_Terminal(), {"NO_COLOR": "1"}) is False

    def test_an_empty_no_color_does_not_count(self) -> None:
        assert wants_color(_Terminal(), {"NO_COLOR": ""}) is True

    def test_a_stream_that_is_not_a_terminal(self) -> None:
        assert wants_color(io.StringIO(), {}) is False

    def test_no_stream_at_all(self) -> None:
        assert wants_color(None, {}) is False

    def test_a_process_without_stderr_still_configures_and_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A detached process has ``sys.stderr is None``: a line goes nowhere, and nothing raises."""
        monkeypatch.setattr(sys, "stderr", None)
        configure_logging(_session(), verbose=0, log_file=None)
        logging.getLogger("coder_eval.demo").warning("to no stderr")
        stream = _CurrentStderr()
        written = stream.write("line\n")
        assert written == len("line\n")
        stream.flush()
        assert stream.isatty() is False


def _terminal_console() -> Console:
    return Console(file=io.StringIO(), force_terminal=True, width=120)


def _output(console: Console) -> str:
    assert isinstance(console.file, io.StringIO)
    return console.file.getvalue()


class TestTheProgressBar:
    def test_it_counts_each_finished_replicate_and_shows_the_last(self) -> None:
        console = _terminal_console()
        first, last = row("a", FinalStatus.SUCCESS), row("b", FinalStatus.ERROR)
        with RunProgress(2, enabled=True, console=console) as progress:
            progress.finished(first.key, first)
            progress.finished(last.key, last)
        output = _output(console)
        assert "2/2" in output
        assert f"{STATUS_ICONS[FinalStatus.ERROR]} {last.key.label}" in output

    def test_an_unreadable_row_has_its_own_icon(self) -> None:
        console = _terminal_console()
        key = ReplicateKey(variant_id="default", task_id="t", replicate=0)
        with RunProgress(1, enabled=True, console=console) as progress:
            progress.finished(key, None)
        assert f"{UNREADABLE_ROW_ICON} {key.label}" in _output(console)
        assert UNREADABLE_ROW_ICON not in STATUS_ICONS.values()

    def test_a_disabled_bar_writes_nothing(self) -> None:
        console = _terminal_console()
        done = row("a", FinalStatus.SUCCESS)
        before = sys.stderr
        with RunProgress(1, enabled=False, console=console) as progress:
            assert sys.stderr is before
            progress.finished(done.key, done)
        assert _output(console) == ""

    def test_a_log_line_prints_above_a_running_bar(self) -> None:
        console = _terminal_console()
        configure_logging(_session(), verbose=0, log_file=None)
        with RunProgress(1, enabled=True, console=console):
            logging.getLogger("coder_eval.demo").warning("above the bar")
        output = _output(console)
        assert "demo: above the bar" in output
        assert output.index("above the bar") < output.rindex("Replicates")

    @pytest.mark.parametrize(("stream", "expected"), [(_Terminal(), True), (io.StringIO(), False), (None, False)])
    def test_stderr_is_terminal(
        self, monkeypatch: pytest.MonkeyPatch, stream: io.StringIO | None, expected: bool
    ) -> None:
        monkeypatch.setattr(sys, "stderr", stream)
        assert stderr_is_terminal() is expected


class TestTheSession:
    def test_a_command_reads_the_session_the_root_callback_stored(self) -> None:
        session = _session()
        root = typer.Context(click.Command("coder-eval"), obj=session)
        command = typer.Context(click.Command("reward"), parent=typer.Context(click.Command("harbor"), parent=root))
        assert session_of(command) is session

    def test_no_session_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="did not build a session"):
            session_of(typer.Context(click.Command("coder-eval")))

    def test_a_log_line_is_redacted_with_the_sessions_credential_values(self, tmp_path: Path) -> None:
        secret = "shell-" + "s" * 12
        log_file = tmp_path / "debug.log"
        configure_logging(
            Session.from_environ({"CUSTOM_TOKEN": secret}, settings=Settings(), host_home=tmp_path),
            verbose=0,
            log_file=log_file,
        )
        logging.getLogger("coder_eval.demo").warning("the key is %s", secret)
        assert log_file.read_text(encoding="utf-8").rstrip().endswith(f"the key is {REDACTED}")


class TestTheRedactedTerminal:
    """`redact_output`: every write to stdout and stderr is redacted, color codes and all."""

    VALUE = "plain-" + "v" * 12

    @staticmethod
    def _streams(monkeypatch: pytest.MonkeyPatch) -> tuple[_Terminal, _Terminal]:
        """Patched in the test body: pytest puts its own capture back between a fixture and the call."""
        out, err = _Terminal(), _Terminal()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        return out, err

    def test_a_value_right_after_a_color_code_is_redacted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        streams = self._streams(monkeypatch)
        redact_output(Redactor.from_environ({"CUSTOM_TOKEN": self.VALUE}))
        sys.stdout.write(f"\x1b[1;36m{self.VALUE}\x1b[0m and {self.VALUE}\n")
        assert streams[0].getvalue() == f"\x1b[1;36m{REDACTED}\x1b[0m and {REDACTED}\n"

    def test_the_terminal_is_still_a_terminal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._streams(monkeypatch)
        redact_output(Redactor())
        assert sys.stderr.isatty()
        assert wants_color(sys.stderr, {})

    def test_a_second_call_replaces_the_redactor_and_does_not_wrap_twice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        streams = self._streams(monkeypatch)
        redact_output(Redactor())
        redact_output(Redactor.from_environ({"CUSTOM_TOKEN": self.VALUE}))
        sys.stdout.write(f"{self.VALUE}\n")
        assert streams[0].getvalue() == f"{REDACTED}\n"
        assert sys.stdout.inner is streams[0]  # type: ignore[attr-defined]

    def test_a_missing_stderr_stays_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``2>&-`` leaves no stderr; a wrapper over ``None`` would make every command fail."""
        self._streams(monkeypatch)
        monkeypatch.setattr(sys, "stderr", None)
        redact_output(Redactor())
        assert sys.stderr is None
        assert not wants_color(sys.stderr, {})


class TestExitsOn:
    def test_a_named_error_prints_its_message_and_exits_1(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(typer.Exit) as exited, exits_on(ValueError):
            raise ValueError("the plan is refused")
        assert exited.value.exit_code == 1
        assert capsys.readouterr().err == "the plan is refused\n"

    def test_another_error_passes_through(self) -> None:
        with pytest.raises(KeyError), exits_on(ValueError):
            raise KeyError("x")


def _inheriting(replicate: int) -> TaskPlan:
    tools = ["Read", "Bash"]
    return factories.task_plan(
        key=ReplicateKey(variant_id="default", task_id="smoke", replicate=replicate),
        load_error=None,
        task=factories.task(agent=parse_agent_config(type="claude-code", allowed_tools=tools)),
        lineage={"agent.allowed_tools": LineageEntry(value=tools, source="experiment-defaults")},
        harness=HarnessRef(kind="claude-code", version=None, contract=registry()["claude-code"].contract),
    )


def test_the_plan_warnings_print_an_inherited_restriction_once(capsys: pytest.CaptureFixture[str]) -> None:
    entries = [_inheriting(0), _inheriting(1)]
    echo_plan_warnings(factories.plan(tasks=entries))
    (line,) = restriction_warnings(entries[0])
    assert capsys.readouterr().err.splitlines().count(f"warning: {line}") == 1


def test_the_plan_warnings_print_a_task_warning_that_rows_share_once(capsys: pytest.CaptureFixture[str]) -> None:
    task = factories.task(
        success_criteria=[
            {
                "type": "command_executed",
                "description": "ran",
                "command_pattern": "make",
                "require_success": True,
                "stop_early": {"on_pass": "stop"},
            },
            {"type": "file_exists", "description": "c", "path": "out.txt"},
        ]
    )
    entries = [
        factories.task_plan(
            key=ReplicateKey(variant_id="default", task_id="smoke", replicate=n), load_error=None, task=task
        )
        for n in range(2)
    ]
    echo_plan_warnings(factories.plan(tasks=entries))
    (line,) = stop_gate_warnings(task)
    assert capsys.readouterr().err.splitlines().count(f"warning: {line}") == 1


def test_the_plan_warnings_print_a_reference_reach_once_for_two_replicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    echo_plan_warnings(
        factories.plan(tasks=[factories.reaching_entry(tmp_path, 0), factories.reaching_entry(tmp_path, 1)])
    )
    assert capsys.readouterr().err.splitlines() == [
        "warning: smoke: "
        + "success_criteria[0] runs check.py, which reaches 1 directory level(s) above reference.directory (ref); "
        + "only that directory is staged as $REFERENCE_DIR, so a module it imports from there is missing at grade time"
    ]


def test_the_plan_warnings_print_a_refused_file_once_for_its_variants(capsys: pytest.CaptureFixture[str]) -> None:
    load_error = "/t/bad.yaml TaskDefinitionError: no\n    agnet\n/t/bad.yaml [b] TaskResolutionError: nor this"
    entries = [
        factories.task_plan(
            key=ReplicateKey(variant_id=variant, task_id="bad-1a2b3c4d", replicate=0),
            load_error=load_error,
            source_file="/t/bad.yaml",
            harness=HarnessRef(kind="unknown"),
        )
        for variant in ("a", "b")
    ]
    echo_plan_warnings(factories.plan(tasks=entries))
    assert capsys.readouterr().err.splitlines() == [
        "warning: refused at plan; its row(s) are errors:",
        "  /t/bad.yaml TaskDefinitionError: no",
        "      agnet",
        "  /t/bad.yaml [b] TaskResolutionError: nor this",
    ]

"""`RecorderStep`: the generated shim, invoked the way the agent invokes it, over every driver.

The recorder directory sits outside the workspace.

Every invocation here goes through PATH by bare name, which is the only shape that exercises the
three things the agent depends on: the baked shebang, the exec bit, and the prepend.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.commands import CommandsStep
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import BuildError, Environment
from coder_eval.env.recorder import (
    RECORDER_SUBDIR,
    RecorderLog,
    RecorderStep,
    parse_entries,
    recovered_line,
    unreadable_line,
    unreadable_reason,
)
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_LOG_NAME, CliResponse, RecordedCli
from coder_eval.schema.inputs.task import PreRunCommand
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import CommandResult


def _build(env: Environment) -> WorkspaceBuild:
    return WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns(()))


async def _apply(env: Environment, *entries: RecordedCli, mock_path_dirs: tuple[str, ...] = ()) -> WorkspaceBuild:
    build = _build(env)
    await RecorderStep(entries, mock_path_dirs).apply(env, build)
    return build


async def _call(env: Environment, build: WorkspaceBuild, tool: str, *args: str) -> CommandResult:
    """Invoke the shim by bare name, resolved through the prepend the step asked for."""
    return await env.exec([tool, *args], path_prepend=build.path_prepend, timeout_seconds=60)


async def _write(env: Environment, tmp_path: Path, remote: str, text: str, *, mode: int | None = None) -> None:
    """Put one file into the environment, through `upload` like every other caller."""
    staged = tmp_path / "staged" / PurePosixPath(remote).name
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(text, encoding="utf-8", newline="\n")
    await env.upload(staged, remote, mode=mode)


def _log_path(build: WorkspaceBuild) -> str:
    return f"{build.scratch}/{RECORDER_SUBDIR}/{RECORD_CLI_LOG_NAME}"


async def _records(env: Environment, build: WorkspaceBuild) -> list[dict[str, object]]:
    text = (await env.read(_log_path(build))).decode("utf-8")
    usable, unusable = parse_entries(text.splitlines())
    assert unusable == 0, text
    return [record for _argv, record in usable]


def _two_verbs() -> RecordedCli:
    return RecordedCli(
        tool="uip",
        exit_code=1,
        stderr="uip: unknown command\n",
        responses=[
            CliResponse(when={"verb": "ixp dummy1"}, stdout="response1\n"),
            CliResponse(when={"verb": "ixp dummy2"}, stdout="response2\n"),
        ],
    )


class TestGeneration:
    async def test_the_shim_and_a_seeded_log_are_written(self, env: Environment) -> None:
        """Seeded empty: it tells "the shim never ran" from "a correct run made no calls"."""
        build = await _apply(env, RecordedCli(tool="uip"))
        assert await env.exists(f"{build.scratch}/{RECORDER_SUBDIR}/uip")
        assert await env.read(_log_path(build)) == b""

    async def test_the_recorder_directory_is_first_on_the_prepend(self, env: Environment) -> None:
        """Before a task's own mocks: a clash is refused outright, never resolved by order."""
        build = await _apply(env, RecordedCli(tool="uip"), mock_path_dirs=("mocks",))
        assert build.path_prepend[0] == f"{build.scratch}/{RECORDER_SUBDIR}"

    async def test_no_record_cli_leaves_no_directory(self, env: Environment) -> None:
        build = await _apply(env)
        assert not await env.exists(f"{build.scratch}/{RECORDER_SUBDIR}")
        assert build.path_prepend == []

    async def test_a_tool_a_mock_path_dir_already_provides_is_refused(self, env: Environment, tmp_path: Path) -> None:
        """Generating ours anyway would make which one runs depend on directory order."""
        await _write(env, tmp_path, f"{env.workspace_root}/mocks/uip", "#!/bin/sh\nexit 0\n")
        with pytest.raises(BuildError, match="already provides one") as raised:
            await _apply(env, RecordedCli(tool="uip"), mock_path_dirs=("mocks",))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_tool_declared_twice_is_refused(self, env: Environment) -> None:
        with pytest.raises(BuildError, match="twice") as raised:
            await _apply(env, RecordedCli(tool="uip"), RecordedCli(tool="uip", exit_code=2))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_shim_for_an_undeclared_tool_does_not_survive_a_rebuild(self, env: Environment) -> None:
        """A rebuild removes the shim of a tool that the task does not declare.

        A restored snapshot reaches this place (grading restores one to grade in), and a shim
        the run never declared is a tool answering on the agent's PATH that nothing recorded.
        """
        build = await _apply(env, RecordedCli(tool="uip"))
        await _call(env, build, "uip", "before")
        rebuilt = await _apply(env, RecordedCli(tool="curl"))
        assert not await env.exists(f"{rebuilt.scratch}/{RECORDER_SUBDIR}/uip")
        assert await env.read(_log_path(rebuilt)) == b"", "a previous run's calls must not score this one"


class TestTheWindowsTwin:
    """`<tool>.cmd`, so Windows PATHEXT lookup resolves a bare name to the extensionless shim.

    The twin is written unconditionally rather than on nt:
    the host that renders a shim is not always the host that runs it -- the docker driver renders
    on macOS or Linux for a container -- so "which platform are we on" is the wrong question, and
    an unconditional twin costs three lines nobody reads.
    """

    async def test_the_twin_is_written_beside_the_shim(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip"))
        assert await env.exists(f"{build.scratch}/{RECORDER_SUBDIR}/uip.cmd")

    async def test_the_twin_calls_an_absolute_interpreter_with_crlf(self, env: Environment) -> None:
        """A bare `python` in the body would resolve through the very directory it sits in."""
        build = await _apply(env, RecordedCli(tool="uip"))
        body = (await env.read(f"{build.scratch}/{RECORDER_SUBDIR}/uip.cmd")).decode("utf-8")
        assert "%~dp0uip" in body
        assert "\r\n" in body, "cmd needs CRLF"
        assert '"python"' not in body
        assert "\npython " not in body
        interpreter = body.splitlines()[-1].split('"')[1]
        assert Path(interpreter).is_absolute(), interpreter


class TestInvokedThroughPath:
    async def test_a_bare_name_resolves_records_and_returns_the_configured_exit(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip", exit_code=3))
        done = await _call(env, build, "uip", "ixp", "projects", "list", "--output", "json")
        assert done.exit_code == 3, done.stderr
        assert (await _records(env, build))[0]["argv"] == ["ixp", "projects", "list", "--output", "json"]

    async def test_the_log_is_outside_the_workspace(self, env: Environment) -> None:
        """0.12.7 put it in `cli_mocks/` inside the sandbox, where a checker's glob saw it."""
        build = await _apply(env, RecordedCli(tool="uip"))
        await _call(env, build, "uip", "status")
        assert await env.walk(str(env.workspace_root)) == []


class TestRecording:
    async def test_it_records_argv_and_runs_nothing(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip", exit_code=1, stderr="uip: not connected\n"))
        argv = ["ixp", "projects", "configure-model", "proj-1", "--model", "gemini_2_5_pro"]
        done = await _call(env, build, "uip", *argv)
        assert done.exit_code == 1
        assert done.stderr == "uip: not connected\n"
        (record,) = await _records(env, build)
        assert (record["tool"], record["exit"], record["argv"]) == ("uip", 1, argv)

    async def test_the_configured_stdout_is_emitted(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="fake", exit_code=0, stdout='{"Result":"Success"}'))
        assert (await _call(env, build, "fake", "anything")).stdout == '{"Result":"Success"}'

    async def test_the_canned_text_reaches_the_caller_as_utf8_bytes(self, env: Environment) -> None:
        """Whatever the shim's own stream encoding (cp1252 on a Windows pipe), with no ``\\r``."""
        text = "héllo — 中文\n"
        build = await _apply(env, RecordedCli(tool="fake", exit_code=0, stdout=text, stderr=text))
        done = await env.exec(
            ["fake"], env={"PYTHONIOENCODING": "cp1252"}, path_prepend=build.path_prepend, timeout_seconds=60
        )
        assert (done.exit_code, done.stdout, done.stderr) == (0, text, text)

    async def test_a_quoted_argument_stays_one_element(self, env: Environment) -> None:
        """The defect a flattened command line cannot represent."""
        build = await _apply(env, RecordedCli(tool="uip"))
        await _call(env, build, "uip", "fields", "rename", "--group", "Invoice Header")
        assert (await _records(env, build))[0]["argv"][-1] == "Invoice Header"  # type: ignore[index]

    async def test_a_multiline_argument_survives_as_one_element(self, env: Environment) -> None:
        """A heredoc-expanded JSON payload must not split into several records.

        Windows reaches the shim through its ``.cmd`` twin, and a batch file refuses a line break
        (ADR 0027#windows-program-found-on), so there the call is refused before it runs.
        """
        payload = '[\n  {"name": "Invoice Number"}\n]'
        build = await _apply(env, RecordedCli(tool="uip"))
        done = await _call(env, build, "uip", "fields", "update-prompts", "--updates", payload)
        if os.name == "nt":
            assert (done.exit_code, "is a batch file" in (done.error or "")) == (None, True), done
            return
        records = await _records(env, build)
        assert len(records) == 1
        assert records[0]["argv"][-1] == payload  # type: ignore[index]

    async def test_repeated_invocations_append_in_order(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip"))
        for n in range(3):
            await _call(env, build, "uip", "documents", "upload", f"doc{n}.pdf")
        records = await _records(env, build)
        assert [record["argv"][-1] for record in records] == ["doc0.pdf", "doc1.pdf", "doc2.pdf"]  # type: ignore[index]

    async def test_several_tools_share_one_log_tagged_by_tool(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip"), RecordedCli(tool="curl"))
        await _call(env, build, "uip", "projects", "list")
        await _call(env, build, "curl", "-s", "https://example.invalid")
        assert [record["tool"] for record in await _records(env, build)] == ["uip", "curl"]

    async def test_recorded_at_orders_the_calls(self, env: Environment) -> None:
        """The run copies these into `stream.jsonl`, which needs a stamp finer than a second."""
        build = await _apply(env, RecordedCli(tool="uip"))
        for n in range(2):
            await _call(env, build, "uip", f"call{n}")
        stamps = [str(record["recorded_at"]) for record in await _records(env, build)]
        assert stamps == sorted(stamps)
        assert all(stamp.endswith("Z") for stamp in stamps)


class TestPerInvocationResponses:
    async def test_each_verb_gets_its_own_response(self, env: Environment) -> None:
        build = await _apply(env, _two_verbs())
        first = await _call(env, build, "uip", "ixp", "dummy1")
        second = await _call(env, build, "uip", "ixp", "dummy2")
        assert (first.exit_code, first.stdout) == (0, "response1\n")
        assert (second.exit_code, second.stdout) == (0, "response2\n")

    async def test_an_unmatched_invocation_takes_the_entry_defaults(self, env: Environment) -> None:
        build = await _apply(env, _two_verbs())
        done = await _call(env, build, "uip", "ixp", "dummy3")
        assert done.exit_code == 1
        assert done.stdout == ""
        assert "unknown command" in done.stderr

    async def test_the_log_names_the_rule_that_answered(self, env: Environment) -> None:
        """ "Returned the default" and "rule 1 answered" are otherwise the same line."""
        build = await _apply(env, _two_verbs())
        await _call(env, build, "uip", "ixp", "dummy2")
        await _call(env, build, "uip", "ixp", "dummy3")
        answered, defaulted = await _records(env, build)
        assert (answered["rule"], answered["exit"]) == (1, 0)
        assert "rule" not in defaulted, "no rule matched, so none may be claimed"
        assert defaulted["exit"] == 1

    async def test_the_first_matching_rule_wins(self, env: Environment) -> None:
        """Order is the author's disambiguation tool, so the general rule goes last."""
        spec = RecordedCli(
            tool="uip",
            responses=[
                CliResponse(when={"verb": "ixp projects get proj-1"}, stdout="specific\n"),
                CliResponse(when={"verb": "ixp projects get"}, stdout="generic\n"),
            ],
        )
        build = await _apply(env, spec)
        assert (await _call(env, build, "uip", "ixp", "projects", "get", "proj-1")).stdout == "specific\n"
        assert (await _call(env, build, "uip", "ixp", "projects", "get", "proj-9")).stdout == "generic\n"

    async def test_a_rule_matches_on_flags_and_positional(self, env: Environment) -> None:
        spec = RecordedCli(
            tool="uip",
            responses=[
                CliResponse(
                    when={"verb": "ixp projects get", "positional": ["proj-1"], "flags": {"output": "json"}},
                    stdout='{"id": "proj-1"}',
                ),
                CliResponse(when={"verb": "ixp projects get"}, stdout="proj-1 (table)\n"),
            ],
        )
        build = await _apply(env, spec)
        asked_json = await _call(env, build, "uip", "ixp", "projects", "get", "proj-1", "--output", "json")
        asked_table = await _call(env, build, "uip", "ixp", "projects", "get", "proj-1")
        other = await _call(env, build, "uip", "ixp", "projects", "get", "proj-2", "--output", "json")
        assert asked_json.stdout == '{"id": "proj-1"}'
        assert asked_table.stdout == "proj-1 (table)\n"
        assert other.stdout == "proj-1 (table)\n"

    async def test_stderr_and_exit_code_are_per_rule(self, env: Environment) -> None:
        spec = RecordedCli(
            tool="uip",
            exit_code=0,
            responses=[CliResponse(when={"verb": "ixp projects get missing"}, exit_code=4, stderr="not found\n")],
        )
        build = await _apply(env, spec)
        done = await _call(env, build, "uip", "ixp", "projects", "get", "missing")
        assert (done.exit_code, done.stderr) == (4, "not found\n")
        assert (await _call(env, build, "uip", "ixp", "projects", "list")).exit_code == 0

    async def test_a_matcher_fault_is_recorded_and_the_defaults_are_served(
        self, env: Environment, tmp_path: Path
    ) -> None:
        """The shim swallows the fault so the stub does not crash, but the record must say so.

        Without `rule_error` an eval-config fault is byte-identical to a legitimate no-match, and
        the task scores as if the agent never made the call. `CliMatch` compiles at load, so the
        only way here is a corrupted shim — which is the point: the branch is defence in depth.
        """
        build = await _apply(env, _two_verbs())
        shim = f"{build.scratch}/{RECORDER_SUBDIR}/uip"
        source = (await env.read(shim)).decode("utf-8")
        broken = source.replace("def select_rule(", "def select_rule(*_bad_signature,\n", 1)
        await _write(env, tmp_path, shim, broken, mode=0o755)
        done = await _call(env, build, "uip", "ixp", "dummy1")
        assert done.exit_code == 1, "the entry defaults must still be served"
        (record,) = await _records(env, build)
        assert record["argv"] == ["ixp", "dummy1"]
        assert "rule_error" in record, "a matcher fault that leaves no trace grades as no call"


class TestTheRecorderLog:
    async def test_new_lines_returns_only_what_was_appended(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        await _call(env, build, "uip", "first")
        assert len(await log.new_lines()) == 1
        assert await log.new_lines() == []
        await _call(env, build, "uip", "second")
        fresh = await log.new_lines()
        assert len(fresh) == 1
        assert json.loads(fresh[0])["argv"] == ["second"]

    async def test_a_truncated_log_is_reported_from_zero(self, env: Environment, tmp_path: Path) -> None:
        """Under-reporting evidence is worse than repeating it: the lost line may be the one
        a negative guard forbids."""
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        for name in ("first", "second"):
            await _call(env, build, "uip", name)
        assert len(await log.new_lines()) == 2
        await _write(env, tmp_path, _log_path(build), "")
        await _call(env, build, "uip", "third")
        assert len(await log.new_lines()) == 1

    async def test_an_absent_log_is_no_lines_not_an_error(self, env: Environment) -> None:
        assert await RecorderLog(env, f"{env.scratch_root}/absent.jsonl").new_lines() == []

    async def test_a_read_after_a_failed_one_reports_the_recovery_once(self, env: Environment) -> None:
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        await _call(env, build, "uip", "first")
        _fail_reads(env, OSError("exec failed"), OSError("exec failed again"))
        failed = [*await log.new_lines(), *await log.new_lines()]
        assert unreadable_reason(failed) == "OSError: exec failed again"
        marker, lost = await log.new_lines()
        assert parse_entries([lost])[0], "the offset did not move, so the lost line comes back"
        assert unreadable_reason([*failed, marker]) is None
        assert await log.new_lines() == []

    async def test_a_log_gone_after_a_failure_is_no_recovery(self, env: Environment) -> None:
        log = RecorderLog(env, f"{env.scratch_root}/absent.jsonl")
        _fail_reads(env, OSError("exec failed"))
        lines = await log.new_lines()
        lines += await log.new_lines()
        assert lines[1:] == []
        assert unreadable_reason(lines) == "OSError: exec failed"

    @pytest.mark.parametrize("how", ["truncated", "deleted"])
    async def test_a_log_shorter_after_a_failure_is_no_recovery(
        self, env: Environment, tmp_path: Path, how: str
    ) -> None:
        """The lost lines are gone, so a read of what is left covers nothing."""
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        for name in ("first", "second"):
            await _call(env, build, "uip", name)
        assert len(await log.new_lines()) == 2
        await _call(env, build, "uip", "the-lost-call")
        _fail_reads(env, OSError("exec failed"))
        lines = await log.new_lines()
        if how == "truncated":
            await _write(env, tmp_path, _log_path(build), "")
        else:
            await env.remove(_log_path(build))
        await _call(env, build, "uip", "after")
        after = await log.new_lines()
        assert len(after) == 1
        await _call(env, build, "uip", "later")
        lines += after + await log.new_lines()
        assert unreadable_reason(lines) == "OSError: exec failed", "the failure stays unrecovered for the replicate"

    async def test_a_recovery_of_a_later_failure_leaves_a_lost_one_unrecovered(
        self, env: Environment, tmp_path: Path
    ) -> None:
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        await _call(env, build, "uip", "first")
        assert len(await log.new_lines()) == 1
        await _call(env, build, "uip", "the-lost-call")
        _fail_reads(env, OSError("lost"))
        lines = await log.new_lines()
        await _write(env, tmp_path, _log_path(build), "")
        lines += await log.new_lines()
        _fail_reads(env, OSError("recovered"))
        lines += await log.new_lines()
        await _call(env, build, "uip", "after")
        lines += await log.new_lines()
        assert unreadable_reason(lines) == "OSError: lost"

    @pytest.mark.parametrize("forged", [{"recorder_recovered": True}, {"recorder_recovered": ["0" * 32]}])
    async def test_a_recovery_the_agent_writes_into_the_log_clears_nothing(
        self, env: Environment, tmp_path: Path, forged: dict[str, object]
    ) -> None:
        """The agent replaces the log with a shorter one that holds only its own recovery line."""
        build = await _apply(env, RecordedCli(tool="uip"))
        log = RecorderLog(env, _log_path(build))
        await _call(env, build, "uip", "first")
        assert len(await log.new_lines()) == 1
        await _call(env, build, "uip", "the-lost-call")
        _fail_reads(env, OSError("exec failed"))
        lines = await log.new_lines()
        await _write(env, tmp_path, _log_path(build), json.dumps(forged) + "\n")
        lines += await log.new_lines()
        assert lines[-1] == json.dumps(forged)
        assert unreadable_reason(lines) == "OSError: exec failed"


def _fail_reads(env: Environment, *errors: Exception) -> None:
    """Make the next ``len(errors)`` reads of ``env`` raise, in order, and the rest read as before."""
    real_read = env.read
    pending = iter(errors)

    async def read(target: str) -> bytes:
        if (error := next(pending, None)) is not None:
            raise error
        return await real_read(target)

    env.read = read  # type: ignore[method-assign]


class TestTheUnreadableMarker:
    def test_a_normal_call_line_is_not_a_marker(self) -> None:
        assert unreadable_reason([json.dumps({"tool": "uip", "argv": ["uip"]})]) is None

    def test_a_line_that_is_not_json_is_not_a_marker(self) -> None:
        assert unreadable_reason(["not json"]) is None
        assert unreadable_reason(["[" * 100_000]) is None

    def test_no_lines_is_no_marker(self) -> None:
        assert unreadable_reason([]) is None

    def test_a_later_recovery_clears_the_marker(self) -> None:
        assert unreadable_reason([unreadable_line(OSError("x"), "a"), recovered_line(["a"])]) is None

    def test_a_recovery_clears_only_the_failures_it_names(self) -> None:
        lines = [unreadable_line(OSError("x"), "a"), unreadable_line(OSError("y"), "b"), recovered_line(["b"])]
        assert unreadable_reason(lines) == "OSError: x"

    def test_the_last_unrecovered_marker_is_the_reason(self) -> None:
        lines = [unreadable_line(OSError("x"), "a"), recovered_line(["a"]), unreadable_line(OSError("y"), "b")]
        assert unreadable_reason(lines) == "OSError: y"

    def test_the_markers_are_not_unusable_entries(self) -> None:
        assert parse_entries([unreadable_line(OSError("x"), "a"), recovered_line(["a"])]) == ([], 0)

    def test_a_line_with_an_argv_is_a_call_even_with_a_marker_key(self) -> None:
        """The agent can write the log, so a marker key never hides a recorded call."""
        spoofed = json.dumps({"recorder_recovered": True, "tool": "uip", "argv": ["uip", "delete"]})
        assert [argv for argv, _ in parse_entries([spoofed])[0]] == [["uip", "delete"]]

    def test_the_marker_carries_the_exception_type_and_message(self) -> None:
        assert unreadable_reason([unreadable_line(OSError("x"), "a")]) == "OSError: x"

    def test_the_last_marker_among_other_lines_names_the_reason(self) -> None:
        lines = ["", "not json", "[1]", unreadable_line(OSError("first"), "a"), unreadable_line(OSError("second"), "b")]
        assert unreadable_reason(lines) == "OSError: second"

    def test_a_message_with_quotes_and_newlines_stays_one_line(self) -> None:
        line = unreadable_line(OSError('a "quoted"\nmessage'), "a")
        assert line.splitlines() == [line]
        assert unreadable_reason([line]) == 'OSError: a "quoted"\nmessage'


class TestTheCommandsDoNotRecord:
    async def test_a_pre_run_call_leaves_no_recorder_line(self, env: Environment) -> None:
        """ADR 0011#commands-run-on-environment-path: the log holds the agent's calls only."""
        build = await _apply(env, RecordedCli(tool="ce-recorded"))
        step = CommandsStep("pre_run", [PreRunCommand(command="ce-recorded seed", fail_on_error=False)])
        await step.apply(env, build)
        assert await env.read(_log_path(build)) == b""
        await _call(env, build, "ce-recorded", "agent")
        assert b"agent" in await env.read(_log_path(build))

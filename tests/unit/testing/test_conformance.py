"""`coder_eval.testing.conformance`: the fake child, its audit, and the enforced-row check.

The helper takes the contract itself; the plan refuses an unregistered kind.
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.resources
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import DEVNULL, interrupt_then_reap
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.session import STOP_SIGNAL
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.harness_contract import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    UsageGranularity,
)
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import TrajectoryExtension, extension_of
from coder_eval.schema.records.stream import AttemptEnded, HarnessLine, ReapDone, StopRequested
from coder_eval.schema.settings import Settings
from coder_eval.testing import conformance
from coder_eval.testing.conformance import (
    _AUDIT_POLL_S,
    ADAPTER_STOP_EVENTS,
    AUDIT_NAME,
    CONFIG_FILES_VAR,
    PROMPT,
    STOP_EVENTS,
    STOP_ROW,
    BelowRange,
    Conformance,
    ConformanceKit,
    ContainerShapedEnvironment,
    ReplayCase,
    _final_audit,
    _launcher_bytes,
    _launcher_name,
    _replace_with_retry,
    assert_every_enforced_row_probed,
    assert_replays_to_the_stored_trajectory,
    assert_the_turn_stopped,
    conformance_environment,
    conformance_scenarios,
    conformance_spec,
    enforced_rows,
    read_audit,
    require_audit,
    run_conformance,
    write_fake_cli,
    write_program,
)
from coder_eval_none.harness import NoneHarness
from tests.unit.harness.conftest import install_fake, local_environment, spec_for
from tests.unit.harness.fake_adapter_harness import TWO_TOOLS, FakeAdapterHarness, adapter_files
from tests.unit.harness.fake_harness import (
    BODIES,
    FAKE_EXECUTABLE,
    FAKE_VERSION,
    RESOLVED_MODEL,
    FakeAgentConfig,
    FakeHarness,
    ResolvingHarness,
    VersionedHarness,
)


BUDGETS = RunnerBudgets(interrupt_seconds=0.5, reap_seconds=0.5)

CAPPED_CALLS = 2
"""What ``two_tools`` under ``max_tool_calls=1`` counts when stopped: it writes both calls before it reads the stop."""

LATE_STDIN = "the request the case asserts against"
"""What the child records after the turn has already ended, as a child a vendor SDK spawned does."""


PRINT_ARGV = "import sys\n\nif __name__ == '__main__':\n    print(sys.argv)\n"
"""A program that answers with its whole argv, and only when it runs as the main module."""


def script_of(program: Path) -> Path:
    """The Python source of a program `write_program` wrote: the file itself on POSIX, its ``-script.py`` on Windows."""
    return program if os.name != "nt" else program.with_name(f"{program.stem}-script.py")


def child_module(program: Path) -> ModuleType:
    """The generated child imported rather than spawned, so its two writes can be interleaved.

    Importing runs only its definitions — the work is behind ``if __name__ == "__main__"`` — and
    ``AUDIT`` is derived from ``__file__``, so it writes into the directory it was generated in.
    """
    loader = importlib.machinery.SourceFileLoader("generated_fake_child", str(script_of(program)))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _contract(
    *,
    system_prompt: Enforcement = Enforcement.UNSUPPORTED,
    permission_mode: Enforcement = Enforcement.UNSUPPORTED,
    cooperative_stop: bool = False,
) -> HarnessContract:
    return HarnessContract(
        system_prompt=system_prompt,
        system_prompt_semantics="append" if system_prompt is Enforcement.ENFORCED else None,
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=permission_mode,
        permission_modes=frozenset({PermissionMode.PLAN}) if permission_mode is Enforcement.ENFORCED else None,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=cooperative_stop,
        usage_granularity=UsageGranularity.STEP,
        timing_basis=TimingBasis.TURN_CLOCK,
    )


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    environment = local_environment(tmp_path, task_id="unit/conformance")
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


class TestTheProgramWriter:
    """`write_program`: a script with a shebang on POSIX, distlib's launcher with a zip on Windows."""

    def test_the_launcher_bytes_open_with_the_launcher_it_selects(self, tmp_path: Path) -> None:
        launcher = importlib.resources.files("distlib").joinpath(_launcher_name()).read_bytes()
        assert _launcher_bytes(tmp_path / "fake-script.py", sys.executable).startswith(launcher)

    def test_a_64_bit_intel_host_selects_t64_and_an_arm_host_t64_arm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(conformance.sysconfig, "get_platform", lambda: "win-amd64")
        assert _launcher_name() == "t64.exe"
        monkeypatch.setattr(conformance.sysconfig, "get_platform", lambda: "win-arm64")
        assert _launcher_name() == "t64-arm.exe"

    def test_the_shebang_follows_the_launcher_and_quotes_the_interpreter(self, tmp_path: Path) -> None:
        interpreter = r"C:\Program Files\Python313\python.exe"
        launcher = importlib.resources.files("distlib").joinpath(_launcher_name()).read_bytes()
        rest = _launcher_bytes(tmp_path / "fake-script.py", interpreter)[len(launcher) :]
        assert rest.startswith(f'#!"{interpreter}" -I\n'.encode())

    def test_the_tail_is_a_zip_whose_main_runs_the_script(self, tmp_path: Path) -> None:
        script = tmp_path / "fake-script.py"
        with zipfile.ZipFile(io.BytesIO(_launcher_bytes(script, sys.executable))) as archive:
            main = archive.read("__main__.py").decode("utf-8")
        assert f"runpy.run_path({str(script)!r}, run_name='__main__')" in main

    def test_python_runs_the_zip_behind_the_launcher_with_its_arguments(self, tmp_path: Path) -> None:
        script = tmp_path / "fake-script.py"
        script.write_text(PRINT_ARGV, encoding="utf-8")
        exe = tmp_path / "fake.exe"
        exe.write_bytes(_launcher_bytes(script, sys.executable))
        ran = subprocess.run(
            [sys.executable, "-I", str(exe), "a", "b"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        assert (ran.returncode, ran.stdout, ran.stderr) == (0, f"{[str(script), 'a', 'b']}\n", "")

    @pytest.mark.skipif(os.name == "nt", reason="a POSIX program is a script with a shebang; Windows writes an .exe")
    def test_on_posix_it_is_an_executable_script_whose_first_line_is_the_shebang(self, tmp_path: Path) -> None:
        program = write_program(tmp_path / "bin", "fake", PRINT_ARGV)
        assert program == tmp_path / "bin" / "fake"
        assert os.access(program, os.X_OK)
        assert program.read_text(encoding="utf-8") == f"#!{sys.executable} -I\n{PRINT_ARGV}"
        assert sorted(path.name for path in program.parent.iterdir()) == ["fake"]

    @pytest.mark.skipif(os.name != "nt", reason="the .exe launcher runs only on Windows")
    def test_on_windows_the_exe_runs_by_its_bare_name(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        directory = tmp_path / "bin"
        program = write_fake_cli(directory, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION)
        assert program == directory / f"{FAKE_EXECUTABLE}.exe"
        assert sorted(path.name for path in directory.iterdir()) == [
            f"{FAKE_EXECUTABLE}-script.py",
            f"{FAKE_EXECUTABLE}.exe",
        ]
        found = shutil.which(FAKE_EXECUTABLE, path=str(directory))
        assert found is not None
        assert Path(found).samefile(program)
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        ran = subprocess.run(
            [FAKE_EXECUTABLE, "--version"], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", check=False
        )
        assert (ran.returncode, ran.stdout.strip()) == (0, FAKE_VERSION)


class TestTheAuditReplace:
    """On Windows a reader that holds the audit open refuses its replace for a moment; the child retries."""

    def test_a_refused_replace_is_retried_until_it_lands(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source, target = tmp_path / "audit.json.part", tmp_path / "audit.json"
        source.write_text("new", encoding="utf-8")
        real_replace, calls = os.replace, []

        def refuse_twice(src: str, dst: str) -> None:
            calls.append(src)
            if len(calls) <= 2:
                raise PermissionError(dst)
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", refuse_twice)
        monkeypatch.setattr(conformance.time, "sleep", lambda _: None)
        _replace_with_retry(str(source), str(target))
        assert len(calls) == 3
        assert target.read_text(encoding="utf-8") == "new"

    def test_a_replace_refused_every_time_raises_after_fifty_tries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        def refuse(src: str, dst: str) -> None:
            calls.append(src)
            raise PermissionError(dst)

        monkeypatch.setattr(os, "replace", refuse)
        monkeypatch.setattr(conformance.time, "sleep", lambda _: None)
        with pytest.raises(PermissionError):
            _replace_with_retry("part", "audit")
        assert len(calls) == 50

    def test_the_child_carries_the_retry_as_its_own_source(self, fake_dir: Path) -> None:
        program = write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION)
        assert "def _replace_with_retry" in script_of(program).read_text(encoding="utf-8")


class TestTheFakeChild:
    async def test_it_answers_the_version_probe_without_running_the_body(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body='write("the body ran")', version="9.9.9")
        result = await env.exec([FAKE_EXECUTABLE, "--version"], path_prepend=[str(fake_dir)])
        assert result.stdout.strip() == "9.9.9"
        assert not (fake_dir / AUDIT_NAME).exists()

    async def test_its_version_flags_are_the_ones_it_was_written_with(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A kind whose probe sends ``-e`` gets its version there, and ``--version`` runs the body."""
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body='write("the body ran")', version="9.9.9", version_flags=("-e",))
        probed = await env.exec([FAKE_EXECUTABLE, "-e", "script", "entry"], path_prepend=[str(fake_dir)])
        assert probed.stdout.strip() == "9.9.9"
        ran = await env.exec([FAKE_EXECUTABLE, "--version"], path_prepend=[str(fake_dir)])
        assert "the body ran" in ran.stdout

    async def test_the_audit_records_the_argv_the_env_and_the_cwd(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="record_stdin('nothing')", version=FAKE_VERSION)
        await env.exec(
            [FAKE_EXECUTABLE, "--flag", "value"],
            cwd=str(env.workspace_root),
            env={"MARKER": "seen"},
            path_prepend=[str(fake_dir)],
        )
        audit = read_audit(fake_dir)
        assert audit.argv == ("--flag", "value")
        assert audit.env["MARKER"] == "seen"
        assert await env.realpath(audit.cwd) == await env.realpath(str(env.workspace_root))
        assert audit.stdin == "nothing"

    async def test_the_audit_reads_back_every_config_file_it_was_named(
        self, env: LocalEnvironment, fake_dir: Path, tmp_path: Path
    ) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text('{"hello": 1}', encoding="utf-8")
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION)
        await env.exec(
            [FAKE_EXECUTABLE],
            env={CONFIG_FILES_VAR: str(settings)},
            path_prepend=[str(fake_dir)],
        )
        assert read_audit(fake_dir).config_files == {str(settings): '{"hello": 1}'}

    @pytest.mark.skipif(
        os.name == "nt",
        reason="on Windows the interrupt is a tree kill (ADR 0027#windows-interrupt-kills-tree); no handler runs",
    )
    async def test_a_signal_is_logged_before_the_child_exits(self, env: LocalEnvironment, fake_dir: Path) -> None:
        install_fake(fake_dir, "hang")
        proc = await env.exec_stream([FAKE_EXECUTABLE], path_prepend=[str(fake_dir)], stdin=DEVNULL)
        # The first line proves the handler is installed: a SIGINT before that is the default one.
        assert await proc.stdout.readline() != b""
        await interrupt_then_reap(env, proc, interrupt_seconds=2.0, reap_seconds=1.0)
        assert read_audit(fake_dir).signals == ("SIGINT",)

    @pytest.mark.skipif(os.name == "nt", reason="Windows has no interval timer signal")
    def test_a_signal_handler_can_write_while_the_body_writes(self, fake_dir: Path) -> None:
        """A handler that interrupts a write in progress still gets its whole line out."""
        body = """
            handled = []
            def on_alarm(signum, frame):
                handled.append(signum)
                write("handler")
            signal.signal(signal.SIGALRM, on_alarm)
            signal.setitimer(signal.ITIMER_REAL, 0.002, 0.002)
            while len(handled) < 50:
                write("body")
            signal.setitimer(signal.ITIMER_REAL, 0)
        """
        program = write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=body, version=FAKE_VERSION)
        ran = subprocess.run(
            [str(program)], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", check=False, timeout=30
        )
        assert (ran.returncode, ran.stderr) == (0, "")
        lines = ran.stdout.splitlines()
        assert set(lines) == {"body", "handler"}
        assert lines.count("handler") >= 50

    def test_a_child_killed_hard_keeps_each_line_it_read_in_its_audit(self, fake_dir: Path) -> None:
        """A Windows ``terminate`` runs no handler and no ``finally``: the audit is rewritten at each line read.

        The child then waits on no stream: a read at the EOF that ``communicate`` gives would end the
        body and write the final audit before a Windows launcher's job kill reaches the child.
        """
        program = write_fake_cli(
            fake_dir, FAKE_EXECUTABLE, body='read_line()\nwrite("read")\ntime.sleep(60)', version=FAKE_VERSION
        )
        child = subprocess.Popen([str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        try:
            assert child.stdin is not None
            assert child.stdout is not None
            child.stdin.write("the first request\n")
            child.stdin.flush()
            assert child.stdout.readline() == "read\n"
        finally:
            child.kill()
            child.communicate()
        audit = read_audit(fake_dir)
        assert (audit.stdin, audit.final) == ("the first request", False)

    def test_a_missing_audit_is_a_missing_file(self, fake_dir: Path) -> None:
        with pytest.raises(FileNotFoundError):
            read_audit(fake_dir)


class TestTheAuditIsRewrittenWhole:
    """The child rewrites its audit while the host may already be reading the last one.

    A truncate-in-place rewrite tears that read: the reader's own descriptor keeps its offset,
    so a read that had consumed the whole first document carries on into the longer second one
    and `json.loads` reports ``Extra data``. Reading the first one WHOLE and in time is the
    quieter half of the same defect — its ``stdin`` is empty, which reads as a harness that was
    sent nothing. Both are what arch#turn-runner's fake owes every plugin's conformance suite.
    """

    @pytest.mark.skipif(
        os.name == "nt",
        reason="a rename over a file a reader holds open needs POSIX rename semantics; Windows refuses it",
    )
    def test_a_reader_that_already_opened_it_keeps_the_document_it_opened(self, fake_dir: Path) -> None:
        child = child_module(write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION))
        child._audit()
        opened = (fake_dir / AUDIT_NAME).read_bytes()
        handle = os.open(fake_dir / AUDIT_NAME, os.O_RDONLY)
        try:
            head = os.read(handle, len(opened))
            child.record_stdin("x" * 4096)
            child._audit(True)
            assert len((fake_dir / AUDIT_NAME).read_bytes()) > len(opened), "test sanity: the last audit is longer"
            tail = os.read(handle, 8192)
        finally:
            os.close(handle)
        assert tail == b"", "the reader's descriptor followed the rewrite, which is the torn read"
        assert json.loads(head) == json.loads(opened)

    def test_the_last_one_says_so_and_the_first_one_does_not(self, fake_dir: Path) -> None:
        child = child_module(write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION))
        child._audit()
        assert read_audit(fake_dir).final is False
        child._audit(True)
        assert read_audit(fake_dir).final is True

    async def test_the_run_waits_for_the_audit_the_child_writes_on_its_way_out(self, fake_dir: Path) -> None:
        child = child_module(write_fake_cli(fake_dir, FAKE_EXECUTABLE, body="pass", version=FAKE_VERSION))
        child._audit()

        async def unwind() -> None:
            await asyncio.sleep(_AUDIT_POLL_S * 3)
            child.record_stdin(LATE_STDIN)
            child._audit(True)

        unwinding = asyncio.create_task(unwind())
        try:
            audit = await _final_audit(fake_dir)
        finally:
            await unwinding
        assert audit is not None
        assert (audit.final, audit.stdin) == (True, LATE_STDIN)

    async def test_a_directory_the_child_never_wrote_into_is_not_waited_for(self, fake_dir: Path) -> None:
        assert await _final_audit(fake_dir) is None


class TestRunConformance:
    async def test_it_returns_the_audit_the_lines_and_the_turn(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version=FAKE_VERSION)
        result = await run_conformance(
            FakeHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        assert result.attempt.line.outcome is Outcome.COMPLETED
        assert result.audit is not None
        assert result.audit.argv == ()
        assert [line.src for line in result.lines if isinstance(line, HarnessLine)] == ["stdout"] * 5

    async def test_the_kit_runs_and_replays_under_the_resolved_contract(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        """A plugin that overrides `contract_for` is run and replayed under its resolution, as a real run is."""
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version=FAKE_VERSION)
        spec = replace(spec_for(env, fake_dir), config=FakeAgentConfig(model=RESOLVED_MODEL))
        result = await run_conformance(ResolvingHarness(), spec, env=env, fake_dir=fake_dir, budgets=BUDGETS)
        recorded = extension_of(result.trajectory.extra, TrajectoryExtension)
        assert recorded is not None
        resolved = ResolvingHarness.contract_for(spec.config, spec.settings, None)
        assert recorded.harness.contract == resolved != ResolvingHarness.contract
        assert_replays_to_the_stored_trajectory(result, ResolvingHarness(), prompt="go")

    async def test_a_harness_that_spawns_nothing_has_no_audit(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await run_conformance(
            NoneHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        assert result.audit is None
        assert result.attempt.line.outcome is Outcome.COMPLETED


class TestTheSpecAConformanceTurnRunsUnder:
    def test_every_field_a_case_does_not_name_has_its_default(self) -> None:
        spec = conformance_spec(FakeAgentConfig(), workspace_cwd="/workspace")
        assert (spec.prompt, spec.route, spec.settings, spec.workspace_cwd, spec.home) == (
            PROMPT,
            None,
            Settings(),
            "/workspace",
            None,
        )
        assert (spec.staged_plugin_dirs, spec.session, spec.isolation) == ((), None, "none")

    def test_a_case_overrides_any_field_by_name(self) -> None:
        spec = conformance_spec(
            FakeAgentConfig(),
            workspace_cwd="/workspace",
            home="/home/agent",
            prompt="another prompt",
            session="s-1",
            isolation="container",
            skill_roots=("/staged/plugins/skills",),
        )
        assert (spec.home, spec.prompt, spec.session, spec.isolation, spec.skill_roots) == (
            "/home/agent",
            "another prompt",
            "s-1",
            "container",
            ("/staged/plugins/skills",),
        )


class TestTheConformanceAsserts:
    async def test_the_audit_of_a_run_that_spawned_a_child_is_returned(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version=FAKE_VERSION)
        result = await run_conformance(
            FakeHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        assert require_audit(result) is result.audit

    async def test_a_run_that_spawned_nothing_has_no_audit_to_require(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        result = await run_conformance(
            NoneHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        with pytest.raises(AssertionError, match="the fake CLI never ran"):
            require_audit(result)

    async def test_a_turn_replays_to_the_trajectory_it_stored(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version=FAKE_VERSION)
        result = await run_conformance(
            FakeHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        assert_replays_to_the_stored_trajectory(result, FakeHarness(), prompt="go")
        with pytest.raises(AssertionError):
            assert_replays_to_the_stored_trajectory(result, FakeHarness(), prompt="another prompt")


class TestEnforcedRows:
    def test_the_noop_harness_conforms_with_no_probes(self) -> None:
        """A contract that enforces nothing needs no probe at all."""
        assert_every_enforced_row_probed(NoneHarness.contract, {})

    def test_a_missing_probe_fails(self) -> None:
        """A row the contract enforces and nothing probes is an error naming it."""
        with pytest.raises(AssertionError, match=r"missing \['system_prompt'\]"):
            assert_every_enforced_row_probed(_contract(system_prompt=Enforcement.ENFORCED), {})

    def test_an_extra_probe_fails(self) -> None:
        """A probe for a row the contract does not enforce is an error naming it."""
        with pytest.raises(AssertionError, match=r"extra \['system_prompt'\]"):
            assert_every_enforced_row_probed(_contract(), {"system_prompt": object()})

    def test_one_row_per_permission_mode_the_contract_names(self) -> None:
        contract = _contract(permission_mode=Enforcement.ENFORCED)
        assert enforced_rows(contract) == {"permission_mode=plan"}
        assert_every_enforced_row_probed(contract, {"permission_mode=plan": object()})


class TestTheStopRow:
    """A cooperative contract owes a stop probe; `enforced_rows`, which the bench plans from, does not name it."""

    def test_a_cooperative_contract_without_a_stop_probe_fails_naming_the_row(self) -> None:
        with pytest.raises(AssertionError, match=rf"missing \['{STOP_ROW}'\]"):
            assert_every_enforced_row_probed(_contract(cooperative_stop=True), {})

    def test_a_cooperative_contract_with_a_stop_probe_passes(self) -> None:
        assert_every_enforced_row_probed(_contract(cooperative_stop=True), {STOP_ROW: object()})

    def test_a_stop_probe_on_a_harness_that_cannot_stop_is_extra(self) -> None:
        assert NoneHarness.contract.cooperative_stop is False
        with pytest.raises(AssertionError, match=rf"extra \['{STOP_ROW}'\]"):
            assert_every_enforced_row_probed(NoneHarness.contract, {STOP_ROW: object()})

    def test_enforced_rows_never_names_the_stop(self) -> None:
        contract = _contract(permission_mode=Enforcement.ENFORCED, cooperative_stop=True)
        assert enforced_rows(contract) == {"permission_mode=plan"}


class TestAssertTheTurnStopped:
    """The kit's own stop check, on a turn the fake really stopped and on hand-broken copies of it."""

    @staticmethod
    async def _stopped(env: LocalEnvironment, fake_dir: Path, body: str = "two_tools") -> Conformance:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES[body], version=FAKE_VERSION)
        limits = RunLimits(max_tool_calls=1)
        spec = spec_for(env, fake_dir)
        return await run_conformance(FakeHarness(), spec, env=env, fake_dir=fake_dir, budgets=BUDGETS, limits=limits)

    async def test_a_turn_the_cap_stopped_passes(self, env: LocalEnvironment, fake_dir: Path) -> None:
        assert_the_turn_stopped(await self._stopped(env, fake_dir), tool_calls=CAPPED_CALLS)

    async def test_the_runner_writes_the_stop_events_in_order(self, env: LocalEnvironment, fake_dir: Path) -> None:
        """`STOP_EVENTS` is what the runner writes, so a change to it fails here and not only in a plugin."""
        result = await self._stopped(env, fake_dir)
        assert [line.event for line in result.lines if hasattr(line, "event")] == list(STOP_EVENTS)

    async def test_a_turn_stopped_after_one_call_passes_at_the_default_count(
        self, env: LocalEnvironment, fake_dir: Path
    ) -> None:
        assert_the_turn_stopped(await self._stopped(env, fake_dir, body="tool_then_ignore_sigint"))

    async def test_a_completed_turn_fails_naming_what_it_saw(self, env: LocalEnvironment, fake_dir: Path) -> None:
        write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=BODIES["clean"], version=FAKE_VERSION)
        result = await run_conformance(
            FakeHarness(), spec_for(env, fake_dir), env=env, fake_dir=fake_dir, budgets=BUDGETS
        )
        with pytest.raises(AssertionError, match="got COMPLETED"):
            assert_the_turn_stopped(result)

    async def test_a_wrong_reason_or_count_fails(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await self._stopped(env, fake_dir)
        with pytest.raises(AssertionError, match=Outcome.MODEL_TURN_CAP.value):
            assert_the_turn_stopped(result, outcome=Outcome.MODEL_TURN_CAP, tool_calls=CAPPED_CALLS)
        with pytest.raises(AssertionError, match="after 1 tool call,"):
            assert_the_turn_stopped(result)

    async def test_no_stop_requested_line_fails(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await self._stopped(env, fake_dir)
        lines = [line for line in result.lines if not isinstance(line, StopRequested)]
        with pytest.raises(AssertionError, match="stop_requested"):
            assert_the_turn_stopped(replace(result, lines=lines), tool_calls=CAPPED_CALLS)

    async def test_two_stop_requested_lines_fail(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await self._stopped(env, fake_dir)
        (stop,) = [line for line in result.lines if isinstance(line, StopRequested)]
        lines = [stop, *result.lines]
        with pytest.raises(AssertionError, match="stop_requested"):
            assert_the_turn_stopped(replace(result, lines=lines), tool_calls=CAPPED_CALLS)

    async def test_a_stop_requested_after_the_attempt_ended_fails(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await self._stopped(env, fake_dir)
        (stop,) = [line for line in result.lines if isinstance(line, StopRequested)]
        lines = [*(line for line in result.lines if line is not stop), stop]
        with pytest.raises(AssertionError, match="before"):
            assert_the_turn_stopped(replace(result, lines=lines), tool_calls=CAPPED_CALLS)

    async def test_no_attempt_ended_line_fails(self, env: LocalEnvironment, fake_dir: Path) -> None:
        result = await self._stopped(env, fake_dir)
        lines = [line for line in result.lines if not isinstance(line, AttemptEnded)]
        with pytest.raises(AssertionError, match="attempt_ended"):
            assert_the_turn_stopped(replace(result, lines=lines), tool_calls=CAPPED_CALLS)


class TestTheContainerShapedEnvironment:
    def test_it_reports_a_container_and_keeps_every_other_capability(self, tmp_path: Path) -> None:
        local_env = local_environment(tmp_path)
        shaped = ContainerShapedEnvironment(local_env.spec).capabilities
        local = local_env.capabilities
        assert shaped.isolation == "container"
        assert shaped.user == local.user


async def _kit_run(
    root: Path, *, body: str = BODIES["clean"], version: str = "2.1.0", limits: RunLimits | None = None
) -> Conformance:
    """One turn of `VersionedHarness`, whose window starts at 2.0.0, as a kit's ``run`` is."""
    fake_dir = root / "fake-bin"
    write_fake_cli(fake_dir, FAKE_EXECUTABLE, body=body, version=version)
    async with conformance_environment(root, task_id="unit/kit") as environment:
        spec = spec_for(environment, fake_dir, prompt=PROMPT)
        return await run_conformance(
            VersionedHarness(), spec, env=environment, fake_dir=fake_dir, budgets=BUDGETS, limits=limits
        )


async def _probed(_: Path) -> None:
    """A probe whose content is the harness's own business, not the kit's."""


KIT = ConformanceKit(
    contract=VersionedHarness.contract,
    run=_kit_run,
    harness=VersionedHarness,
    probes={STOP_ROW: _probed},
    session=lambda _: "s-1",
    recorded_version="2.1.0",
    below_range=BelowRange(answer="tool 1.0.0 (fake)", minimum="2.0.0"),
    replays={"complete": ReplayCase(outcome=Outcome.COMPLETED)},
)


class TestTheSharedScenarios:
    def test_the_names_follow_the_kit(self) -> None:
        assert sorted(conformance_scenarios(KIT)) == [
            "a version below the range is refused",
            "replay complete",
            "row cooperative_stop",
            "rows are probed",
            "the header carries the version",
            "the turn completes",
        ]
        bare = replace(KIT, session=None, below_range=None, replays={})
        assert sorted(conformance_scenarios(bare)) == [
            "row cooperative_stop",
            "rows are probed",
            "the header carries the version",
        ]

    @pytest.mark.parametrize("name", sorted(conformance_scenarios(KIT)))
    async def test_a_conforming_kit_passes_each(self, name: str, tmp_path: Path) -> None:
        await conformance_scenarios(KIT)[name](tmp_path)

    @pytest.mark.parametrize(
        ("name", "change", "message"),
        [
            ("the header carries the version", {"recorded_version": "9.9.9"}, "expected the header"),
            (
                "a version below the range is refused",
                {"below_range": BelowRange(answer="2.5.0", minimum="2.0.0")},
                "was not refused",
            ),
            (
                "a version below the range is refused",
                {"below_range": BelowRange(answer="tool 1.0.0 (fake)", minimum="1.9.0")},
                "does not name '1.9.0'",
            ),
            ("the turn completes", {"session": lambda _: "s-2"}, "expected the session"),
            ("replay complete", {"replays": {"complete": ReplayCase(outcome=Outcome.CRASHED)}}, "expected the turn"),
        ],
        ids=["header", "not-refused", "unnamed-minimum", "session", "outcome"],
    )
    async def test_a_kit_that_breaks_one_fails_it(
        self, name: str, change: dict[str, object], message: str, tmp_path: Path
    ) -> None:
        with pytest.raises(AssertionError, match=message):
            await conformance_scenarios(replace(KIT, **change))[name](tmp_path)

    async def test_a_probed_skill_row_needs_its_unstaged_half(self, tmp_path: Path) -> None:
        contract = KIT.contract.model_copy(update={"plugin_skills": Enforcement.ENFORCED})
        kit = replace(KIT, contract=contract, probes={"plugin_skills": _probed, STOP_ROW: _probed})
        with pytest.raises(AssertionError, match="no unstaged case"):
            await conformance_scenarios(kit)["rows are probed"](tmp_path)
        await conformance_scenarios(replace(kit, unstaged=_probed))["rows are probed"](tmp_path)


class TestTheAdapterArmThroughTheKit:
    """The kit runs an adapter harness against a fake adapter file the case injects."""

    async def test_a_cap_stop_writes_the_adapter_stop_events_and_keeps_the_adapter(self, tmp_path: Path) -> None:
        files = adapter_files(tmp_path / "fake", TWO_TOOLS + "await wait_stop()\n")
        async with conformance_environment(tmp_path / "case", adapter=files) as environment:
            spec = conformance_spec(FakeAgentConfig(), workspace_cwd=str(environment.workspace_root))
            result = await run_conformance(
                FakeAdapterHarness(),
                spec,
                env=environment,
                fake_dir=tmp_path / "bin",
                budgets=BUDGETS,
                limits=RunLimits(max_tool_calls=1),
            )
        assert result.audit is None
        assert_the_turn_stopped(result, tool_calls=CAPPED_CALLS)
        assert [line.event for line in result.lines if hasattr(line, "event")] == list(ADAPTER_STOP_EVENTS)
        reaped = next(line for line in result.lines if isinstance(line, ReapDone))
        assert reaped.signal == STOP_SIGNAL

    async def test_an_adapter_harness_names_its_files_and_any_other_none(self, tmp_path: Path) -> None:
        async with conformance_environment(tmp_path / "cli", harness=FakeHarness) as environment:
            assert environment.spec.adapter is None
        with pytest.raises(ModuleNotFoundError, match=r"tests\.adapter is not installed"):
            async with conformance_environment(tmp_path / "adapter", harness=FakeAdapterHarness):
                pass


async def test_the_kit_home_is_the_user_profile_on_windows(tmp_path: Path) -> None:
    """``Path.expanduser`` reads ``USERPROFILE`` on Windows and ``HOME`` elsewhere."""
    async with conformance_environment(tmp_path) as environment:
        environ = environment.spec.environ
    assert environ.get("USERPROFILE") == (environ["HOME"] if os.name == "nt" else None)

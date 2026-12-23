"""`pre_run` and `post_run`, over every driver."""

from __future__ import annotations

import shlex
from typing import Any, cast

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.commands import COMMAND_OUTPUT_MAX_CHARS, CommandsStep
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import BuildError, EnvError, Environment
from coder_eval.schema.inputs.task import PostRunCommand, PreRunCommand
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.execution import CommandResult
from tests.contract.env.conftest import python_command, shim
from tests.hermetic import host_shell


async def _run(env: Environment, *commands: PreRunCommand | PostRunCommand) -> list[CommandResult]:
    """The commands through the step that runs them, and the results it filed on the build."""
    build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
    if commands and isinstance(commands[0], PostRunCommand):
        await CommandsStep("post_run", cast("list[PostRunCommand]", list(commands))).apply(env, build)
        return build.post_run
    await CommandsStep("pre_run", cast("list[PreRunCommand]", list(commands))).apply(env, build)
    return build.pre_run


_CAT_OUT = host_shell("cat out.txt", "type out.txt")


class TestPreRun:
    async def test_a_command_succeeds_and_reports_its_output(self, env: Environment) -> None:
        results = await _run(env, PreRunCommand(command="echo hello"))
        assert len(results) == 1
        assert results[0].exit_code == 0
        assert results[0].stdout.strip() == "hello"

    async def test_a_command_may_use_pipes_and_redirects(self, env: Environment) -> None:
        dashed = python_command(env, "import sys; print('-'.join(sys.stdin.read().split()))")
        results = await _run(
            env, PreRunCommand(command=f"echo one two | {dashed} > out.txt"), PreRunCommand(command=_CAT_OUT)
        )
        assert results[-1].stdout.strip() == "one-two"

    async def test_several_commands_run_in_order(self, env: Environment) -> None:
        results = await _run(
            env,
            PreRunCommand(command="echo first > order.txt"),
            PreRunCommand(command="echo second >> order.txt"),
            PreRunCommand(command=host_shell("cat order.txt", "type order.txt")),
        )
        assert results[-1].stdout.split() == ["first", "second"]

    async def test_the_working_directory_is_the_workspace(self, env: Environment) -> None:
        results = await _run(env, PreRunCommand(command=python_command(env, "import os; print(os.getcwd())")))
        assert await env.realpath(results[0].stdout.strip()) == await env.realpath(str(env.workspace_root))

    async def test_output_is_truncated(self, env: Environment) -> None:
        """The whole output would otherwise reach the record and, through it, a judge prompt."""
        results = await _run(env, PreRunCommand(command=_print_x(env, COMMAND_OUTPUT_MAX_CHARS * 2)))
        assert len(results[0].stdout) == COMMAND_OUTPUT_MAX_CHARS

    async def test_a_failure_aborts_when_fail_on_error_is_set(self, env: Environment) -> None:
        with pytest.raises(BuildError, match="exit 3") as raised:
            await _run(env, PreRunCommand(command="exit 3"))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_a_timeout_aborts_when_fail_on_error_is_set(self, env: Environment) -> None:
        with pytest.raises(BuildError, match="timed out") as raised:
            await _run(env, PreRunCommand(command=_sleep(env), timeout=1))
        assert raised.value.boundary is FailureBoundary.TASK

    async def test_the_failing_result_is_captured_before_the_abort(self, env: Environment) -> None:
        with pytest.raises(BuildError) as raised:
            await _run(env, PreRunCommand(command=host_shell("echo why >&2; exit 4", "echo why 1>&2 & exit /b 4")))
        assert raised.value.results[-1].exit_code == 4
        assert raised.value.results[-1].stderr.strip() == "why"

    async def test_a_command_that_raises_keeps_the_results_before_it(
        self, env: Environment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_exec = env.exec

        async def exec_(cmd: str, **kwargs: Any) -> CommandResult:
            if cmd == "echo second":
                raise EnvError("the environment stopped")
            return await real_exec(cmd, **kwargs)

        monkeypatch.setattr(env, "exec", exec_)
        build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
        step = CommandsStep("pre_run", [PreRunCommand(command="echo first"), PreRunCommand(command="echo second")])
        with pytest.raises(BuildError, match="the environment stopped") as raised:
            await step.apply(env, build)
        assert [result.command for result in raised.value.results] == ["echo first"]
        assert raised.value.boundary is FailureBoundary.FRAMEWORK
        assert [result.command for result in build.pre_run] == ["echo first"]

    async def test_later_commands_are_skipped_after_an_abort(self, env: Environment) -> None:
        with pytest.raises(BuildError) as raised:
            await _run(
                env,
                PreRunCommand(command="echo ran > first.txt"),
                PreRunCommand(command="exit 1"),
                PreRunCommand(command="echo ran > third.txt"),
            )
        assert len(raised.value.results) == 2
        assert not await env.exists(f"{env.workspace_root}/third.txt")

    async def test_a_failure_does_not_abort_when_fail_on_error_is_clear(self, env: Environment) -> None:
        results = await _run(
            env,
            PreRunCommand(command="exit 5", fail_on_error=False),
            PreRunCommand(command="echo after"),
        )
        assert results[0].exit_code == 5
        assert results[1].stdout.strip() == "after"

    async def test_a_timeout_does_not_abort_when_fail_on_error_is_clear(self, env: Environment) -> None:
        results = await _run(env, PreRunCommand(command=_sleep(env), timeout=1, fail_on_error=False))
        assert results[0].exit_code is None
        assert "timed out" in (results[0].error or "")

    async def test_a_command_that_cannot_start_aborts_when_fail_on_error_is_set(self, env: Environment) -> None:
        with pytest.raises(BuildError):
            await _run(env, PreRunCommand(command="coder-eval-no-such-binary"))

    async def test_a_command_that_cannot_start_does_not_abort_when_fail_on_error_is_clear(
        self, env: Environment
    ) -> None:
        results = await _run(env, PreRunCommand(command="coder-eval-no-such-binary", fail_on_error=False))
        assert results[0].exit_code != 0

    async def test_the_step_runs_the_commands_over_the_build_overlay(self, env: Environment) -> None:
        """A `pre_run` sees what the agent sees, e.g. the version-sync switch."""
        build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
        build.env_overlay["CE_PROBE"] = "seen"
        probe = python_command(env, "import os; open('probe.txt', 'w').write(os.environ['CE_PROBE'])")
        step = CommandsStep("pre_run", [PreRunCommand(command=probe)])
        await step.apply(env, build)
        assert (await env.read(f"{env.workspace_root}/probe.txt")).decode() == "seen"


class TestPostRun:
    async def test_a_command_succeeds(self, env: Environment) -> None:
        results = await _run(env, PostRunCommand(command="echo done"))
        assert results[0].stdout.strip() == "done"

    async def test_a_failure_never_aborts(self, env: Environment) -> None:
        """`post_run` runs after the verdict, so nothing it does may change one."""
        results = await _run(env, PostRunCommand(command="exit 9"), PostRunCommand(command="echo after"))
        assert results[0].exit_code == 9
        assert results[1].stdout.strip() == "after"

    async def test_a_command_may_use_pipes(self, env: Environment) -> None:
        count = python_command(env, "import sys; print(len(sys.stdin.read().split()))")
        results = await _run(env, PostRunCommand(command=f"echo a b | {count}"))
        assert results[0].stdout.strip() == "2"

    async def test_a_timeout_is_a_result(self, env: Environment) -> None:
        results = await _run(env, PostRunCommand(command=_sleep(env), timeout=1))
        assert results[0].exit_code is None
        assert "timed out" in (results[0].error or "")

    async def test_several_commands_run_in_order(self, env: Environment) -> None:
        results = await _run(env, PostRunCommand(command="echo one"), PostRunCommand(command="echo two"))
        assert [r.stdout.strip() for r in results] == ["one", "two"]

    async def test_the_working_directory_is_the_workspace(self, env: Environment) -> None:
        results = await _run(env, PostRunCommand(command=python_command(env, "import os; print(os.getcwd())")))
        assert await env.realpath(results[0].stdout.strip()) == await env.realpath(str(env.workspace_root))

    async def test_output_is_truncated(self, env: Environment) -> None:
        results = await _run(env, PostRunCommand(command=_print_x(env, COMMAND_OUTPUT_MAX_CHARS * 2)))
        assert len(results[0].stdout) == COMMAND_OUTPUT_MAX_CHARS


class TestTheTaskDirectory:
    async def test_a_command_sees_no_task_directory(self, env: Environment) -> None:
        """ADR 0011#task-directory-never-staged: no variable names one, and no copy is staged."""
        pre = await _run(env, PreRunCommand(command=_print_task_dir(env)))
        post = await _run(env, PostRunCommand(command=_print_task_dir(env)))
        assert (pre[0].stdout.strip(), post[0].stdout.strip()) == ("None", "None")
        assert not await env.exists(f"{env.scratch_root}/task_dir")


PROBE = "ce-mock-probe"
"""A command name that is on no PATH and is no shell builtin, so only a mock can answer it."""


def _mocked_build(env: Environment) -> WorkspaceBuild:
    return WorkspaceBuild(
        root=env.workspace_root,
        scratch=env.scratch_root,
        ignore=effective_ignore_patterns(),
        path_prepend=[f"{env.workspace_root}/mocks"],
    )


class TestMockPath:
    """ADR 0011#commands-run-on-environment-path: a command never finds a mock through PATH."""

    async def test_a_pre_run_command_does_not_find_a_mock(self, env: Environment) -> None:
        await shim(env, f"{env.workspace_root}/mocks/{PROBE}", "mocked")
        build = _mocked_build(env)
        await CommandsStep("pre_run", [PreRunCommand(command=PROBE, fail_on_error=False)]).apply(env, build)
        assert build.pre_run[0].exit_code != 0
        assert "mocked" not in build.pre_run[0].stdout
        assert (await env.exec([PROBE], path_prepend=build.path_prepend)).stdout.strip() == "mocked"

    async def test_a_post_run_command_does_not_find_a_mock(self, env: Environment) -> None:
        await shim(env, f"{env.workspace_root}/mocks/{PROBE}", "mocked")
        build = _mocked_build(env)
        await CommandsStep("post_run", [PostRunCommand(command=PROBE)]).apply(env, build)
        assert build.post_run[0].exit_code != 0
        assert "mocked" not in build.post_run[0].stdout

    async def test_a_logging_mock_gets_no_line_from_pre_run(self, env: Environment) -> None:
        if env.capabilities.isolation == "none":
            pytest.skip("a local pre_run would reach the host's own uip; the docker drivers have none")
        mocks = f"{env.workspace_root}/mocks"
        log = shlex.quote(f"{mocks}/calls.log")
        script = shlex.quote(f'#!/bin/sh\necho "$@" >> {log}\n')
        await env.exec(f"mkdir -p {shlex.quote(mocks)} && printf {script} > {mocks}/uip && chmod +x {mocks}/uip")
        build = _mocked_build(env)
        await CommandsStep("pre_run", [PreRunCommand(command="uip seed-call || true", fail_on_error=False)]).apply(
            env, build
        )
        assert not await env.exists(f"{mocks}/calls.log")
        await env.exec(["uip", "agent-call"], path_prepend=build.path_prepend)
        assert (await env.read(f"{mocks}/calls.log")).decode() == "agent-call\n"


async def test_no_commands_runs_nothing(env: Environment) -> None:
    assert await _run(env) == []


def _sleep(env: Environment) -> str:
    return python_command(env, "import time; time.sleep(30)")


def _print_x(env: Environment, count: int) -> str:
    """``count`` characters, as lines of ``x``: the stream reader takes one line at a time."""
    return python_command(env, f"import sys; sys.stdout.write(('x' + chr(10)) * {count // 2})")


def _print_task_dir(env: Environment) -> str:
    return python_command(env, "import os; print(os.environ.get('TASK_DIR'))")

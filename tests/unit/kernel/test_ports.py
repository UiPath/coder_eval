"""``Workspace`` and ``LiveVerdict``: shapes the layers above implement, named in the kernel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath

from coder_eval.kernel.ports import LiveVerdict, Verdict, Workspace
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.inputs.criteria.trajectory import CommandExecutedCriterion
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.execution import CommandResult
from tests import factories
from tests.fakes import StubVerdict


class StubWorkspace:
    """The smallest thing that satisfies the protocol, used here as the type check."""

    def __init__(self, files: dict[str, str]) -> None:
        self._files = files
        self.env_seen: Mapping[str, str] | None = None
        self.path_prepend_seen: Sequence[str] = ()

    @property
    def root(self) -> PurePosixPath:
        return PurePosixPath("/workspace")

    async def read_text(self, path: str) -> str:
        if path not in self._files:
            raise FileNotFoundError(path)
        return self._files[path]

    async def exists(self, path: str) -> bool:
        return path in self._files

    async def label(self, path: str) -> str:
        matches = sorted(name for name in self._files if name.endswith(path.removeprefix("*")))
        return matches[0] if len(matches) == 1 else path

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        self.env_seen = env
        self.path_prepend_seen = path_prepend
        return CommandResult(command=cmd, exit_code=0, stdout="ok", duration_ms=timeout_seconds)


def _criterion() -> LiveSuccessCriterion:
    return CommandExecutedCriterion(description="ran ls", command_pattern="ls")


class TestWorkspace:
    def test_an_async_stub_satisfies_the_protocol(self) -> None:
        """Every reader is a `docker exec` under one driver, so the protocol is async (arch#environment)."""
        assert isinstance(StubWorkspace({}), Workspace)

    async def test_run_returns_the_record_type(self) -> None:
        """arch#workspace-builder-workspace-protocol names an ``ExecResult``.

        The record type already has every field.
        """
        result = await StubWorkspace({}).run("ls", timeout_seconds=30, env={})
        assert isinstance(result, CommandResult)
        assert result.command == "ls"

    async def test_run_takes_the_environment_explicitly(self) -> None:
        """R06: nothing inherits the host's environment."""
        workspace = StubWorkspace({})
        await workspace.run("ls", timeout_seconds=1, env={"PATH": "/bin"})
        assert workspace.env_seen == {"PATH": "/bin"}

    async def test_run_prepends_by_parameter_rather_than_by_overlay(self) -> None:
        """An overlay replaces PATH; under docker nobody on the host knows what it replaced."""
        workspace = StubWorkspace({})
        await workspace.run("ls", timeout_seconds=1, env={}, path_prepend=["/opt/bin"])
        assert workspace.path_prepend_seen == ["/opt/bin"]

    async def test_a_missing_file_raises_rather_than_returning_empty(self) -> None:
        import pytest

        with pytest.raises(FileNotFoundError):
            await StubWorkspace({}).read_text("nope.txt")

    async def test_the_readers_answer_over_the_files_it_holds(self) -> None:
        workspace = StubWorkspace({"a.py": "print()", "b.txt": "hi"})
        assert await workspace.exists("a.py")
        assert not await workspace.exists("c.md")
        assert workspace.root == PurePosixPath("/workspace")

    async def test_label_names_the_one_file_a_pattern_resolved_to(self) -> None:
        workspace = StubWorkspace({"a.py": "print()", "b.txt": "hi"})
        assert await workspace.label("*.py") == "a.py"
        assert await workspace.label("*.md") == "*.md"

    def test_an_object_missing_a_method_is_not_a_workspace(self) -> None:
        class Partial:
            async def exists(self, path: str) -> bool:
                return False

        assert not isinstance(Partial(), Workspace)


class TestLiveVerdict:
    def test_a_stub_satisfies_the_protocol(self) -> None:
        assert isinstance(StubVerdict(_criterion(), ["undecided"]), LiveVerdict)

    def test_it_carries_the_criterion_with_its_weight_and_policy(self) -> None:
        verdict = StubVerdict(_criterion(), ["undecided"])
        assert verdict.criterion.weight == 1.0
        assert verdict.criterion.description == "ran ls"

    def test_it_decides_over_the_trajectory_so_far(self) -> None:
        criterion = _criterion()

        class PassOnACall:
            @property
            def criterion(self) -> LiveSuccessCriterion:
                return criterion

            def decide(self, trajectory: Trajectory) -> Verdict:
                return "pass" if views.tool_calls(trajectory) else "undecided"

        verdict = PassOnACall()
        empty = factories.trajectory([factories.user_step(1, 1), factories.agent_step(2, 1)])
        with_call = factories.trajectory([factories.user_step(1, 1), factories.tool_step(2, 1)])
        assert isinstance(verdict, LiveVerdict)
        assert [verdict.decide(with_call), verdict.decide(empty)] == ["pass", "undecided"]

    def test_an_object_without_a_criterion_is_not_a_live_verdict(self) -> None:
        class Partial:
            def decide(self, trajectory: Trajectory) -> Verdict:
                return "undecided"

        assert not isinstance(Partial(), LiveVerdict)

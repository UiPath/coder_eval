"""The ``coder_eval.workspace`` registry: what loads, in what order, and where a step's overlay lands."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Iterable
from pathlib import Path

import pytest

from coder_eval.env import registry
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.commands import CommandsStep
from coder_eval.env.plugins import PluginStep
from coder_eval.env.protocol import BuildError, Environment
from coder_eval.env.registry import WORKSPACE_GROUP, WorkspaceRegistryError, builder_steps, load_builder_steps
from coder_eval.env.steps import MockPathStep, ReinstallStep, TemplateStep
from coder_eval.env.workspace import build_steps, build_workspace, regrade_steps
from coder_eval.harness.launch import LaunchSpec, launch_spec, overlay
from coder_eval.kernel.entry_points import SPI_VERSION
from coder_eval.schema.records.common import FailureBoundary
from coder_eval.schema.records.plan import StagedPlugins
from coder_eval.schema.settings import Settings
from coder_eval.testing.conformance import conformance_environment
from tests.hermetic import hermetic_path
from tests.unit.harness.test_launch import _build, _plan


class DemoStep:
    """A `BuilderStep` a vendor package would register: it publishes one overlay variable."""

    spi_version = SPI_VERSION

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        build.env_overlay["DEMO_DIR"] = f"{build.scratch}/demo"


class OtherStep:
    spi_version = SPI_VERSION

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        return


class HomeStealingStep:
    """A step that writes a name the build owns."""

    spi_version = SPI_VERSION

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        build.env_overlay["HOME"] = "/elsewhere"


class TaskRefusingStep:
    """A step that knows the task is wrong."""

    spi_version = SPI_VERSION

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        raise BuildError("the task names a file that is not there", boundary=FailureBoundary.TASK)


class BuggyStep:
    """A step with a bug of its own."""

    spi_version = SPI_VERSION

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        raise ValueError("a step's own bug")


class NotAStep:
    """No ``apply``: the registry's own refusal."""


class UnversionedStep:
    """A step that names no SPI."""

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        return


class FutureStep:
    """A step written against an SPI this coder_eval does not provide."""

    spi_version = SPI_VERSION + 1

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        return


class ArgumentStep:
    """A step the builder cannot construct: its ``__init__`` needs an argument."""

    spi_version = SPI_VERSION

    def __init__(self, root: str) -> None:
        self.root = root

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        return


def entry_point(name: str, value: str) -> importlib.metadata.EntryPoint:
    return importlib.metadata.EntryPoint(name=name, value=value, group=WORKSPACE_GROUP)


def points(*entries: importlib.metadata.EntryPoint) -> object:
    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return list(entries) if group == WORKSPACE_GROUP else []

    return discover


HERE = __name__


@pytest.fixture(autouse=True)
def _fresh_registry() -> Iterable[None]:
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


class TestLoadBuilderSteps:
    def test_it_returns_the_classes_in_entry_point_name_order(self) -> None:
        loaded = load_builder_steps(
            entry_points=points(entry_point("zeta", f"{HERE}:OtherStep"), entry_point("alpha", f"{HERE}:DemoStep"))  # type: ignore[arg-type]
        )
        assert loaded == (DemoStep, OtherStep)

    def test_an_empty_group_registers_nothing(self) -> None:
        assert load_builder_steps(entry_points=points()) == ()  # type: ignore[arg-type]

    def test_a_class_without_apply_is_refused(self) -> None:
        with pytest.raises(WorkspaceRegistryError, match="not a BuilderStep class with `apply`"):
            load_builder_steps(entry_points=points(entry_point("bad", f"{HERE}:NotAStep")))  # type: ignore[arg-type]

    def test_an_object_that_is_not_a_class_is_refused(self) -> None:
        with pytest.raises(WorkspaceRegistryError, match="not a BuilderStep class"):
            load_builder_steps(entry_points=points(entry_point("sep", "os.path:sep")))  # type: ignore[arg-type]

    def test_a_step_that_declares_no_spi_version_is_refused(self) -> None:
        with pytest.raises(WorkspaceRegistryError, match=r"'old': .*UnversionedStep declares no `spi_version`"):
            load_builder_steps(entry_points=points(entry_point("old", f"{HERE}:UnversionedStep")))  # type: ignore[arg-type]

    def test_a_step_written_against_another_spi_is_refused(self) -> None:
        with pytest.raises(
            WorkspaceRegistryError,
            match=rf"FutureStep was written against coder_eval SPI {SPI_VERSION + 1}, but this coder_eval provides",
        ):
            load_builder_steps(entry_points=points(entry_point("new", f"{HERE}:FutureStep")))  # type: ignore[arg-type]

    def test_a_step_whose_init_needs_an_argument_is_refused(self) -> None:
        """The builder constructs every step with no arguments; the class is never built here."""
        with pytest.raises(WorkspaceRegistryError, match=r"ArgumentStep cannot be constructed with no arguments"):
            load_builder_steps(entry_points=points(entry_point("arg", f"{HERE}:ArgumentStep")))  # type: ignore[arg-type]

    def test_an_entry_point_that_will_not_load_fails_fast(self) -> None:
        with pytest.raises(WorkspaceRegistryError):
            load_builder_steps(entry_points=points(entry_point("gone", "coder_eval.nowhere:Step")))  # type: ignore[arg-type]

    def test_a_name_claimed_twice_is_refused(self) -> None:
        twice = points(entry_point("s", f"{HERE}:DemoStep"), entry_point("s", f"{HERE}:OtherStep"))
        with pytest.raises(WorkspaceRegistryError):
            load_builder_steps(entry_points=twice)  # type: ignore[arg-type]

    def test_the_memo_serves_what_was_loaded(self) -> None:
        load_builder_steps(entry_points=points(entry_point("demo", f"{HERE}:DemoStep")))  # type: ignore[arg-type]
        assert builder_steps() == (DemoStep,)

    def test_the_installed_extra_registers_the_uipath_step(self) -> None:
        pytest.importorskip("coder_eval_uipath")
        names = [step.__name__ for step in load_builder_steps()]
        assert "PluginToolsStep" in names


class TestTheSteps:
    def test_a_registered_step_runs_after_the_plugins_and_before_pre_run(self, tmp_path: Path) -> None:
        load_builder_steps(entry_points=points(entry_point("demo", f"{HERE}:DemoStep")))  # type: ignore[arg-type]
        staged = StagedPlugins(sources=["/host/a/tool"], skills_offered=["alpha"])
        steps = build_steps(_plan(staged=staged), host_home=tmp_path)
        kinds = [type(step) for step in steps]
        assert kinds.index(PluginStep) < kinds.index(DemoStep) < kinds.index(CommandsStep)
        assert kinds.index(CommandsStep) == len(kinds) - 1
        last = steps[-1]
        assert isinstance(last, CommandsStep)
        assert last.phase == "pre_run"

    async def test_a_step_that_writes_a_reserved_name_fails_the_build(self, tmp_path: Path) -> None:
        """`RESERVED_OVERLAY_NAMES`: HOME is the build's and PATH is the prepend; a step cannot take either."""
        load_builder_steps(entry_points=points(entry_point("thief", f"{HERE}:HomeStealingStep")))  # type: ignore[arg-type]
        async with conformance_environment(tmp_path, environ={"PATH": hermetic_path()}) as env:
            with pytest.raises(BuildError, match=r"HomeStealingStep put \['HOME'\] on the overlay") as raised:
                await build_workspace(env, _plan(), host_home=tmp_path / "host-home")
            assert raised.value.boundary is FailureBoundary.FRAMEWORK

    async def test_a_step_boundary_survives_the_re_raise(self, tmp_path: Path) -> None:
        load_builder_steps(entry_points=points(entry_point("refuser", f"{HERE}:TaskRefusingStep")))  # type: ignore[arg-type]
        async with conformance_environment(tmp_path, environ={"PATH": hermetic_path()}) as env:
            with pytest.raises(BuildError, match="not there") as raised:
                await build_workspace(env, _plan(), host_home=tmp_path / "host-home")
            assert raised.value.boundary is FailureBoundary.TASK

    async def test_any_other_exception_of_a_step_is_the_framework(self, tmp_path: Path) -> None:
        load_builder_steps(entry_points=points(entry_point("buggy", f"{HERE}:BuggyStep")))  # type: ignore[arg-type]
        async with conformance_environment(tmp_path, environ={"PATH": hermetic_path()}) as env:
            with pytest.raises(BuildError, match="BuggyStep failed") as raised:
                await build_workspace(env, _plan(), host_home=tmp_path / "host-home")
            assert raised.value.boundary is FailureBoundary.FRAMEWORK

    async def test_a_step_that_writes_its_own_name_builds(self, tmp_path: Path) -> None:
        load_builder_steps(entry_points=points(entry_point("demo", f"{HERE}:DemoStep")))  # type: ignore[arg-type]
        async with conformance_environment(tmp_path, environ={"PATH": hermetic_path()}) as env:
            build = await build_workspace(env, _plan(), host_home=tmp_path / "host-home")
        assert build.env_overlay == {"DEMO_DIR": f"{build.scratch}/demo"}

    def test_no_registered_step_adds_nothing(self, tmp_path: Path) -> None:
        load_builder_steps(entry_points=points())  # type: ignore[arg-type]
        kinds = [type(step) for step in build_steps(_plan(), host_home=tmp_path)]
        assert DemoStep not in kinds
        assert kinds[-1] is CommandsStep


class TestTheRegradeSteps:
    """A detached grade runs the run's order over an adopted workspace."""

    @pytest.mark.parametrize(
        ("copy_from", "expected"),
        [
            (None, [MockPathStep, ReinstallStep, DemoStep]),
            (Path("/copied"), [TemplateStep, MockPathStep, ReinstallStep, DemoStep]),
        ],
        ids=["adopted", "copy"],
    )
    def test_the_order_is_copy_mocks_reinstall_then_registered(
        self, copy_from: Path | None, expected: list[type]
    ) -> None:
        load_builder_steps(entry_points=points(entry_point("demo", f"{HERE}:DemoStep")))  # type: ignore[arg-type]
        steps = regrade_steps(_plan(), copy_from=copy_from)
        assert [type(step) for step in steps] == expected


def _spec(build: WorkspaceBuild) -> LaunchSpec:
    return launch_spec(_plan(), build, prompt="go", settings=Settings(), isolation="none")


class TestTheOverlayReachesTheAgent:
    def test_launch_spec_copies_the_builds_overlay(self) -> None:
        build = _build(env_overlay={"PLUGIN_TOOLS_DIR": "/scratch/tools"})
        spec = _spec(build)
        assert spec.env_overlay == {"PLUGIN_TOOLS_DIR": "/scratch/tools"}
        assert spec.env_overlay is not build.env_overlay

    def test_overlay_sits_between_the_home_and_the_launch_env(self) -> None:
        build = _build(env_overlay={"PLUGIN_TOOLS_DIR": "/scratch/tools", "HOME": "/never", "K": "build"})
        merged = overlay(_spec(build), {"K": "launch"})
        assert merged == {"HOME": "/never", "PLUGIN_TOOLS_DIR": "/scratch/tools", "K": "launch"}

    def test_a_spec_without_a_home_carries_the_overlay_alone(self) -> None:
        assert overlay(_spec(_build(home=None, env_overlay={"A": "1"})), {}) == {"A": "1"}

    def test_the_default_overlay_is_empty(self) -> None:
        assert LaunchSpec.__dataclass_fields__["env_overlay"].default_factory is dict  # type: ignore[misc]

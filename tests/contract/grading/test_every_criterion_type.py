"""Every criterion type a task may declare grades a real run.

Two tests. The cheap one reads every task under `tasks/` and asserts its criterion types are
servable. The heavy one composes, once per criterion TYPE, exactly what the pipeline's `grade` does:
`compile_plan`, a `LocalEnvironment`, `build_workspace`, a `none` turn through `TurnRunner`,
`env.sweep()`, `prepare_grade`, and `check_all` over the prepared workspace. A type may end up
``evaluated`` or ``not_evaluated``; ``error`` means the checker could not run at all, which is
what this gate exists to catch.

Once per type, not once per task: one environment start costs about two seconds, and ninety-odd
task pairs would cost minutes for no extra coverage.
"""

from __future__ import annotations

import importlib.metadata
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _pytest.mark.structures import ParameterSet

from coder_eval.env import host
from coder_eval.env.grade_env import GradeMaterial, prepare_grade
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec
from coder_eval.env.workspace import build_workspace
from coder_eval.grading.checkers import Evidence, JudgeServices, check_all
from coder_eval.grading.judge import LLMExecutor
from coder_eval.grading.registry import BUILTIN_ENTRIES, checkers
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.launch import launch_spec, requested_of
from coder_eval.harness.registry import HARNESS_GROUP, load_harnesses
from coder_eval.harness.registry import _reset_for_tests as reset_registry
from coder_eval.harness.runner import TurnRunner
from coder_eval.resolve.load import load_experiments, load_task
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, TaskPlan, compile_plan
from coder_eval.schema.inputs.agent_config import _reset_kind_configs as reset_kind_configs
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.schema.settings import Settings
from coder_eval_none.harness import NoneHarness
from tests.corpus import own_task_files
from tests.fakes import FakeJudgeTransport
from tests.unit.grading.fake_judge_harness import JUDGE_KIND, FakeJudgeHarness, JudgeScript, judge_adapter_files


REPO = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RUN_ID = "2026-03-04_12-00-00"

JUDGE_TYPES = frozenset({"agent_judge"})
"""Graded on the fixture, not the corpus: the corpus judge names `claude-code`, which needs a login."""

FAKE_JUDGE_MODULE = "tests.unit.grading.fake_judge_harness"

VENDOR_TYPES = frozenset({"uipath_eval"})
"""Behind the ``[uipath]`` extra (arch#uipath): graded here when it is installed, skipped when it is not."""

SH_MOCKED = frozenset({"uipath_eval"})
"""The fixtures whose mock on the PATH is a ``#!/bin/sh`` script."""

SH_MOCK = pytest.mark.skipif(
    os.name == "nt", reason="the fixture's mock is a #!/bin/sh script; a Windows PATH cannot run it"
)


@pytest.fixture(autouse=True)
def fake_judge_kind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The fake judge kind and its adapter beside the real six, answering every judge with a full score."""
    monkeypatch.setattr("coder_eval.grading.agent_judge.adapter_files_of", judge_adapter_files)
    point = importlib.metadata.EntryPoint(
        name=JUDGE_KIND, value=f"{FAKE_JUDGE_MODULE}:FakeJudgeHarness", group=HARNESS_GROUP
    )
    load_harnesses()
    load_harnesses(entry_points=lambda group: [point] if group == HARNESS_GROUP else [])
    FakeJudgeHarness.script = JudgeScript(verdicts=[{"score": 1.0, "rationale": "canned", "findings": ["gate"]}])
    try:
        yield
    finally:
        FakeJudgeHarness.script = JudgeScript()
        reset_registry()
        reset_kind_configs()
        load_harnesses()


def gate_checkers() -> dict[str, object]:
    """The registry's map with the judge's transport swapped for the canned one."""
    return {**checkers(), "llm_judge": LLMExecutor(transport_factory=lambda route, settings: FakeJudgeTransport())}


def corpus_tasks() -> list[Path]:
    """Every task YAML the corpus ships, the vendored third-party samples excluded."""
    return [path for path in own_task_files() if "samples" not in path.parts]


def declared_types() -> dict[str, Path]:
    """Criterion type -> the first task in sorted path order that declares it.

    The harness registry is loaded first: a task names an ``agent.type``, and the kind configs
    are a projection of the installed plugins.
    """
    load_harnesses()
    first: dict[str, Path] = {}
    for path in corpus_tasks():
        loaded = load_task(path, environ={})
        if loaded.task is None:
            continue
        for criterion in loaded.task.success_criteria:
            first.setdefault(criterion.type, path)
    return first


def gradeable_cases() -> list[ParameterSet]:
    """One case per criterion type: a corpus task where there is one, else a local fixture."""
    cases = [
        pytest.param(type_name, path, id=type_name)
        for type_name, path in sorted(declared_types().items())
        if type_name not in JUDGE_TYPES
    ]
    for fixture in sorted(FIXTURES.iterdir()):
        if not fixture.is_dir():
            continue
        needs_extra = fixture.name in VENDOR_TYPES and fixture.name not in checkers()
        marks = [pytest.mark.skip(reason="the [uipath] extra is not installed")] if needs_extra else []
        if fixture.name in SH_MOCKED:
            marks.append(SH_MOCK)
        cases.append(pytest.param(fixture.name, fixture / "task.yaml", id=fixture.name, marks=marks))
    return cases


CASES = gradeable_cases()
"""Built once: the corpus is read at collection, not per case."""


def test_every_criterion_type_the_corpus_declares_is_servable() -> None:
    """The cheap half: no task may name a type nothing can grade."""
    declared = set(declared_types())
    assert declared, "the corpus must declare some criteria, or this gate measures nothing"
    assert declared <= set(checkers()), f"unservable: {sorted(declared - set(checkers()))}"


def test_every_registered_plugin_type_has_a_fixture() -> None:
    """Every type an extra registers has a fixture here, so the gate grades it when the extra is in."""
    assert set(checkers()) - {entry.type_name for entry in BUILTIN_ENTRIES} <= VENDOR_TYPES
    fixtures = {fixture.name for fixture in FIXTURES.iterdir() if fixture.is_dir()}
    assert fixtures >= VENDOR_TYPES


def compile_one(task_file: Path, tmp_path: Path) -> TaskPlan:
    """The compile plays a POSIX host, because plan refuses a docker task elsewhere (ADR 0010#docker-needs-a-posix);
    the flag is real again before anything spawns."""
    experiment, default_experiment = load_experiments(None, environ={})
    with pytest.MonkeyPatch.context() as posix_host:
        posix_host.setattr(host, "POSIX", True)
        result = compile_plan(
            [task_file],
            experiment=experiment,
            default_experiment=default_experiment,
            options=PlanOptions(environ={"PLUGIN_PATH": str(tmp_path / "plugins")}, cwd=REPO),
            settings=Settings(anthropic_api_key="test-key"),
            run_id=RUN_ID,
            created_at=datetime(2026, 3, 4, 12, 0, tzinfo=UTC),
        )
    assert isinstance(result, Plan), f"{task_file} must compile: {result}"
    assert result.tasks, f"{task_file} compiled to no replicate"
    return result.tasks[0]


@pytest.mark.parametrize(("type_name", "task_file"), CASES)
async def test_each_criterion_type_grades_a_real_run(type_name: str, task_file: Path, tmp_path: Path) -> None:
    entry = compile_one(task_file, tmp_path)
    assert entry.task is not None
    assert entry.task.agent is not None

    env = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "workspace",
            preservation=PreservationMode.NONE,
            sandbox=entry.task.sandbox,
            task_id=entry.key.task_id,
            capture_ignore=frozenset(),
            environ={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path / "home")},
        )
    )
    await env.start()
    try:
        build = await build_workspace(env, entry, host_home=tmp_path / "home")
        written: list[HarnessLine | RunnerLine] = []
        harness = NoneHarness()
        runner = TurnRunner(
            harness,
            env,
            requested=requested_of(entry.task.agent, entry.staged_plugins, model=entry.task.agent.model),
            contract=harness.contract,
            limits=entry.task.run_limits,
            armed=(),
            stream=written.append,
            budgets=RunnerBudgets(),
            path_prepend=tuple(build.path_prepend),
        )
        await runner.open()
        await runner.run_turn(
            launch_spec(
                entry,
                build,
                prompt=entry.task.initial_prompt or "",
                settings=Settings(),
                isolation=env.capabilities.isolation,
            )
        )
        trajectory = runner.reducer.snapshot()

        task_dir = Path(entry.source_file).parent if entry.source_file else None
        reference_dir = _reference_dir(entry, task_dir)
        prepared = await prepare_grade(
            env,
            build,
            GradeMaterial(reference_dir=reference_dir),
            swept=await env.sweep(),
        )
        try:
            results = await check_all(
                entry.task.success_criteria,
                Evidence(
                    workspace=prepared.workspace,
                    trajectory=trajectory,
                    criterion_env=prepared.criterion_env,
                    reference_dir=prepared.host_reference,
                    recorder_lines=_recorder_lines(written),
                    judge=JudgeServices(
                        route=DirectRoute(),
                        settings=Settings(anthropic_api_key="test-key"),
                        env=env,
                        judge_image=env.image_digest,
                    ),
                ),
                checkers=gate_checkers(),  # type: ignore[arg-type]
            )
        finally:
            await prepared.close()
    finally:
        await env.stop()

    graded = [result for result in results if result.type == type_name]
    assert graded, f"{task_file} declares {type_name} but produced no result for it"
    for result in results:
        assert result.status != "error", _why(result)
    if type_name in VENDOR_TYPES:
        assert all(result.passed for result in graded), [_why(result) for result in graded]


def _why(result: CriterionResult) -> str:
    return f"{result.type} could not be checked at all: {result.error}"


def _reference_dir(entry: TaskPlan, task_dir: Path | None) -> Path | None:
    """The task's own reference directory, resolved against the task file."""
    reference = entry.task.reference if entry.task is not None else None
    if reference is None or task_dir is None:
        return None
    directory = Path(reference.directory)
    return directory if directory.is_absolute() else (task_dir / directory)


def _recorder_lines(written: list[HarnessLine | RunnerLine]) -> list[str]:
    """Every ``src: recorder`` line of the run's stream, as the pipeline will hand them over."""
    return [line.line for line in written if isinstance(line, HarnessLine) and line.src == "recorder"]

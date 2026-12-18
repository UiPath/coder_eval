"""The corpus build gate: every eligible task in `tasks/` builds its workspace for real.

The core case is the `type: none` task — `tasks/agentless_smoke_test.yaml` — running its
`pre_run` in a real environment and leaving the file its criteria read back. The wider sweep is
a smoke: it proves a build raises nothing, not that every file landed. The per-step suites are
what notice a wrong ignore pattern or a wrong PATH order.

A test may import upward (`resolve` compiles the plan `env` then builds); `src/` may not.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval.env import host
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec, interrupt_then_reap
from coder_eval.env.recorder import RECORDER_SUBDIR, parse_entries
from coder_eval.env.workspace import EnvWorkspace, build_workspace
from coder_eval.kernel.digests import digest_tree
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_LOG_NAME
from coder_eval.schema.inputs.templates import TemplateDirSource, TemplateSource
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.settings import Settings
from tests.contract.env.conftest import docker_is_usable
from tests.corpus import own_task_files
from tests.factories import env_spec
from tests.hermetic import hermetic_path
from tests.unit.resolve.conftest import KEYED_HARNESS_SETTINGS, REPO, plugin_root


SMOKE_TASK = "agentless_smoke_test"
RECORDER_TASK = "record_cli_responses"
BUILD_CONCURRENCY = 8
"""How many corpus builds run at once. Each one is mostly `uv venv`, and they share nothing."""

_SETTINGS = Settings(anthropic_api_key="test-key")
"""The direct-route key, named here so the whole corpus compiles on any machine; the Gemini key
the antigravity tasks need is `KEYED_HARNESS_SETTINGS`, so a shell that exports one is not what
decides which tasks this gate builds."""


def _plan(tmp_path: Path) -> Plan:
    """The compile plays a POSIX host, because plan refuses a docker task elsewhere (ADR 0010#docker-needs-a-posix);
    the flag is real again before anything spawns."""
    root = plugin_root(tmp_path, "analyze", "check-skill", "ci", "init", "lint-tasks", "task")
    environ = {"PLUGIN_PATH": str(root)}
    experiment, default_experiment = load_experiments(None, environ=environ)
    with pytest.MonkeyPatch.context() as posix_host:
        posix_host.setattr(host, "POSIX", True)
        result = compile_plan(
            own_task_files(),
            experiment=experiment,
            default_experiment=default_experiment,
            options=PlanOptions(environ=environ, cwd=REPO),
            settings=_SETTINGS,
            harness_settings=KEYED_HARNESS_SETTINGS,
            run_id="corpus-build",
            created_at=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
        )
    assert isinstance(result, Plan), f"the corpus must compile: {result}"
    return result


def buildable(plan: Plan) -> Iterator[TaskPlan]:
    """Every entry this phase can build: a tempdir driver, whatever it stages.

    The plugin and `record_cli` tasks are in, so the only driver filter is docker
    (`TestTheDockerCorpus` runs the docker examples and the `record_cli` task separately, each against
    its own image). A task whose template
    directory is not in this checkout is skipped rather than failed: the gate is about the
    builder, and a missing template is a corpus fact the plan already accounts for.
    """
    for entry in plan.tasks:
        task = entry.task
        if task is None or entry.driver != "tempdir":
            continue
        if not all(_source_resolves(source) for source in task.sandbox.template_sources or ()):
            continue
        yield entry


def _with_plugins(plan: Plan) -> list[str]:
    """The buildable entries that stage plugins."""
    return [entry.key.task_id for entry in buildable(plan) if entry.staged_plugins is not None]


def _source_resolves(source: TemplateSource) -> bool:
    return not isinstance(source, TemplateDirSource) or Path(source.path).is_dir()


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Plan:
    return _plan(tmp_path_factory.mktemp("plugins"))


def _spec(entry: TaskPlan, tmp_path: Path) -> EnvSpec:
    assert entry.task is not None
    return env_spec(tmp_path, sandbox=entry.task.sandbox, task_id=entry.key.task_id, environ={"PATH": hermetic_path()})


def test_the_corpus_offers_the_tasks_this_phase_can_build(corpus: Plan) -> None:
    """A guard on the gate itself: an empty sweep would pass while proving nothing."""
    entries = list(buildable(corpus))
    assert len(entries) >= 20, f"only {len(entries)} buildable entries — did the filter widen?"
    assert any(entry.key.task_id == SMOKE_TASK for entry in entries)


def test_the_sweep_covers_the_plugin_tasks(corpus: Plan) -> None:
    """The filter admits the plugin tasks; this is what says it does.

    Without it the sweep would still pass with the plugin tasks filtered back out, and
    `PluginStep` would never run over the corpus at all. The corpus's only `record_cli` task is
    `driver: docker`, so `TestTheDockerCorpus` is where the recorder meets the corpus.
    """
    assert _with_plugins(corpus) == ["codex_skills_test", "skill-offered"]


async def test_every_eligible_corpus_task_builds(corpus: Plan, tmp_path: Path) -> None:
    """The smoke: a build over the whole eligible corpus raises nothing.

    One environment per task, stopped either way, so a failure names the task rather than
    leaving the rest of the sweep to fail on its leftovers. The builds run concurrently because
    a venv creation is most of each one's wall clock and they share nothing.
    """
    limit = asyncio.Semaphore(BUILD_CONCURRENCY)

    async def attempt(index: int, entry: TaskPlan) -> str | None:
        async with limit:
            env = LocalEnvironment(_spec(entry, tmp_path / f"t{index}"))
            await env.start()
            try:
                await build_workspace(env, entry, host_home=tmp_path / f"t{index}" / "home")
            except Exception as exc:  # noqa: BLE001 — the sweep reports every task, not the first
                return f"{entry.key.task_id}: {type(exc).__name__}: {exc}"
            finally:
                await env.stop()
        return None

    outcomes = await asyncio.gather(*(attempt(i, e) for i, e in enumerate(buildable(corpus))))
    assert [failure for failure in outcomes if failure] == [], "\n".join(f for f in outcomes if f)


async def test_the_agentless_smoke_task_writes_what_its_criteria_read(corpus: Plan, tmp_path: Path) -> None:
    """The one `type: none` task builds its workspace and its `pre_run` runs."""
    entry = next(e for e in corpus.tasks if e.key.task_id == SMOKE_TASK)
    env = LocalEnvironment(_spec(entry, tmp_path))
    await env.start()
    try:
        build = await build_workspace(env, entry)
        assert [result.exit_code for result in build.pre_run] == [0]
        workspace = EnvWorkspace(env, build)
        assert await workspace.exists("proof.txt")
        assert (await workspace.read_text("proof.txt")).rstrip() == "coder-eval-ran-without-a-coder"
    finally:
        await env.stop()


DOCKER_EXAMPLES = [
    "dockerfile_build_example",
    "working_dir_concrete_example",
    "working_dir_auto_example",
]
"""The corpus's own `driver: docker` examples: a task Dockerfile, and the two `working_dir` forms."""


@pytest.mark.docker
class TestTheDockerCorpus:
    """The docker driver's gate, run against the tasks the corpus actually ships.

    Each of these builds its own image from a task Dockerfile, so they exercise the build path
    as well as the run path — which is why they are slow and why they are marked.
    """

    @pytest.fixture(autouse=True)
    def _needs_docker(self) -> None:
        if (why := docker_is_usable()) is not None:
            pytest.skip(why)

    @pytest.mark.parametrize("task_id", DOCKER_EXAMPLES, ids=DOCKER_EXAMPLES)
    async def test_a_docker_example_builds_its_workspace(self, corpus: Plan, tmp_path: Path, task_id: str) -> None:
        entry = next(e for e in corpus.tasks if e.key.task_id == task_id)
        env = DockerEnvironment(_spec(entry, tmp_path))
        await env.start()
        try:
            build = await build_workspace(env, entry, host_home=tmp_path / "home")
            assert str(build.root) == str(env.workspace_root)
        finally:
            await env.stop()

    async def test_the_recorder_corpus_task_generates_a_working_shim(self, corpus: Plan, tmp_path: Path) -> None:
        """`tasks/record_cli_responses.yaml`, the corpus's own `record_cli` task.

        It is `driver: docker` on purpose — the feature exists for a tool the container has no
        credentials for — so this is where the generated shim meets a real authored task rather
        than a fixture. Grading reads the log; here it only has to answer and record.
        """
        entry = next(e for e in corpus.tasks if e.key.task_id == RECORDER_TASK)
        assert entry.task is not None
        assert entry.task.sandbox.record_cli
        tool = entry.task.sandbox.record_cli[0].tool
        env = DockerEnvironment(_spec(entry, tmp_path))
        await env.start()
        try:
            build = await build_workspace(env, entry, host_home=tmp_path / "home")
            done = await env.exec([tool, "--version"], path_prepend=build.path_prepend, timeout_seconds=60)
            assert done.error is None, done.error
            log = f"{build.scratch}/{RECORDER_SUBDIR}/{RECORD_CLI_LOG_NAME}"
            usable, unusable = parse_entries((await env.read(log)).decode("utf-8").splitlines())
            assert [argv for argv, _record in usable] == [["--version"]]
            assert unusable == 0
        finally:
            await env.stop()

    async def test_a_baked_file_is_readable_through_the_workspace(self, corpus: Plan, tmp_path: Path) -> None:
        """`working_dir` mode runs in place, so what the image baked must still be there."""
        entry = next(e for e in corpus.tasks if e.key.task_id == "working_dir_auto_example")
        env = DockerEnvironment(_spec(entry, tmp_path))
        await env.start()
        try:
            assert str(env.workspace_root) == "/app"
            build = await build_workspace(env, entry)
            assert await EnvWorkspace(env, build).exists("input.txt")
        finally:
            await env.stop()

    async def test_the_build_customisation_reached_the_image(self, corpus: Plan, tmp_path: Path) -> None:
        """`--build-arg` and `--secret` are what this corpus task exists to demonstrate."""
        entry = next(e for e in corpus.tasks if e.key.task_id == "dockerfile_build_example")
        env = DockerEnvironment(_spec(entry, tmp_path))
        await env.start()
        try:
            assert (await env.read("/opt/greeting.txt")).decode().strip() == "built with a custom --build-arg"
            assert (await env.read("/opt/secret_check.txt")).decode().strip() in {
                "secret-available",
                "secret-not-set",
            }
        finally:
            await env.stop()

    async def test_nothing_the_agent_started_survives_the_reap_and_the_sweep(
        self, corpus: Plan, tmp_path: Path
    ) -> None:
        """After a reap and a sweep, pid 1 and its own sleeper are all there is.

        Pid 1 is `docker-init` under `--init` and its one child is the container's bounded
        `sleep`; everything else in the table was started by this run and must be gone.
        """
        entry = next(e for e in corpus.tasks if e.key.task_id == SMOKE_TASK)
        env = DockerEnvironment(_spec(entry, tmp_path))
        await env.start()
        try:
            await build_workspace(env, entry)
            agent = await env.exec_stream(["sh", "-c", "sleep 400 & sleep 400"])
            await asyncio.sleep(0.5)
            await interrupt_then_reap(env, agent, interrupt_seconds=2, reap_seconds=5)
            await env.sweep()
            listed = await env.exec("ps -o pid= -A")
            remaining = sorted(int(pid) for pid in listed.stdout.split() if pid.isdigit())
            assert remaining[0] == 1, remaining
            assert len(remaining) <= 3, f"the sweep left {remaining}"
        finally:
            await env.stop()

    async def test_a_snapshot_restores_the_same_workspace_tree(self, corpus: Plan, tmp_path: Path) -> None:
        """What `grade_isolation: fresh` runs on, in the pipeline's order: the restored environment
        starts and stops while the source is live, because they share the bind-mounted workspace.

        Under `PreservationMode.NONE` the workspace is removed once, at the source's stop.
        """
        entry = next(e for e in corpus.tasks if e.key.task_id == SMOKE_TASK)
        spec = _spec(entry, tmp_path)
        env = DockerEnvironment(spec)
        await env.start()
        try:
            await build_workspace(env, entry)
            before = await asyncio.to_thread(digest_tree, spec.workspace)
            restored = await env.restored()
            await restored.start()
            try:
                assert await asyncio.to_thread(digest_tree, spec.workspace) == before
                assert await restored.exists(f"{restored.workspace_root}/proof.txt")
            finally:
                await restored.stop()
            assert await asyncio.to_thread(digest_tree, spec.workspace) == before
        finally:
            await env.stop()
        assert not spec.workspace.exists()

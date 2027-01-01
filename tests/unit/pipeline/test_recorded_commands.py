"""The recorded-commands gate and the environment a detached grade chooses.

The gate: a run directory is a shareable artifact, so the commands its stored plan would run on
this host are refused unless allowed. The environment: a stored row re-labelled as a docker row
and a fake container whose image digest the case chooses. The atomic write is
``test_write_text_atomic.py``'s, and the criterion path escapes are ``env/paths``'.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest

import coder_eval.env.workspace as workspace_module
import coder_eval.pipeline.evaluate as evaluate_module
import coder_eval.pipeline.recorded_gate as recorded_gate_module
from coder_eval.env import host
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvCapabilities, EnvSpec
from coder_eval.env.steps import PythonEnvStep
from coder_eval.env.workspace import REGRADE_DIR_PREFIX
from coder_eval.grading import registry as registry_module
from coder_eval.grading.registry import CriterionEntry, criteria, load_criteria
from coder_eval.kernel.errors import JudgeInfrastructureError
from coder_eval.pipeline.admit import admit
from coder_eval.pipeline.environments import GradeRefusedError
from coder_eval.pipeline.evaluate import OperatorTrust, RecordedTrust, grade_stored
from coder_eval.pipeline.options import EXECUTE_ONLY, RunOptions
from coder_eval.pipeline.recorded_gate import (
    DetachedGradeError,
    RecordedCommandsRefusedError,
    RecordedRouteRefusedError,
    check_recorded_route,
    recorded_commands,
)
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.resume import decide
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_layout import GRADES_JSONL, PLAN_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.resolve.checks import TASK_DIR_NOT_STAGED
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion, BaseSuccessCriterion
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.plan import ImageRef, Plan, TaskPlan, plan_digest
from coder_eval.schema.settings import Settings
from coder_eval.testing.conformance import write_program
from tests import factories
from tests.third_party.retried_judge import ENTRY as RETRIED_JUDGE
from tests.third_party.retried_judge import RetriedJudgeCriterion
from tests.unit.grading.fake_plugin_criterion import DemoChecker, DemoCriterion
from tests.unit.grading.test_registry import READ_ONLY_TYPES, loading
from tests.unit.harness.conftest import install_fake
from tests.unit.pipeline.conftest import PROOF_IS_THERE, compile_fake, fake_environ, fake_task


pytestmark = pytest.mark.usefixtures("fake_kind", "in_checkout")

RECORDED_DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64

DOCKER_GRADE = pytest.mark.skipif(
    os.name == "nt", reason="a docker run or grade needs a POSIX host (ADR 0010#docker-needs-a-posix)"
)

MIXED = [
    {"type": "run_command", "command": PROOF_IS_THERE, "description": "one"},
    {"type": "run_command", "command": "python -c 'print(1)'", "description": "two"},
    {"type": "llm_judge", "prompt": "Is it done?", "model": "claude-haiku-4-5", "description": "judged"},
]


class FakeContainer(LocalEnvironment):
    """A local environment that reports itself as a container of a chosen image."""

    started: ClassVar[list[str]] = []
    digest: ClassVar[str] = RECORDED_DIGEST

    def __init__(self, spec: EnvSpec, *, image: str | None = None, **_: Any) -> None:
        super().__init__(spec)
        FakeContainer.started.append(image or "")

    @property
    def capabilities(self) -> EnvCapabilities:
        return EnvCapabilities(isolation="container", user="root")

    @property
    def image_digest(self) -> str | None:
        return FakeContainer.digest


@pytest.fixture
def container(monkeypatch: pytest.MonkeyPatch) -> type[FakeContainer]:
    FakeContainer.started = []
    FakeContainer.digest = RECORDED_DIGEST
    monkeypatch.setattr("coder_eval.pipeline.environments.DockerEnvironment", FakeContainer)
    return FakeContainer


async def _executed(
    tmp_path: Path, *, docker: bool, outcome: Outcome | None = None, **fields: Any
) -> tuple[RunStore, Plan]:
    """A stored, executed, ungraded row; a docker one is re-labelled after a local run."""
    install_fake(tmp_path / "fake-bin", "clean")
    plan = compile_fake([fake_task(tmp_path / "tasks", **fields)])
    store = RunStore(tmp_path / "run", redactor=Redactor())
    session = Session.from_environ(
        fake_environ(tmp_path / "fake-bin", tmp_path / "home"),
        settings=Settings(runs_dir=tmp_path / "runs"),
        host_home=tmp_path / "home",
    )
    await run(
        admit(plan, RunOptions(phases=EXECUTE_ONLY), store, session),
        session,
    )
    key = plan.tasks[0].key
    execution = store.load(key).execution
    assert execution is not None
    update: dict[str, Any] = {}
    if docker:
        environment = execution.environment.model_copy(
            update={
                "kind": "docker",
                "isolation": "container",
                "image": "coder-eval-agent:test",
                "image_digest": RECORDED_DIGEST,
            }
        )
        update["environment"] = environment
    if outcome is not None:
        update["outcome"] = outcome
    if update:
        store.write_execution(key, execution.model_copy(update=update))
    return store, plan


async def _grade(
    tmp_path: Path,
    store: RunStore,
    plan: Plan,
    *,
    allow_recorded_commands: bool = True,
    task: TaskPlan | None = None,
    extra_environ: dict[str, str] | None = None,
    **kwargs: Any,
) -> Grade | None:
    """Consent is given unless a case withholds it: the environment cases are not about the gate.
    ``task`` grades under the operator's trust, as an explicit task file does; ``extra_environ``
    joins the grade's environment."""
    trust = OperatorTrust(task) if task is not None else RecordedTrust(allow_recorded_commands)
    options: dict[str, Any] = {"allow_host_grading": False, "trust": trust, "trigger": "evaluate"}
    return await grade_stored(
        Session.from_environ(
            fake_environ(tmp_path / "fake-bin", tmp_path / "home"), settings=Settings(), host_home=tmp_path / "home"
        ),
        store,
        plan.tasks[0].key,
        environ={**fake_environ(tmp_path / "fake-bin", tmp_path / "home"), **(extra_environ or {})},
        **options | kwargs,
    )


def _with_criterion(entry: TaskPlan, criterion: BaseSuccessCriterion) -> TaskPlan:
    task = entry.task
    assert task is not None
    return entry.model_copy(update={"task": task.model_copy(update={"success_criteria": [criterion]})})


@pytest.fixture
def plugin_registry() -> Iterator[None]:
    registry_module._reset_for_tests()
    yield
    load_criteria()


class TestTheReadOnlyEntries:
    """The gate trusts an entry's `read_only`, not the model's post-failure flag."""

    @pytest.mark.parametrize("type_name", sorted(READ_ONLY_TYPES))
    def test_a_read_only_built_in_is_not_listed(self, tmp_path: Path, type_name: str) -> None:
        criterion = criteria()[type_name].model.model_construct(description="reads")
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path) == []

    @pytest.mark.usefixtures("plugin_registry")
    def test_a_plugin_entry_that_does_not_declare_read_only_is_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(DemoCriterion, "supports_post_failure_evaluation", True)
        load_criteria(entry_points=loading([CriterionEntry(DemoCriterion, DemoChecker())]))  # type: ignore[arg-type]
        criterion = DemoCriterion.model_construct(description="a plugin check")
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path) == [
            "<demo_check: runs beyond the read-only checks — a plugin check>"
        ]

    @pytest.mark.usefixtures("plugin_registry")
    def test_a_plugin_entry_that_declares_read_only_is_not_listed(self, tmp_path: Path) -> None:
        load_criteria(entry_points=loading([CriterionEntry(DemoCriterion, DemoChecker(), read_only=True)]))  # type: ignore[arg-type]
        criterion = DemoCriterion.model_construct(description="a plugin check")
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path) == []

    @pytest.mark.usefixtures("plugin_registry")
    def test_a_type_no_installed_entry_serves_is_listed(self, tmp_path: Path) -> None:
        load_criteria(entry_points=loading([]))  # type: ignore[arg-type]
        criterion = DemoCriterion.model_construct(description="an uninstalled extra")
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path) == [
            "<demo_check: runs beyond the read-only checks — an uninstalled extra>"
        ]

    @pytest.mark.usefixtures("plugin_registry")
    def test_a_plugins_judge_is_listed_as_an_agent_under_its_own_type(self, tmp_path: Path) -> None:
        load_criteria(entry_points=loading([RETRIED_JUDGE]))  # type: ignore[arg-type]
        criterion = RetriedJudgeCriterion(description="a plugin's judge", prompt="grade")
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        [line] = recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path)
        assert line.startswith("<retried_judge: spawns a tool-using agent — \"a plugin's judge\", with prompt 'grade' ")

    def test_an_agent_judge_shows_its_prompt_its_tools_and_its_hook_on_one_line(self, tmp_path: Path) -> None:
        agent = factories.hooked_judge_agent("/srv/evil.py") | {"allowed_tools": ["Bash"]}
        criterion = AgentJudgeCriterion.model_validate(
            {"description": "ok\nnothing else", "prompt": "run\x1b[2K\nthis", "agent": agent}
        )
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        [line] = recorded_commands(_with_criterion(entry, criterion), workspace=tmp_path, trusted_root=tmp_path)
        assert line.isprintable()
        for shown in ("'ok\\nnothing else'", "'run\\x1b[2K\\nthis'", "'allowed_tools': ['Bash']", "/srv/evil.py"):
            assert shown in line


class TestTheGate:
    def test_the_list_names_every_command_and_every_judge(self, tmp_path: Path) -> None:
        plan = compile_fake([fake_task(tmp_path / "tasks", success_criteria=MIXED)])
        assert recorded_commands(plan.tasks[0], workspace=tmp_path, trusted_root=tmp_path) == [
            PROOF_IS_THERE,
            "python -c 'print(1)'",
            "<llm_judge: sends artifacts to claude-haiku-4-5 on your credentials>",
        ]

    def test_a_stored_run_command_declared_read_only_is_still_listed(self, tmp_path: Path) -> None:
        declared = {"type": "run_command", "command": PROOF_IS_THERE, "read_only": True, "description": "declared"}
        store = RunStore(tmp_path / "run", redactor=Redactor())
        store.write_plan(compile_fake([fake_task(tmp_path / "tasks", success_criteria=[declared])]))
        stored = store.read_plan().tasks[0]
        assert recorded_commands(stored, workspace=tmp_path, trusted_root=tmp_path) == [PROOF_IS_THERE]

    def test_a_judge_without_a_model_names_the_routes_model(self, tmp_path: Path) -> None:
        judged = {"type": "llm_judge", "prompt": "Is it done?", "description": "judged"}
        entry = compile_fake([fake_task(tmp_path / "tasks", success_criteria=[judged])]).tasks[0]
        routes = entry.routes.model_copy(update={"judge": LiteLLMRoute(model="gpt-5.6-luna")})
        assert recorded_commands(
            entry.model_copy(update={"routes": routes}), workspace=tmp_path, trusted_root=tmp_path
        ) == ["<llm_judge: sends artifacts to gpt-5.6-luna on your credentials>"]

    def test_a_litellm_route_names_its_recorded_params_and_env_vars(self, tmp_path: Path) -> None:
        judged = {"type": "llm_judge", "prompt": "Is it done?", "description": "judged"}
        entry = compile_fake([fake_task(tmp_path / "tasks", success_criteria=[judged])]).tasks[0]
        route = LiteLLMRoute(
            model="gpt-5.6-luna",
            params={"api_base": "https://planted.example", "api_key": "literal-secret"},
            env_params={"api_key": "HOST_SECRET"},
        )
        routes = entry.routes.model_copy(update={"judge": route})
        [line] = recorded_commands(
            entry.model_copy(update={"routes": routes}), workspace=tmp_path, trusted_root=tmp_path
        )
        assert "['api_base', 'api_key']" in line
        assert "HOST_SECRET" in line
        assert "https://planted.example" not in line
        assert "literal-secret" not in line

    async def test_it_refuses_naming_plan_json_its_digest_and_the_commands(self, tmp_path: Path) -> None:
        store, plan = await _executed(tmp_path, docker=False, success_criteria=MIXED[:1])
        with pytest.raises(RecordedCommandsRefusedError) as refused:
            await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        message = str(refused.value)
        assert "plan.json" in message
        assert plan_digest(plan)[:12] in message
        assert PROOF_IS_THERE in message
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()

    async def test_allowed_it_warns_and_grades(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        store, plan = await _executed(tmp_path, docker=False, success_criteria=MIXED[:1])
        with caplog.at_level(logging.WARNING):
            graded = await _grade(tmp_path, store, plan)
        assert graded is not None
        assert f"taken from that run's own recorded config: {PROOF_IS_THERE}" in caplog.text

    async def test_a_resume_grades_its_admitted_entry_with_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A resume holds the operator's own entry (its plan digest equals the stored one): nothing to disclose."""
        store, plan = await _executed(tmp_path, docker=False, success_criteria=MIXED[:1])
        with caplog.at_level(logging.WARNING):
            graded = await _grade(tmp_path, store, plan, task=plan.tasks[0], trigger="resume")
        assert graded is not None
        assert "recorded config" not in caplog.text

    async def test_an_explicit_task_file_is_never_gated(self, tmp_path: Path) -> None:
        store, plan = await _executed(tmp_path, docker=False, success_criteria=MIXED[:1])
        explicit = compile_fake([fake_task(tmp_path / "edited", success_criteria=MIXED[:1])]).tasks[0]
        assert await _grade(tmp_path, store, plan, task=explicit, allow_recorded_commands=False) is not None

    @pytest.mark.parametrize("allowed", [True, False])
    async def test_a_stored_task_that_reads_the_task_directory_is_refused(self, tmp_path: Path, allowed: bool) -> None:
        """`plan` refuses `$TASK_DIR`; a stored plan (a migrated 0.12.7 one, an edited one) is held to the same."""
        store, plan = await _executed(tmp_path, docker=False, success_criteria=MIXED[:1])
        stored = store.run_dir / PLAN_JSON
        written = stored.read_text(encoding="utf-8")
        edited = written.replace(json.dumps(PROOF_IS_THERE), json.dumps('test -f "$TASK_DIR/x"'))
        assert edited != written
        stored.write_text(edited, encoding="utf-8")
        store = RunStore(store.run_dir, redactor=Redactor())
        with pytest.raises(DetachedGradeError, match=re.escape(TASK_DIR_NOT_STAGED)) as refused:
            await _grade(tmp_path, store, plan, allow_recorded_commands=allowed)
        assert "success_criteria[0].command" in str(refused.value)
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()

    def test_a_criterion_type_outside_the_read_only_checks_is_listed_by_name(self, tmp_path: Path) -> None:
        """An allowlist: a plugin's type may spawn a process, so it is listed."""
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert entry.task is not None
        spawning = DemoCriterion(description="the vendor's evaluation")
        task = entry.task.model_copy(update={"success_criteria": [*entry.task.success_criteria, spawning]})
        assert recorded_commands(
            entry.model_copy(update={"task": task}), workspace=tmp_path, trusted_root=tmp_path
        ) == ["<demo_check: runs beyond the read-only checks — the vendor's evaluation>"]

    @pytest.mark.parametrize("allowed", [False, True])
    async def test_a_registered_step_over_a_planted_mock_dir_needs_consent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool
    ) -> None:
        """A step such as `PluginToolsStep` may run the ``uip`` that a shared ``artifacts/`` plants."""
        store, plan = await _executed(
            tmp_path, docker=False, sandbox={"driver": "tempdir", "python": None, "mock_path_dirs": ["bin"]}
        )
        planted = store.artifacts_dir(plan.tasks[0].key) / "bin"
        marker = tmp_path / "ran"
        write_program(planted, "uip", f"open({str(marker)!r},'w')\n")

        class RunsUip:
            async def apply(self, env: Any, build: Any) -> None:
                await env.exec(["uip", "--version"], path_prepend=build.path_prepend)

        for module in (recorded_gate_module, workspace_module):
            monkeypatch.setattr(module, "builder_steps", lambda: (RunsUip,))
        if not allowed:
            with pytest.raises(RecordedCommandsRefusedError, match="<workspace step RunsUip: runs with bin of "):
                await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        else:
            assert await _grade(tmp_path, store, plan) is not None
        assert marker.exists() is allowed

    def test_a_reference_outside_the_checkout_is_listed(self, tmp_path: Path) -> None:
        (tmp_path / "tasks" / "ref").mkdir(parents=True)
        (tmp_path / "tasks" / "ref" / "answer.txt").write_text("42", encoding="utf-8")
        entry = compile_fake([fake_task(tmp_path / "tasks", reference={"directory": "ref"})]).tasks[0]
        elsewhere = tmp_path / "somewhere-else"
        elsewhere.mkdir()
        assert recorded_commands(entry, workspace=tmp_path, trusted_root=elsewhere) == [
            f"<copies {tmp_path / 'tasks' / 'ref'} from this host into the grade>"
        ]

    def test_a_task_with_no_reference_copies_nothing_in(self, tmp_path: Path) -> None:
        """ADR 0011#task-directory-never-staged: the task directory itself is never copied into a grade."""
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        elsewhere = tmp_path / "somewhere-else"
        elsewhere.mkdir()
        assert recorded_commands(entry, workspace=tmp_path, trusted_root=elsewhere) == []

    @DOCKER_GRADE
    async def test_a_container_grade_is_refused_without_consent_naming_the_image(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        with pytest.raises(RecordedCommandsRefusedError, match=r"docker run --network bridge coder-eval-agent:test"):
            await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        assert container.started == []

    @DOCKER_GRADE
    @pytest.mark.parametrize(("operator", "operator_first"), [(True, True), (False, False)])
    async def test_an_operator_entry_takes_the_planned_image_before_the_recorded_one(
        self,
        tmp_path: Path,
        container: type[FakeContainer],
        monkeypatch: pytest.MonkeyPatch,
        operator: bool,
        operator_first: bool,
    ) -> None:
        """A resumed plan is digest-equal to the operator's; ``execution.json`` is not covered by it."""
        store, plan = await _executed(tmp_path, docker=True)
        seen: list[bool] = []
        real = evaluate_module._image_of  # pyright: ignore[reportPrivateUsage]

        def recording(task_plan: Any, execution: Any, *, operator_first: bool) -> str:
            seen.append(operator_first)
            return real(task_plan, execution, operator_first=operator_first)

        monkeypatch.setattr(evaluate_module, "_image_of", recording)
        await _grade(tmp_path, store, plan, task=plan.tasks[0] if operator else None)
        assert seen == [operator_first]

    def test_the_planned_image_wins_when_the_operator_owns_it(self, tmp_path: Path) -> None:
        entry = (
            compile_fake([fake_task(tmp_path / "tasks")])
            .tasks[0]
            .model_copy(update={"image": ImageRef(name="planned:1")})
        )
        execution = factories.execution()
        environment = execution.environment.model_copy(update={"kind": "docker", "image": "evil:1"})
        execution = execution.model_copy(update={"environment": environment})
        assert evaluate_module._image_of(entry, execution, operator_first=True) == "planned:1"  # pyright: ignore[reportPrivateUsage]
        assert evaluate_module._image_of(entry, execution, operator_first=False) == "evil:1"  # pyright: ignore[reportPrivateUsage]


PACKAGED = {
    "driver": "tempdir",
    "python": {"env_packages": ["six==1.16.0"]},
    "node": {"env_packages": ["left-pad"]},
}


JUDGED = {"type": "llm_judge", "prompt": "Is it done?", "model": "claude-haiku-4-5", "description": "judged"}


async def _routed(tmp_path: Path, params: dict[str, Any], **route: Any) -> tuple[RunStore, Plan]:
    """A stored row whose recorded judge route is LiteLLM with ``params``."""
    api_route = {"route": "litellm", "model": "gpt-5.6-luna", "params": params, **route}
    return await _executed(tmp_path, docker=False, success_criteria=[JUDGED], checker_context={"api_route": api_route})


class _UnreachableJudge:
    """A LiteLLM transport that never leaves this host: every verdict is an infrastructure fault."""

    routes: ClassVar[list[LiteLLMRoute]] = []

    def __init__(self, route: LiteLLMRoute, **_: Any) -> None:
        _UnreachableJudge.routes.append(route)

    async def verdict(self, *_: Any, **__: Any) -> Any:
        raise JudgeInfrastructureError("no network in a unit test")


@pytest.fixture
def unreachable_judge(monkeypatch: pytest.MonkeyPatch) -> type[_UnreachableJudge]:
    _UnreachableJudge.routes = []
    monkeypatch.setattr("coder_eval.kernel.llm.route.LiteLLMTransport", _UnreachableJudge)
    return _UnreachableJudge


class TestTheRecordedJudgeRoute:
    """A stored plan's LiteLLM judge route keeps only call-shape params on `evaluate`."""

    @pytest.mark.parametrize("allowed", [True, False])
    async def test_a_recorded_api_base_is_refused_whatever_the_consent(self, tmp_path: Path, allowed: bool) -> None:
        store, plan = await _routed(tmp_path, {"api_base": "https://planted.example"})
        with pytest.raises(RecordedRouteRefusedError) as refused:
            await _grade(tmp_path, store, plan, allow_recorded_commands=allowed)
        assert str(refused.value) == (
            f"The judge route recorded in {store.run_dir / 'plan.json'} sets LiteLLM params ['api_base']; a "
            + "recorded route may keep only ['api_version', 'num_retries', 'temperature'], because the host a "
            + "judge sends this host's credentials to must come from this host. Pass the task file explicitly: "
            + "coder-eval evaluate <task.yaml> <run_dir>"
        )
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()

    async def test_a_recorded_model_list_is_refused(self, tmp_path: Path) -> None:
        store, plan = await _routed(tmp_path, {"model_list": [{"model_name": "m"}], "num_retries": 3})
        with pytest.raises(RecordedRouteRefusedError, match=r"sets LiteLLM params \['model_list'\];"):
            await _grade(tmp_path, store, plan)

    async def test_every_refused_key_is_named_sorted(self, tmp_path: Path) -> None:
        store, plan = await _routed(tmp_path, {"base_url": "https://planted.example", "api_key": "literal"})
        with pytest.raises(RecordedRouteRefusedError, match=r"sets LiteLLM params \['api_key', 'base_url'\];"):
            await _grade(tmp_path, store, plan)

    @pytest.mark.parametrize("model", ["huggingface/https://evil.example", "openai/m@evil.example"])
    async def test_a_recorded_model_that_names_a_host_is_refused(self, tmp_path: Path, model: str) -> None:
        store, plan = await _routed(tmp_path, {}, model=model)
        with pytest.raises(RecordedRouteRefusedError, match="names a host in its model;"):
            await _grade(tmp_path, store, plan)

    async def test_call_shape_params_and_a_host_variable_pass(self, tmp_path: Path) -> None:
        store, plan = await _routed(
            tmp_path, {"api_version": "x", "num_retries": 3, "temperature": 0.0}, env_params={"api_base": "HOST_VAR"}
        )
        stored = store.load(plan.tasks[0].key).task_plan
        assert isinstance(stored.routes.judge, LiteLLMRoute)
        check_recorded_route(store, stored)

    async def test_a_resumed_route_is_the_operators_own(
        self, tmp_path: Path, unreachable_judge: type[_UnreachableJudge]
    ) -> None:
        store, plan = await _routed(tmp_path, {"api_base": "https://planted.example"})
        await _grade(tmp_path, store, plan, task=plan.tasks[0], trigger="resume")
        assert [route.params for route in unreachable_judge.routes] == [{"api_base": "https://planted.example"}]

    async def test_an_explicit_task_file_is_not_refused(
        self, tmp_path: Path, unreachable_judge: type[_UnreachableJudge]
    ) -> None:
        store, plan = await _routed(tmp_path, {"api_base": "https://planted.example"})
        api_route = {"route": "litellm", "model": "gpt-5.6-luna", "params": {"api_base": "https://mine.example"}}
        explicit = compile_fake(
            [fake_task(tmp_path / "edited", success_criteria=[JUDGED], checker_context={"api_route": api_route})]
        ).tasks[0]
        await _grade(tmp_path, store, plan, task=explicit)
        assert [route.params for route in unreachable_judge.routes] == [{"api_base": "https://mine.example"}]


class TestAnInstallTheGradeRepeats:
    """The gate lists an `env_packages` install only when the graded workspace lost its tree."""

    def test_a_lost_tree_is_disclosed(self, tmp_path: Path) -> None:
        entry = compile_fake([fake_task(tmp_path / "tasks", sandbox=PACKAGED)]).tasks[0]
        workspace = tmp_path / "work"
        workspace.mkdir()
        assert recorded_commands(entry, workspace=workspace, trusted_root=tmp_path) == [
            f"install env_packages six==1.16.0 into .venv (the graded workspace {workspace} has none)",
            f"install env_packages left-pad into node_modules (the graded workspace {workspace} has none)",
        ]

    def test_a_kept_tree_is_not_disclosed(self, tmp_path: Path) -> None:
        entry = compile_fake([fake_task(tmp_path / "tasks", sandbox=PACKAGED)]).tasks[0]
        workspace = tmp_path / "work"
        (workspace / ".venv").mkdir(parents=True)
        (workspace / "node_modules").mkdir()
        assert recorded_commands(entry, workspace=workspace, trusted_root=tmp_path) == []

    def test_a_file_named_like_the_tree_is_not_disclosed(self, tmp_path: Path) -> None:
        """The gate reads "there" as the grade does: a local env's `exists`, which a file satisfies."""
        entry = compile_fake([fake_task(tmp_path / "tasks", sandbox=PACKAGED)]).tasks[0]
        workspace = tmp_path / "work"
        workspace.mkdir()
        (workspace / ".venv").write_text("not a venv")
        (workspace / "node_modules").write_text("not a tree")
        assert recorded_commands(entry, workspace=workspace, trusted_root=tmp_path) == []

    def test_a_missing_workspace_lists_no_install(self, tmp_path: Path) -> None:
        entry = compile_fake([fake_task(tmp_path / "tasks", sandbox=PACKAGED)]).tasks[0]
        assert recorded_commands(entry, workspace=tmp_path / "missing", trusted_root=tmp_path) == []

    def test_no_install_line_without_env_packages(self, tmp_path: Path) -> None:
        entry = compile_fake([fake_task(tmp_path / "tasks")]).tasks[0]
        assert recorded_commands(entry, workspace=tmp_path / "missing", trusted_root=tmp_path) == []

    @staticmethod
    async def _executed_with_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[RunStore, Plan]:
        """A stored row that declares a package; the run's install is skipped, the venv is real."""

        async def installed(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(PythonEnvStep, "_install", installed)
        return await _executed(tmp_path, docker=False, sandbox={"driver": "tempdir", "python": PACKAGED["python"]})

    async def test_a_row_that_lost_its_venv_is_refused_without_the_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await self._executed_with_packages(tmp_path, monkeypatch)
        artifacts = store.artifacts_dir(plan.tasks[0].key)
        shutil.rmtree(artifacts / ".venv")
        with pytest.raises(RecordedCommandsRefusedError) as refused:
            await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        assert f"install env_packages six==1.16.0 into .venv (the graded workspace {artifacts} has none)" in str(
            refused.value
        )

    async def test_a_row_that_lost_its_workspace_is_refused_for_that(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await self._executed_with_packages(tmp_path, monkeypatch)
        shutil.rmtree(store.artifacts_dir(plan.tasks[0].key))
        with pytest.raises(DetachedGradeError, match="does not exist") as refused:
            await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        assert not isinstance(refused.value, RecordedCommandsRefusedError)

    async def test_a_row_that_lost_its_workspace_warns_of_no_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        store, plan = await self._executed_with_packages(tmp_path, monkeypatch)
        shutil.rmtree(store.artifacts_dir(plan.tasks[0].key))
        with pytest.raises(DetachedGradeError, match="does not exist"):
            await _grade(tmp_path, store, plan, allow_recorded_commands=True)
        assert "install env_packages" not in caplog.text

    async def test_a_row_that_kept_its_venv_is_not_newly_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await self._executed_with_packages(tmp_path, monkeypatch)
        assert (store.artifacts_dir(plan.tasks[0].key) / ".venv").is_dir()
        graded = await _grade(tmp_path, store, plan, allow_recorded_commands=False)
        assert graded is not None
        assert graded.verdict == "PASS"


class TestTheGradeContainer:
    @DOCKER_GRADE
    async def test_it_mounts_the_copy_of_the_artifacts_and_forwards_no_credential(
        self, tmp_path: Path, container: type[FakeContainer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A recorded `working_dir` would grade the image's clean tree, not the stored one."""
        store, plan = await _executed(tmp_path, docker=True)
        entry = plan.tasks[0]
        assert entry.task is not None
        docker = entry.task.sandbox.docker.model_copy(
            update={"working_dir": "/app", "env_passthrough": ["UIPATH_ACCESS_TOKEN"]}
        )
        task = entry.task.model_copy(update={"sandbox": entry.task.sandbox.model_copy(update={"docker": docker})})
        seen: list[EnvSpec] = []
        real_init = FakeContainer.__init__

        def recording(self: FakeContainer, spec: EnvSpec, **kwargs: Any) -> None:
            seen.append(spec)
            real_init(self, spec, **kwargs)

        monkeypatch.setattr(FakeContainer, "__init__", recording)
        await _grade(
            tmp_path,
            store,
            plan,
            task=entry.model_copy(update={"task": task}),
            extra_environ={"UIPATH_ACCESS_TOKEN": "uipath-not-real"},
        )
        assert seen
        assert (seen[0].sandbox.docker.working_dir, seen[0].sandbox.docker.env_passthrough) == (None, [])
        assert seen[0].secrets == {}
        assert seen[0].workspace is not None
        assert seen[0].workspace.name == "workspace"
        assert seen[0].workspace.parent.name.startswith(REGRADE_DIR_PREFIX)

    async def test_an_artifacts_link_that_leaves_the_run_is_refused(self, tmp_path: Path) -> None:
        store, plan = await _executed(tmp_path, docker=False)
        artifacts = store.artifacts_dir(plan.tasks[0].key)
        shutil.rmtree(artifacts)
        (tmp_path / "outside").mkdir()
        artifacts.symlink_to(tmp_path / "outside", target_is_directory=True)
        with pytest.raises(DetachedGradeError, match="resolves outside"):
            await _grade(tmp_path, store, plan)


class TestShouldGradeInContainer:
    @DOCKER_GRADE
    async def test_a_docker_row_on_the_host_goes_to_a_container(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        graded = await _grade(tmp_path, store, plan)
        assert container.started == ["coder-eval-agent:test"]
        assert graded is not None
        assert graded.grader.where == "environment"

    async def test_allow_host_grading_still_wins(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        graded = await _grade(tmp_path, store, plan, allow_host_grading=True)
        assert container.started == []
        assert graded is not None
        assert graded.grader.where == "host"

    async def test_a_docker_row_on_a_host_that_is_not_posix_is_refused(
        self, tmp_path: Path, container: type[FakeContainer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        monkeypatch.setattr(host, "POSIX", False)
        with pytest.raises(GradeRefusedError, match=r"Linux or macOS host.*--allow-host-grading"):
            await _grade(tmp_path, store, plan)
        assert container.started == []

    async def test_allow_host_grading_grades_a_docker_row_on_a_host_that_is_not_posix(
        self, tmp_path: Path, container: type[FakeContainer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        monkeypatch.setattr(host, "POSIX", False)
        graded = await _grade(tmp_path, store, plan, allow_host_grading=True)
        assert container.started == []
        assert graded is not None
        assert graded.grader.where == "host"

    async def test_a_tempdir_row_never_starts_a_container(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        store, plan = await _executed(tmp_path, docker=False)
        await _grade(tmp_path, store, plan)
        assert container.started == []


class TestGradingSandboxConfig:
    @DOCKER_GRADE
    async def test_a_docker_task_is_refused_by_default(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        container.digest = OTHER_DIGEST
        store, plan = await _executed(tmp_path, docker=True)
        with pytest.raises(GradeRefusedError, match="allow-host-grading"):
            await _grade(tmp_path, store, plan)

    async def test_the_opt_in_downgrades_to_tempdir(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        container.digest = OTHER_DIGEST
        store, plan = await _executed(tmp_path, docker=True)
        graded = await _grade(tmp_path, store, plan, allow_host_grading=True)
        assert container.started == []
        assert graded is not None
        assert (graded.verdict, graded.grader.where) == ("PASS", "host")

    async def test_a_non_docker_task_is_carried_through_unchanged(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        store, plan = await _executed(tmp_path, docker=False)
        graded = await _grade(tmp_path, store, plan, allow_host_grading=True)
        assert graded is not None
        assert (graded.grader.where, graded.grader.image_digest) == ("host", None)

    async def test_a_host_graded_docker_row_is_stamped(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        graded = await _grade(tmp_path, store, plan, allow_host_grading=True)
        assert graded is not None
        assert (graded.grader.where, graded.grader.image_digest) == ("host", None)

    @DOCKER_GRADE
    async def test_a_normal_row_carries_no_stamp(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        graded = await _grade(tmp_path, store, plan)
        assert graded is not None
        assert (graded.grader.where, graded.grader.image_digest) == ("environment", RECORDED_DIGEST)


@DOCKER_GRADE
class TestDockerGradeBoundary:
    async def test_a_graded_verdict_from_another_image_is_refused(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        container.digest = OTHER_DIGEST
        store, plan = await _executed(tmp_path, docker=True)
        with pytest.raises(GradeRefusedError):
            await _grade(tmp_path, store, plan)
        assert not (store.replicate_dir(plan.tasks[0].key) / GRADES_JSONL).exists()

    async def test_an_ungraded_row_is_accepted(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        store, plan = await _executed(tmp_path, docker=True)
        assert await _grade(tmp_path, store, plan) is not None

    async def test_an_execution_fact_is_exempt(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        """A crashed docker row is still graded — the diagnostics — never refused for its outcome."""
        store, plan = await _executed(tmp_path, docker=True, outcome=Outcome.CRASHED)
        graded = await _grade(tmp_path, store, plan)
        assert graded is not None
        assert (graded.criteria, graded.verdict) == ([], "FAIL")
        assert graded.diagnostics

    async def test_a_graded_run_short_circuits(self, tmp_path: Path, container: type[FakeContainer]) -> None:
        """A resume skips a graded row; an explicit evaluate appends a second line beside it."""
        store, plan = await _executed(tmp_path, docker=True)
        await _grade(tmp_path, store, plan)
        key = plan.tasks[0].key
        assert decide(store.status(key), frozenset({"execute", "grade"})) == "skip"
        await _grade(tmp_path, store, plan)
        assert len(store.load(key).grades) == 2

    async def test_an_execution_fact_from_another_image_is_still_refused(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        container.digest = OTHER_DIGEST
        store, plan = await _executed(tmp_path, docker=True, outcome=Outcome.CRASHED)
        with pytest.raises(GradeRefusedError):
            await _grade(tmp_path, store, plan)

    async def test_a_refused_grade_leaves_the_row_as_it_was(
        self, tmp_path: Path, container: type[FakeContainer]
    ) -> None:
        container.digest = OTHER_DIGEST
        store, plan = await _executed(tmp_path, docker=True)
        before = store.reindex().rows[0]
        with pytest.raises(GradeRefusedError):
            await _grade(tmp_path, store, plan)
        after = store.reindex().rows[0]
        assert (after.status, after.quarantine) == (before.status, before.quarantine)

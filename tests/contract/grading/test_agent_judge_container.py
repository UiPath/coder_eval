"""Under docker the agent judge runs in a container of its own (ADR 0013#agent-judge-runs-in-container).

The graded workspace is in a framework-image container whose host mapping holds a fabricated
judge login and two other credentials. The judge kind's scripted adapter runs in the judge's own
container, reports what it sees there, and calls ``submit_verdict`` through the adapter's relay,
so the verdict proves the relay. No model. The image is the framework image with the kit
(`make docker-image`).
"""

from __future__ import annotations

import dataclasses
import importlib.metadata
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest
from pydantic import Field

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.docker_owner import LIVE_CONTAINERS
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import AdapterFiles
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading import agent_judge
from coder_eval.grading.agent_judge import AgentExecutor
from coder_eval.grading.checkers import Evidence, JudgeServices
from coder_eval.harness.base import Harness, adapter_files_of
from coder_eval.harness.registry import HARNESS_GROUP, load_harnesses
from coder_eval.harness.registry import _reset_for_tests as reset_registry
from coder_eval.schema.inputs.agent_config import BaseAgentConfig, SettingSource, SystemPromptMode, parse_agent_config
from coder_eval.schema.inputs.agent_config import _reset_kind_configs as reset_kind_configs
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.routing import DirectRoute
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.grade import JudgeDetail
from coder_eval.schema.settings import Settings
from coder_eval.testing import write_fake_adapter
from tests.contract.env.conftest import DOCKER_USERS, FRAMEWORK_IMAGE, docker_is_usable, with_agent_user
from tests.factories import env_spec, score_of
from tests.hermetic import hermetic_path
from tests.unit.harness.fake_adapter_harness import CLEAN, PACKAGE_DIR, FakeAdapterHarness
from tests.unit.harness.fake_harness import NoModeConfig, fake_contract


pytestmark = pytest.mark.docker

KIND = "fake-relay-judge"
LOGIN = "FAKE_RELAY_JUDGE_API_KEY"
LOGIN_VALUE = "fabricated-judge-login-0007"
TASK_SECRET_NAME = "UIPATH_ACCESS_TOKEN"  # noqa: S105 — a variable name, not a value
TASK_SECRET = "fabricated-task-secret-0007"  # noqa: S105 — a fake value no container may hold
MODEL_KEY_NAME = "ANTHROPIC_API_KEY"
MODEL_KEY = "sk-ant-fabricated-key-0007"
LOGIN_FILE = ".fake-judge/login.json"
NOT_A_LOGIN_FILE = "not-a-login-file"
REQUESTS_IN_THE_CONTAINER = "/tmp/coder-eval-fake-requests.jsonl"  # noqa: S108 — a path inside the container


class RelayJudgeConfig(NoModeConfig):
    """The fields the judge's floor forces, as the Claude config declares them."""

    type: Literal["fake-relay-judge"] = "fake-relay-judge"  # type: ignore[assignment]
    system_prompt_mode: SystemPromptMode = "append"
    sdk_options: dict[str, Any] = Field(default_factory=dict)
    setting_sources: list[SettingSource] | None = None


class RelayJudgeHarness(FakeAdapterHarness):
    """An adapter kind whose scripted adapter calls the verdict tool from inside its environment."""

    kind: ClassVar[str] = KIND
    contract: ClassVar[HarnessContract] = fake_contract(stall_seconds=None, credential_variables=(LOGIN,)).model_copy(
        update={"home_files": (LOGIN_FILE,)}
    )
    config_model: ClassVar[type[BaseAgentConfig]] = RelayJudgeConfig
    hosts_in_process_tools: ClassVar[bool] = True


def _body(host_home: Path) -> str:
    """The adapter's turn: what the judge sees in its container, sent as the verdict's findings."""
    return (
        "import pathlib\n"
        'home = pathlib.Path(os.environ["HOME"])\n'
        "facts = [\n"
        '    f"uid={os.getuid()}",\n'
        '    f"credentials={sorted(adapter.credentials)}",\n'
        f'    f"login_in_env={{{LOGIN!r} in os.environ}}",\n'
        f'    f"task_secret_in_env={{{TASK_SECRET_NAME!r} in os.environ}}",\n'
        f'    f"model_key_in_env={{{MODEL_KEY_NAME!r} in os.environ}}",\n'
        f'    f"login_file={{(home / {LOGIN_FILE!r}).is_file()}}",\n'
        f'    f"other_home_file={{(home / {NOT_A_LOGIN_FILE!r}).exists()}}",\n'
        f'    f"host_home={{pathlib.Path({str(host_home)!r}).exists()}}",\n'
        "    f\"workspace={sorted(os.listdir('.'))}\",\n"
        "]\n"
        'text = await call_tool("submit_verdict", {"score": 0.9, "rationale": "relayed", "findings": facts})\n'
        'emit({"method": "note", "params": {"text": text}})\n'
    ) + CLEAN


@pytest.fixture(autouse=True)
def _needs_docker() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


@pytest.fixture
def relay_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The relay judge kind registered, its adapter installed; yields the host HOME it copies from."""
    host_home = tmp_path / "host-home"
    (host_home / LOGIN_FILE).parent.mkdir(parents=True)
    (host_home / LOGIN_FILE).write_text("{}", encoding="utf-8")
    (host_home / NOT_A_LOGIN_FILE).write_text("host only", encoding="utf-8")
    fake_dir = tmp_path / "fake"
    module = write_fake_adapter(fake_dir, _body(host_home), requests_file=REQUESTS_IN_THE_CONTAINER)
    fake_dir.chmod(0o755)
    module.chmod(0o644)
    installed = AdapterFiles(PACKAGE_DIR, module)

    def files_of(harness: type[Harness]) -> AdapterFiles | None:
        return installed if issubclass(harness, RelayJudgeHarness) else adapter_files_of(harness)

    monkeypatch.setattr(agent_judge, "adapter_files_of", files_of)
    point = importlib.metadata.EntryPoint(name=KIND, value=f"{__name__}:RelayJudgeHarness", group=HARNESS_GROUP)
    load_harnesses()
    load_harnesses(entry_points=lambda group: [point] if group == HARNESS_GROUP else [])
    try:
        yield host_home
    finally:
        reset_registry()
        reset_kind_configs()
        load_harnesses()


@pytest.fixture
async def graded(tmp_path: Path) -> AsyncIterator[DockerEnvironment]:
    """The agent's container, its workspace holding one file, its host mapping holding credentials."""
    workspace = tmp_path / "graded"
    workspace.mkdir()
    (workspace / "main.py").write_text("print('hi')\n", encoding="utf-8")
    environ = {
        "PATH": hermetic_path(),
        "HOME": str(tmp_path / "client-home"),
        LOGIN: LOGIN_VALUE,
        TASK_SECRET_NAME: TASK_SECRET,
        MODEL_KEY_NAME: MODEL_KEY,
    }
    base = env_spec(
        tmp_path,
        workspace=workspace,
        sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=FRAMEWORK_IMAGE, network="none")),
        task_id="contract/judge-graded",
        environ=environ,
    )
    environment = DockerEnvironment(
        dataclasses.replace(with_agent_user(base, DOCKER_USERS["docker"]), secrets={TASK_SECRET_NAME: TASK_SECRET})
    )
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


async def test_the_judge_runs_in_its_own_container_and_its_verdict_crosses_the_relay(
    relay_judge: Path, graded: DockerEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    judges: list[DockerEnvironment] = []
    pid_one: list[str] = []

    class Recorded(DockerEnvironment):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            judges.append(self)

        async def stop(self) -> None:
            environ = await self.exec(["cat", "/proc/1/environ"], timeout_seconds=30)
            pid_one.append(environ.stdout)
            await super().stop()

    monkeypatch.setattr(agent_judge, "DockerEnvironment", Recorded)
    build = WorkspaceBuild(root=graded.workspace_root, scratch=graded.scratch_root, ignore=effective_ignore_patterns())
    services = JudgeServices(
        settings=Settings(), route=DirectRoute(), host_home=relay_judge, env=graded, judge_image=graded.image_digest
    )
    criterion = AgentJudgeCriterion(
        description="judged", prompt="grade", include_reference=False, agent=parse_agent_config(type=KIND)
    )

    result = await AgentExecutor().check(criterion, Evidence(workspace=EnvWorkspace(graded, build), judge=services))

    assert score_of(result) == 0.9, result.details
    assert isinstance(result.detail, JudgeDetail)
    assert result.detail.findings == [
        f"uid={DOCKER_USERS['docker']}",
        f"credentials={[LOGIN]}",
        "login_in_env=False",
        "task_secret_in_env=False",
        "model_key_in_env=False",
        "login_file=True",
        "other_home_file=False",
        "host_home=False",
        "workspace=['main.py']",
    ]
    (judge,) = judges
    assert judge.container != graded.container
    assert judge.image_digest == graded.image_digest
    assert judge.spec.sandbox.docker.network == "bridge"
    (environ,) = pid_one
    assert environ, "the judge container's pid 1 environment was not read"
    for value in (LOGIN_VALUE, TASK_SECRET, MODEL_KEY):
        assert value not in environ
    listed = await graded._docker("ps", "-aq", "--filter", f"name=^{judge.container}$")
    assert (listed.exit_code, listed.stdout.strip()) == (0, "")
    assert judge.container not in LIVE_CONTAINERS
    assert not judge.spec.workspace.parent.exists()

"""Under docker the agent judge runs in a container of its own (ADR 0031#agent-judge-runs-in-container).

The graded workspace is in a framework-image container whose host mapping holds a fabricated
judge login and two other credentials. The judge kind's scripted adapter runs in the judge's own
container, reports what it sees there (its credentials, its HOME, its copy, or the staged
reference), and calls ``submit_verdict`` through the adapter's relay, so the verdict proves the
relay. No model. The image is the framework image with the kit
(`make docker-image`).
"""

from __future__ import annotations

import dataclasses
import importlib.metadata
import os
from collections.abc import AsyncIterator, Callable, Iterator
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
from coder_eval.schema.inputs.container_paths import CONTAINER_SCRATCH_DIR, REFERENCES_SUBDIR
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
STAGED_REFERENCE = f"{CONTAINER_SCRATCH_DIR}/{REFERENCES_SUBDIR}"
REFERENCE_VALUE = "REAL"
NESTED_FILE = "sub/deep.txt"
NESTED_VALUE = "DEEP"
STRICT_UMASK = 0o077
"""A host umask that makes every new directory ``0700``: the judge's uid must still read the reference."""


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
        update={"login_files": (LOGIN_FILE,)}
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


def _reference_body(_host_home: Path) -> str:
    """The adapter's turn: what the judge can read, write, replace, plant and rename in the staged reference."""
    return (
        "import pathlib\n"
        f"reference = pathlib.Path({STAGED_REFERENCE!r})\n"
        "real = reference / 'real.txt'\n"
        f"deep = reference / {NESTED_FILE!r}\n"
        "def attempt(action, errors=PermissionError):\n"
        "    try:\n"
        "        action()\n"
        "    except errors:\n"
        "        return 'denied'\n"
        "    return 'allowed'\n"
        "def read(path):\n"
        "    try:\n"
        "        return path.read_text()\n"
        "    except PermissionError:\n"
        "        return 'unreadable'\n"
        "def replace():\n"
        "    real.unlink()\n"
        "    real.write_text('FAKE')\n"
        "directory = os.stat(reference)\n"
        "facts = [\n"
        '    f"reference_read={read(real)}",\n'
        '    f"reference_deep={read(deep)}",\n'
        '    f"reference_owner={os.stat(real).st_uid}",\n'
        '    f"reference_dir_owner={directory.st_uid}",\n'
        '    f"reference_dir_writable={bool(directory.st_mode & 0o022)}",\n'
        "    f\"reference_write={attempt(lambda: open(real, 'a').close())}\",\n"
        '    f"reference_replace={attempt(replace)}",\n'
        "    f\"reference_plant={attempt(lambda: (reference / 'planted.txt').write_text('PLANTED'))}\",\n"
        "    f\"reference_rename={attempt(lambda: os.rename(reference, f'{reference}-x'), OSError)}\",\n"
        "    f\"reference_named={(str(reference) + '/') in turn.prompt}\",\n"
        "    f\"reference_variable={os.environ.get('REFERENCE_DIR') == str(reference)}\",\n"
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
def relay_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[Path]:
    """The relay judge kind registered, its adapter installed; yields the host HOME it copies from.

    The adapter reports the HOME and the copy (`_body`), or, when the case parametrizes the
    fixture with `_reference_body`, the staged reference.
    """
    body: Callable[[Path], str] = getattr(request, "param", _body)
    host_home = tmp_path / "host-home"
    (host_home / LOGIN_FILE).parent.mkdir(parents=True)
    (host_home / LOGIN_FILE).write_text("{}", encoding="utf-8")
    (host_home / NOT_A_LOGIN_FILE).write_text("host only", encoding="utf-8")
    fake_dir = tmp_path / "fake"
    module = write_fake_adapter(fake_dir, body(host_home), requests_file=REQUESTS_IN_THE_CONTAINER)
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
async def graded(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[DockerEnvironment]:
    """The agent's container, its workspace holding one file, its host mapping holding credentials.

    The judge's own key is in the mapping unless the case parametrizes the fixture with ``False``.
    """
    workspace = tmp_path / "graded"
    workspace.mkdir()
    (workspace / "main.py").write_text("print('hi')\n", encoding="utf-8")
    key = {LOGIN: LOGIN_VALUE} if getattr(request, "param", True) else {}
    environ = {
        "PATH": hermetic_path(),
        "HOME": str(tmp_path / "client-home"),
        **key,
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


@pytest.mark.parametrize(
    ("graded", "key_set"), [(True, True), (False, False)], indirect=["graded"], ids=["key-set", "no-key"]
)
async def test_the_judge_runs_in_its_own_container_and_its_verdict_crosses_the_relay(
    relay_judge: Path, graded: DockerEnvironment, monkeypatch: pytest.MonkeyPatch, key_set: bool
) -> None:
    """The login file reaches the judge's HOME only when no key of its own is set (`home_copies`)."""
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
        f"credentials={[LOGIN] if key_set else []}",
        "login_in_env=False",
        "task_secret_in_env=False",
        "model_key_in_env=False",
        f"login_file={not key_set}",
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


@pytest.mark.parametrize("relay_judge", [_reference_body], indirect=True, ids=["reference"])
async def test_the_judges_reference_is_root_owned_and_read_only_outside_its_copy(
    relay_judge: Path, graded: DockerEnvironment, tmp_path: Path
) -> None:
    """The reference is staged in the judge container's scratch, never in its copy; its directories are root's."""
    reference = tmp_path / "reference"
    (reference / NESTED_FILE).parent.mkdir(parents=True)
    (reference / "real.txt").write_text(REFERENCE_VALUE, encoding="utf-8")
    (reference / NESTED_FILE).write_text(NESTED_VALUE, encoding="utf-8")
    build = WorkspaceBuild(root=graded.workspace_root, scratch=graded.scratch_root, ignore=effective_ignore_patterns())
    services = JudgeServices(
        settings=Settings(), route=DirectRoute(), host_home=relay_judge, env=graded, judge_image=graded.image_digest
    )
    criterion = AgentJudgeCriterion(
        description="judged", prompt="grade", include_reference=True, agent=parse_agent_config(type=KIND)
    )
    ev = Evidence(workspace=EnvWorkspace(graded, build), judge=services, reference_dir=reference)

    umask = os.umask(STRICT_UMASK)
    try:
        result = await AgentExecutor().check(criterion, ev)
    finally:
        os.umask(umask)

    assert score_of(result) == 0.9, result.details
    assert isinstance(result.detail, JudgeDetail)
    assert result.detail.findings == [
        f"reference_read={REFERENCE_VALUE}",
        f"reference_deep={NESTED_VALUE}",
        "reference_owner=0",
        "reference_dir_owner=0",
        "reference_dir_writable=False",
        "reference_write=denied",
        "reference_replace=denied",
        "reference_plant=denied",
        "reference_rename=denied",
        "reference_named=True",
        "reference_variable=True",
        "workspace=['main.py']",
    ]

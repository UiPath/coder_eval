"""Under docker the Codex key reaches the app-server's environment, never the adapter's spawn environment
(ADR 0021#credentials-on-stdin-after-ready).

The host has ``CODEX_API_KEY`` set and the task keeps the default `env_passthrough`. The launch is
Codex's own `build_launch`, so its key is a credential of the overlay; a fake adapter spawns
`printenv` as its child with `base.merged_env`, as the Codex adapter spawns the app-server, and
reports whether the child, and the adapter itself, saw the key. No model; the image is the
framework image with the kit (`make docker-image`).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.protocol import AdapterFiles
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.runner import TurnRunner
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.testing import write_fake_adapter
from coder_eval.testing.conformance import conformance_spec
from coder_eval_codex.config import CodexAgentConfig
from coder_eval_codex.contract import CODEX_KEY_VAR
from coder_eval_codex.launch import build_launch
from coder_eval_codex.settings import CodexSettings
from tests.contract.env.conftest import DOCKER_USERS, FRAMEWORK_IMAGE, docker_is_usable, with_agent_user
from tests.factories import env_spec
from tests.hermetic import hermetic_path
from tests.unit.harness.fake_adapter_harness import CLEAN, PACKAGE_DIR, FakeAdapterHarness
from tests.unit.harness.fake_harness import FakeAgentConfig


pytestmark = pytest.mark.docker

KEY = "sk-fabricated-codex-key-0003"
BUDGETS = RunnerBudgets(turn_timeout_s=30.0, interrupt_seconds=2.0, reap_seconds=2.0)
REQUESTS_IN_THE_CONTAINER = "/tmp/coder-eval-key-requests.jsonl"  # noqa: S108 — a path inside the container

PRINTENV_CHILD = f"""
import hashlib, subprocess
child = subprocess.run(
    ["printenv", "{CODEX_KEY_VAR}"], env=base.merged_env(turn, adapter.credentials),
    stdin=subprocess.DEVNULL, capture_output=True, text=True,
)
seen = hashlib.sha256(child.stdout.strip().encode()).hexdigest()
emit({{"method": "note", "params": {{"child": seen, "adapter": "{CODEX_KEY_VAR}" in os.environ}}}})
"""
"""The turn: the child's view of the key as a digest, and whether the adapter's own environment has it."""


@pytest.fixture
def usable() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _installed(directory: Path) -> AdapterFiles:
    module = write_fake_adapter(directory, PRINTENV_CHILD + CLEAN, requests_file=REQUESTS_IN_THE_CONTAINER)
    directory.chmod(0o755)
    module.chmod(0o644)
    return AdapterFiles(PACKAGE_DIR, module)


@pytest.mark.parametrize("driver", list(DOCKER_USERS))
async def test_the_key_is_in_the_app_servers_environment_and_nowhere_else(
    usable: None, tmp_path: Path, driver: str
) -> None:
    base = env_spec(
        tmp_path,
        sandbox=SandboxConfig(docker=DockerDriverConfig(image=FRAMEWORK_IMAGE)),
        task_id="contract/codex-key",
        environ={"PATH": hermetic_path(), "HOME": str(tmp_path), CODEX_KEY_VAR: KEY},
    )
    spec = dataclasses.replace(with_agent_user(base, DOCKER_USERS[driver]), adapter=_installed(tmp_path / "fake"))
    codex = build_launch(
        conformance_spec(
            CodexAgentConfig(type="codex"),
            workspace_cwd="/work",
            home="/root",
            harness_settings=CodexSettings(codex_api_key=KEY),
        )
    )
    lines: list[HarnessLine | RunnerLine] = []
    environment = DockerEnvironment(spec)
    await environment.start()
    try:
        runner = TurnRunner(
            FakeAdapterHarness(env=codex.env, credentials=codex.credentials),
            environment,
            requested=Requested(model="fake/model"),
            contract=FakeAdapterHarness.contract,
            limits=None,
            armed=(),
            stream=lines.append,
            budgets=BUDGETS,
            retries=False,
        )
        await runner.open()
        try:
            attempted = await runner.run_turn(
                conformance_spec(FakeAgentConfig(), workspace_cwd=str(environment.workspace_root))
            )
        finally:
            await runner.close()
        container = await environment.exec(["printenv", CODEX_KEY_VAR], timeout_seconds=30)
    finally:
        await environment.stop()

    assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
    (note,) = [
        json.loads(line.line)["params"]
        for line in lines
        if isinstance(line, HarnessLine) and line.src == "stdout" and '"child"' in line.line
    ]
    assert note == {"child": hashlib.sha256(KEY.encode()).hexdigest(), "adapter": False}
    assert (container.exit_code, container.stdout.strip()) == (1, ""), "the container's environment holds the key"
    assert all(KEY not in line.model_dump_json() for line in lines), "a stored line carries the key"

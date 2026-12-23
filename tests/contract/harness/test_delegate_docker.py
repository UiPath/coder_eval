"""Delegate under docker, over a fake SDK in a read-only mount (ADR 0023#delegate-runs-under-docker).

The host has a fake ``@uipath/delegate-sdk`` install; the harness names its ``node_modules`` as the
vendor dir, docker mounts it read-only, and the real ``host.mjs`` runs in the framework image as the
agent. The token travels only on the host's first stdin line, so neither the container's own
environment, nor a stored line, nor any ``/proc/<pid>/environ`` or ``cmdline`` a tool of the agent's
uid can read holds it. No model; the image is the framework image (`make docker-image`).
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from coder_eval.env.docker import DockerEnvironment
from coder_eval.harness.attempt import RunnerBudgets
from coder_eval.harness.runner import TurnRunner
from coder_eval.schema.inputs.container_paths import vendor_mount_point
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.testing.conformance import conformance_spec
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import MINIMUM_SDK_VERSION
from coder_eval_uipath.delegate.harness import DelegateHarness
from coder_eval_uipath.delegate.settings import DelegateSettings
from tests.contract.env.conftest import DOCKER_USERS, FRAMEWORK_IMAGE, docker_is_usable, with_agent_user
from tests.factories import env_spec
from tests.hermetic import hermetic_path


pytestmark = pytest.mark.docker

TOKEN = "tok-fabricated-delegate-0004"  # noqa: S105 — a fake
BUDGETS = RunnerBudgets(turn_timeout_s=60.0, interrupt_seconds=2.0, reap_seconds=2.0)
FAKE_SDK = Path(__file__).parents[3] / "vendors" / "uipath" / "tests" / "fake_sdk.mjs"
RECORD = "/tmp/fake-record.json"  # noqa: S108 — a path inside the container
DUMP = "/tmp/procdump.txt"  # noqa: S108 — a path inside the container
"""In ``/tmp``, as the record is: the case never hands the workspace over, so a uid agent cannot write in it."""
USAGE = {"promptTokens": 10, "promptTokensCached": 0, "cacheCreationTokens": 0, "completionTokens": 1}
SCRIPT = {
    "proc_dump": DUMP,
    "steps": [{"event": {"type": "message", "content": "done"}}, {"usage": USAGE}],
    "result": "done",
}
"""The fake turn: one reply and one model call, after the dump."""


SETTINGS_ENVIRON = {
    "DELEGATE_AUTH_TOKEN": TOKEN,
    "DELEGATE_TENANT_ID": "t",
    "DELEGATE_ORG_ID": "o",
    "DELEGATE_ENV": "alpha",
}
"""The host's own environment holds the credential, as a CI or `.env` run's does, so a name that
forwarding let through would show in the container."""


@pytest.fixture
def usable() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


def _install(root: Path) -> Path:
    """A fake SDK install under ``root``, readable by any uid, as npm writes one; its ``node_modules``."""
    modules = root / "node_modules"
    package = modules / "@uipath" / "delegate-sdk"
    (package / "dist").mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"version": MINIMUM_SDK_VERSION}), encoding="utf-8")
    shutil.copyfile(FAKE_SDK, package / "dist" / "index.mjs")
    (modules / "fake-script.json").write_text(json.dumps(SCRIPT), encoding="utf-8")
    for path in (root, *root.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return modules


@pytest.mark.parametrize("driver", list(DOCKER_USERS))
async def test_the_token_reaches_the_sdk_and_no_process_a_tool_can_read(
    usable: None, tmp_path: Path, driver: str
) -> None:
    modules = _install(tmp_path / "sdk")
    environ = {
        "PATH": hermetic_path(),
        "HOME": str(tmp_path / "home"),
        "DELEGATE_SDK_NODE_MODULES": str(modules.parent),
        **SETTINGS_ENVIRON,
    }
    vendor = DelegateHarness.vendor_dir(environ)
    assert vendor == modules.resolve()
    base = env_spec(
        tmp_path,
        sandbox=SandboxConfig(docker=DockerDriverConfig(image=FRAMEWORK_IMAGE)),
        task_id="contract/delegate-docker",
        environ=environ,
    )
    spec = dataclasses.replace(with_agent_user(base, DOCKER_USERS[driver]), vendor_dir=vendor)
    lines: list[HarnessLine | RunnerLine] = []
    environment = DockerEnvironment(spec)
    await environment.start()
    try:
        runner = TurnRunner(
            DelegateHarness(),
            environment,
            requested=Requested(model=None),
            contract=DelegateHarness.contract,
            limits=None,
            armed=(),
            stream=lines.append,
            budgets=BUDGETS,
            retries=False,
        )
        version = await runner.open()
        try:
            attempted = await runner.run_turn(
                conformance_spec(
                    DelegateAgentConfig(type="delegate"),
                    workspace_cwd=str(environment.workspace_root),
                    home="/root",
                    harness_settings=DelegateSettings(
                        **{name.lower(): value for name, value in SETTINGS_ENVIRON.items()}
                    ),
                    env_overlay={
                        "FAKE_SDK_SCRIPT": f"{vendor_mount_point(vendor)}/fake-script.json",
                        "FAKE_SDK_RECORD": RECORD,
                    },
                )
            )
            assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        finally:
            await runner.close()
        record = json.loads(await environment.read(RECORD))
        dump = await environment.read(DUMP)
        container = await environment.exec(["printenv", "DELEGATE_AUTH_TOKEN"], timeout_seconds=30)
        write = await environment.exec(["touch", f"{vendor_mount_point(vendor)}/x"], timeout_seconds=30, as_agent=True)
    finally:
        await environment.stop()

    assert version == MINIMUM_SDK_VERSION
    assert record["options"]["auth"]["accessToken"] == TOKEN, "the token did not reach the SDK"
    assert b"PATH=" in dump, "the dump read no process environment"
    assert b"host.mjs" in dump, "the dump did not read the host, the one process the token reached"
    assert TOKEN.encode() not in dump, "a process a tool can read holds the token"
    assert all(TOKEN not in line.model_dump_json() for line in lines), "a stored line carries the token"
    assert (container.exit_code, container.stdout.strip()) == (1, ""), "the container's environment holds the token"
    assert write.exit_code != 0, "the vendor mount is writable"

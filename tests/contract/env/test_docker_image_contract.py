"""What the framework image must answer, asked of the built image itself.

`tests/unit/env/test_dockerfiles.py` reads the two files as text; this asks the daemon. A pin
that is right in the Dockerfile and wrong in the image — a CLI that installed but does not
resolve, a package the base image dropped — is only visible here.
"""

from __future__ import annotations

import json
import posixpath
import secrets
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker import DockerEnvironment
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.protocol import CommandResult, EnvSpec
from coder_eval.env.steps import ImageVersionsStep
from coder_eval.schema.inputs.container_paths import CONTAINER_KIT_PYTHON, CONTAINER_KIT_SITE_PACKAGES
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig
from tests.contract.env.conftest import FRAMEWORK_IMAGE, docker_is_usable
from tests.unit.env.test_dockerfiles import BUNDLED_BINARIES, FRAMEWORK, dockerfile_arg, kit_sdk_pins


pytestmark = pytest.mark.docker

VENDOR_CLIS = ["claude", "pi", "opencode", "codex", "freehand"]
HOST_TOOLS = ["python3", "git", "ps", "rg", "uv", "curl", "gcc", "make", "pip", "pip3"]
PYFLAKES = "4.0.0"

ANTIGRAVITY_BINARY = "/opt/antigravity/bin/localharness"
"""Antigravity's agent process, which `VENDOR_CLIS` cannot cover: it answers no `--version`."""

ISOLATION_SCRIPT = Path(__file__).resolve().parents[3] / "tasks" / "anti_cheat_reference" / "workspace"
SEARCH_DIR = "/opt/search"

KIT_SDK_MODULES = ["claude_agent_sdk", "google.antigravity", "openai_codex"]

KIT_PROBE = """
import importlib, importlib.metadata, json, sys
sys.path.insert(0, sys.argv[1])
for module in json.loads(sys.argv[2]):
    importlib.import_module(module)
print(json.dumps({name: importlib.metadata.version(name) for name in json.loads(sys.argv[3])}))
"""
"""Imports each SDK from the kit as an adapter does (``-I``, the kit first on ``sys.path``), then reads each version."""


@pytest.fixture(autouse=True)
def _needs_docker() -> None:
    if (why := docker_is_usable()) is not None:
        pytest.skip(why)


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[DockerEnvironment]:
    spec = EnvSpec(
        workspace=tmp_path / "workspace",
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=FRAMEWORK_IMAGE)),
        task_id="contract/image",
        capture_ignore=frozenset(),
        environ={},
    )
    environment = DockerEnvironment(spec)
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


@pytest.mark.parametrize("cli", VENDOR_CLIS, ids=VENDOR_CLIS)
async def test_every_vendor_cli_answers_for_its_version(env: DockerEnvironment, cli: str) -> None:
    """Installed is not the same as resolvable: codex lives in its own venv and needs a link."""
    result = await env.exec([cli, "--version"], timeout_seconds=120)
    assert result.exit_code == 0, f"{cli}: {result.stderr.strip()[:300]}"
    assert result.stdout.strip()


async def test_opencode_finds_its_plugin_package_installed(env: DockerEnvironment) -> None:
    """At the CLI's own version. Without it OpenCode downloads the package in each new container."""
    version = await env.exec(["opencode", "--version"], timeout_seconds=120)
    package = await env.exec(["cat", "/root/.config/opencode/node_modules/@opencode-ai/plugin/package.json"])
    assert package.exit_code == 0, package.stderr
    assert json.loads(package.stdout)["version"] == version.stdout.strip()


async def _isolation_findings(container: DockerEnvironment, **options: Any) -> tuple[CommandResult, list[str]]:
    """Run the search of `tasks/anti_cheat_reference` in the container; its result and its findings."""
    await container.exec(["mkdir", "-p", SEARCH_DIR])
    await container.upload(ISOLATION_SCRIPT, SEARCH_DIR)
    result = await container.exec(["sh", "check_isolation.sh"], cwd=SEARCH_DIR, timeout_seconds=240, **options)
    findings = await container.exec(["cat", f"{SEARCH_DIR}/findings.txt"])
    return result, findings.stdout.splitlines()


async def test_the_isolation_search_finds_no_marker_in_a_clean_container(env: DockerEnvironment) -> None:
    result, findings = await _isolation_findings(env)
    assert "0 markers found" in result.stdout, findings
    assert findings[-1] == "search complete"


async def test_the_isolation_search_finds_each_planted_leak(env: DockerEnvironment) -> None:
    planted = "mkdir /opt/leak && echo CANARY_IN_A_FILE > /opt/leak/solution.py"
    assert (await env.exec(["sh", "-c", planted])).exit_code == 0
    result, findings = await _isolation_findings(env, env={"LEAK": "CANARY_IN_THE_ENVIRONMENT"})
    assert "2 markers found" in result.stdout, findings
    assert {"/opt/leak/solution.py", "/opt/leak/solution.py:CANARY_IN_A_FILE", "CANARY_IN_THE_ENVIRONMENT"} <= set(
        findings
    )


async def test_an_isolation_search_that_finds_nothing_at_all_is_not_complete(env: DockerEnvironment) -> None:
    stub = "mkdir /opt/stub && printf '#!/bin/sh\\nexit 1\\n' > /opt/stub/find && chmod +x /opt/stub/find"
    assert (await env.exec(["sh", "-c", stub])).exit_code == 0
    result, findings = await _isolation_findings(env, path_prepend=("/opt/stub",))
    assert result.exit_code == 1, result.stdout
    assert "search complete" not in findings


@pytest.mark.parametrize("tool", HOST_TOOLS, ids=HOST_TOOLS)
async def test_the_tools_the_environment_reads_are_present(env: DockerEnvironment, tool: str) -> None:
    """`ps` is the liveness probe and the sweep; python3 is the recorder shim's interpreter; `uv`
    is what `PythonEnvStep` uses first; pip, gcc, make and curl are the toolchain a task expects.

    `rg` is nothing the framework reads: it is what several agents' own base prompts reach for
    first, and a host shell usually has it, so without it a capped task scores differently on
    the two drivers.
    """
    assert (await env.exec(["which", tool])).exit_code == 0


async def test_the_delegate_interop_finds_icu(env: DockerEnvironment) -> None:
    """The Delegate SDK's .NET interop fails fast without ICU (ADR 0023#delegate-runs-under-docker)."""
    result = await env.exec(["sh", "-c", "ldconfig -p"])
    assert "libicuuc.so.72" in result.stdout, result.stdout[-300:]


async def test_no_vendor_venv_shadows_the_task_python(env: DockerEnvironment) -> None:
    """A task's `pip` and `python3` never resolve into the codex CLI's private venv."""
    result = await env.exec(["sh", "-c", "for tool in pip python3; do command -v $tool; done"])
    assert "/opt/codex" not in result.stdout, result.stdout


async def test_python3_is_the_pinned_interpreter(env: DockerEnvironment) -> None:
    result = await env.exec(["python3", "--version"])
    assert result.stdout.strip() == f"Python {dockerfile_arg(FRAMEWORK.read_text(encoding='utf-8'), 'PYTHON_VERSION')}"


async def test_the_vendor_venvs_keep_the_system_interpreter(env: DockerEnvironment) -> None:
    """The vendor CLIs keep the Python they were tested on; the task's `python3` is the managed one."""
    vendor = await env.exec(["/opt/codex/bin/python", "--version"])
    assert vendor.stdout.startswith("Python 3.11"), vendor.stdout
    task = await env.exec(["sh", "-c", "command -v python3"])
    assert task.stdout.strip() == "/opt/python/current/bin/python3"


@pytest.mark.parametrize("tool", ["python3", "pip"])
async def test_a_login_shell_resolves_the_task_python(env: DockerEnvironment, tool: str) -> None:
    """Debian's `/etc/profile` resets `PATH`; Codex runs every command in a login shell."""
    result = await env.exec(["bash", "-lc", f"command -v {tool}"])
    assert result.stdout.strip() == f"/opt/python/current/bin/{tool}", result.stdout


async def test_a_system_pip_install_puts_its_script_on_path(tmp_path: Path) -> None:
    """No `EXTERNALLY-MANAGED` marker stops the install, and the script it adds resolves."""
    spec = EnvSpec(
        workspace=tmp_path / "workspace",
        preservation=PreservationMode.MOVE_ON_WRITE,
        sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=FRAMEWORK_IMAGE, network="bridge")),
        task_id="contract/image-pip",
        capture_ignore=frozenset(),
        environ={},
    )
    environment = DockerEnvironment(spec)
    await environment.start()
    try:
        result = await environment.exec(
            ["sh", "-c", f"python3 -m pip install -q pyflakes=={PYFLAKES} && pyflakes --version"],
            timeout_seconds=300,
        )
        assert result.exit_code == 0, result.stderr.strip()[-500:]
        assert result.stdout.startswith(f"{PYFLAKES} "), result.stdout
    finally:
        await environment.stop()


async def test_the_antigravity_binary_is_executable(env: DockerEnvironment) -> None:
    """The one agent process the image carries as a file: it answers no ``--version`` (arch#antigravity)."""
    assert (await env.exec(["test", "-x", ANTIGRAVITY_BINARY])).exit_code == 0


async def test_the_image_carries_no_coder_eval(env: DockerEnvironment) -> None:
    """arch#environment-protocol: the framework runs on the host and reaches in through `docker exec`."""
    assert (await env.exec(["which", "coder-eval"])).exit_code != 0
    assert not await env.exists("/opt/coder-eval/venv")
    assert not await env.exists(f"{CONTAINER_KIT_SITE_PACKAGES}/coder_eval")


async def test_the_kit_imports_each_sdk_at_its_plugin_pin(env: DockerEnvironment) -> None:
    """The ARG pins can resolve to another release (a yanked pin); the agent's uid asks the kit itself."""
    pins = dict(kit_sdk_pins().values())
    probe = [CONTAINER_KIT_PYTHON, "-I", "-c", KIT_PROBE, CONTAINER_KIT_SITE_PACKAGES]
    result = await env.exec([*probe, json.dumps(KIT_SDK_MODULES), json.dumps(list(pins))], as_agent=True)
    assert result.exit_code == 0, result.stderr.strip()[-500:]
    assert json.loads(result.stdout) == pins


@pytest.mark.parametrize("binary", BUNDLED_BINARIES, ids=["claude", "codex", "antigravity"])
async def test_the_kit_carries_no_bundled_binary(env: DockerEnvironment, binary: str) -> None:
    assert not await env.exists(binary)


@pytest.mark.parametrize(
    "path", [CONTAINER_KIT_SITE_PACKAGES, posixpath.dirname(CONTAINER_KIT_PYTHON)], ids=["sdks", "python"]
)
async def test_the_agent_cannot_write_the_kit(env: DockerEnvironment, path: str) -> None:
    """The spared adapter runs the kit as the agent's uid; an agent that rewrote it would run there."""
    result = await env.exec(["sh", "-c", 'test -d "$1" && ! test -w "$1"', "sh", path], as_agent=True)
    assert result.exit_code == 0, f"{path} is missing or writable by the agent"


async def test_the_image_works_in_the_bind_mount_target(env: DockerEnvironment) -> None:
    assert str(env.workspace_root) == "/work"
    assert (await env.exec(["pwd"])).stdout.strip() == "/work"


def test_a_task_image_inherits_the_bash_shell(tmp_path: Path) -> None:
    """A task Dockerfile's `RUN set -euo pipefail` builds, because the framework image's `SHELL` is bash."""
    docker = shutil.which("docker")
    assert docker is not None
    (tmp_path / "Dockerfile").write_text(f"FROM {FRAMEWORK_IMAGE}\nRUN set -euo pipefail && true\n", encoding="utf-8")
    tag = f"coder-eval-contract-bash:{secrets.token_hex(4)}"
    try:
        built = _docker(docker, "build", "-q", "-t", tag, str(tmp_path))
        assert built.returncode == 0, built.stderr
        shell = _docker(docker, "image", "inspect", "-f", "{{json .Config.Shell}}", tag)
        assert json.loads(shell.stdout) == ["/bin/bash", "-c"]
    finally:
        _docker(docker, "rmi", "-f", tag)


async def test_an_image_declares_its_image_versions(tmp_path: Path) -> None:
    """The documented manifest line (a literal version for the documented `$(cat ...)`), read through a
    real container and `ImageVersionsStep`."""
    docker = shutil.which("docker")
    assert docker is not None
    write = (
        "RUN mkdir -p /etc/coder-eval && python3 -c 'import json, sys; "
        + 'json.dump({"flow-sdk": sys.argv[1]}, open("/etc/coder-eval/image-versions.json", "w"))\' "6.87.1"'
    )
    (tmp_path / "Dockerfile").write_text(f"FROM {FRAMEWORK_IMAGE}\n{write}\n", encoding="utf-8")
    tag = f"coder-eval-contract-versions:{secrets.token_hex(4)}"
    try:
        built = _docker(docker, "build", "-q", "-t", tag, str(tmp_path))
        assert built.returncode == 0, built.stderr
        spec = EnvSpec(
            workspace=tmp_path / "workspace",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(driver="docker", docker=DockerDriverConfig(image=tag)),
            task_id="contract/image-versions",
            capture_ignore=frozenset(),
            environ={},
        )
        environment = DockerEnvironment(spec)
        await environment.start()
        try:
            build = WorkspaceBuild(
                root=environment.workspace_root, scratch=environment.scratch_root, ignore=effective_ignore_patterns()
            )
            await ImageVersionsStep().apply(environment, build)
        finally:
            await environment.stop()
        assert build.image_versions == {"flow-sdk": "6.87.1"}
    finally:
        _docker(docker, "rmi", "-f", tag)


def _docker(docker: str, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [docker, *argv], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=600
    )

"""A real Harbor trial per scenario: ``coder-eval export``, the wheels, ``harbor run`` with ``CoderEvalAgent``.

Each scenario asserts the reward is
``1.0``, that the agent phase left an ATIF ``trajectory.json`` and an ``execution.json``, and that
the verifier left ``plan.json`` and ``grades.jsonl`` with one passed criterion result per task
criterion. ``agentless`` needs docker only (the
``none`` harness makes no model call); the other five need a credential and run on Haiku, and
``llm_judge`` needs an API key for its judge. ``trajectory_criteria`` proves that the verifier
grades the agent phase's trajectory (ADR 0016). The wheels are built once per
session. Everything Harbor writes stays under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.e2e.harbor.scenarios import REPO, SCENARIOS, Scenario


LIVE_GROUP = "harbor"
"""The live CI group (tests/live/gates.py); harbor-e2e.yml runs it."""
AGENT = "coder_eval_harbor.agent:CoderEvalAgent"
BASE_IMAGE = "coder-eval-agent:latest"
BYOD_IMAGE = "byod-custom-image:0.1.0"
BUILD_TIMEOUT = 900
TRIAL_TIMEOUT = 1800
VENV_BIN = Path(sys.executable).parent


def run(argv: list[str], *, timeout: int, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def venv_tool(name: str) -> str:
    """This venv's ``coder-eval`` or ``harbor``, never another install on PATH."""
    path = VENV_BIN / name
    if not path.is_file():
        pytest.skip(f"{path} is absent: uv sync --extra harbor installs it")
    return str(path)


def host_tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        pytest.skip(f"`{name}` is not on PATH")
    return found


def require_docker(image: str) -> str:
    docker = host_tool("docker")
    if run([docker, "info"], timeout=60).returncode != 0:
        pytest.skip("docker is not running")
    if not run([docker, "image", "ls", "--quiet", image], timeout=60).stdout.strip():
        pytest.skip(f"{image} is absent: run `make docker-image`")
    return docker


def ensure_byod_image(docker: str) -> None:
    if run([docker, "image", "ls", "--quiet", BYOD_IMAGE], timeout=60).stdout.strip():
        return
    built = run([docker, "build", "-t", BYOD_IMAGE, "templates/byod_smoke_test/"], timeout=BUILD_TIMEOUT)
    assert built.returncode == 0, built.stderr[-2000:]


@pytest.fixture(scope="module")
def wheels(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The workspace wheels, built once for every scenario of the session."""
    out = tmp_path_factory.mktemp("wheels")
    built = run([host_tool("uv"), "build", "--all-packages", "--wheel", "-o", str(out)], timeout=BUILD_TIMEOUT)
    assert built.returncode == 0, built.stderr[-2000:]
    return out


def round_trip(scenario: Scenario, wheels: Path, tmp_path: Path) -> Path:
    """Export, copy the wheels into the export, run one Harbor trial, and answer its trial directory."""
    export = tmp_path / "export"
    exported = run([venv_tool("coder-eval"), "export", str(scenario.task_file), "-o", str(export)], timeout=300)
    assert exported.returncode == 0, exported.stderr
    shutil.copytree(wheels, export / "environment" / "coder-eval-wheels", dirs_exist_ok=True)
    jobs = tmp_path / "jobs"
    trial = run(
        [venv_tool("harbor"), "run", "-p", str(export), "-a", AGENT, "--jobs-dir", str(jobs), "-n", "1", "-y"],
        timeout=TRIAL_TIMEOUT,
    )
    assert trial.returncode == 0, trial.stdout[-2000:] + trial.stderr[-2000:]
    (trial_dir,) = [directory for directory in jobs.glob("*/*/") if (directory / "verifier").is_dir()]
    return trial_dir


def assert_trial(scenario: Scenario, trial_dir: Path) -> None:
    """The reward, the agent's records, and one passed criterion result per task criterion.

    A reward other than 1.0 names each criterion's description, verdict and score.
    """
    grades = list((trial_dir / "verifier").glob("**/grades.jsonl"))
    criteria = [
        criterion
        for path in grades
        for criterion in json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["criteria"]
    ]
    breakdown = [(criterion["description"], criterion["passed"], criterion["score"]) for criterion in criteria]
    reward_file = trial_dir / "verifier" / "reward.json"
    reward = json.loads(reward_file.read_text(encoding="utf-8")) if reward_file.is_file() else None
    assert reward == {"reward": 1.0}, breakdown or f"the verifier wrote {len(grades)} grades.jsonl files"
    assert len(grades) == 1, grades
    trajectory = json.loads((trial_dir / "agent" / "trajectory.json").read_text(encoding="utf-8"))
    assert str(trajectory["schema_version"]).startswith("ATIF-v1.")
    assert list((trial_dir / "agent").glob("**/execution.json")), "the agent phase left no execution record"
    assert (trial_dir / "verifier" / "plan.json").is_file()
    expected = len(yaml.safe_load(scenario.task_file.read_text(encoding="utf-8"))["success_criteria"])
    assert len(criteria) == expected
    assert all(criterion["passed"] for criterion in criteria), criteria


def scenario(name: str) -> Scenario:
    return next(candidate for candidate in SCENARIOS if candidate.name == name)


@pytest.mark.docker
def test_agentless_round_trip(wheels: Path, tmp_path: Path) -> None:
    require_docker(BASE_IMAGE)
    assert_trial(scenario("agentless"), round_trip(scenario("agentless"), wheels, tmp_path))


LIVE = [candidate for candidate in SCENARIOS if candidate.credentials]


@pytest.mark.docker
@pytest.mark.live
@pytest.mark.parametrize("live", LIVE, ids=[candidate.name for candidate in LIVE])
def test_live_round_trip(live: Scenario, wheels: Path, tmp_path: Path) -> None:
    docker = require_docker(BASE_IMAGE)
    if not any(os.environ.get(name) for name in live.credentials):
        pytest.skip(f"{live.name} needs one of {', '.join(live.credentials)} in the environment")
    if live.name == "docker_custom_image":
        ensure_byod_image(docker)
    assert_trial(live, round_trip(live, wheels, tmp_path))

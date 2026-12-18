"""The exported ``tests/test.sh``, run under a real ``/bin/sh`` with a stub ``coder-eval``.

The docker ``agentless`` round trip always writes ``trajectory.json``, so this is the only run of
the branch without one. The script's one trajectory path is pointed into a directory whose name
holds a space, and the stub records one argument per line, so a lost quote splits an argument.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from coder_eval.pipeline.compile import compile_tasks
from coder_eval.reports.harbor.packager import render_export
from coder_eval.schema.settings import Settings
from tests.unit.reports.harbor.conftest import export_options
from tests.unit.reports.harbor.test_export_golden import SOURCE_TASK


pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="the exported test.sh runs under a POSIX /bin/sh, as in its container; Windows has none"
)

AGENT_TRAJECTORY = "/logs/agent/trajectory.json"
END = "--end-of-call--"
STUB = f'#!/bin/sh\nprintf \'%s\\n\' "$@" {END} >> "$CALLS"\n[ "$1" = evaluate ] && exit "$EVALUATE_EXIT"\nexit 0\n'


def run_test_sh(tmp_path: Path, *, trajectory: bool = False, evaluate_exit: int = 0) -> list[list[str]]:
    """Render, repoint, run; answer the stub's calls, each as its argument list."""
    workdir = tmp_path / "work dir"
    workdir.mkdir()
    if trajectory:
        (workdir / "trajectory.json").touch()
    plan = compile_tasks(
        [SOURCE_TASK],
        experiment=None,
        options=export_options(),
        settings=Settings(runs_dir=tmp_path / "runs"),
    )
    text = render_export(plan.tasks[0], version="1.0.0", environ={}).files[PurePosixPath("tests/test.sh")]
    assert text.count(AGENT_TRAJECTORY) == 1
    script = workdir / "test.sh"
    script.write_text(text.replace(AGENT_TRAJECTORY, shlex.quote(str(workdir / "trajectory.json"))), encoding="utf-8")
    stub = tmp_path / "bin" / "coder-eval"
    stub.parent.mkdir()
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    calls = tmp_path / "calls.txt"
    subprocess.run(
        ["/bin/sh", str(script)],
        cwd=workdir,
        env={"PATH": f"{stub.parent}:/usr/bin:/bin", "CALLS": str(calls), "EVALUATE_EXIT": str(evaluate_exit)},
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=60,
    )
    return [call.strip("\n").split("\n") for call in calls.read_text(encoding="utf-8").split(f"{END}\n") if call]


def evaluate_call(workdir: Path) -> list[str]:
    return ["evaluate", "/tests/task.yaml", str(workdir.resolve()), "--in-place", "--run-dir", "/logs/verifier"]


REWARD_CALL = ["harbor", "reward", "/logs/verifier", "--out", "/logs/verifier/reward.json"]


def test_without_a_trajectory_evaluate_gets_no_trajectory_flags(tmp_path: Path) -> None:
    evaluate, reward = run_test_sh(tmp_path)
    assert evaluate == evaluate_call(tmp_path / "work dir")
    assert reward == REWARD_CALL


def test_with_a_trajectory_evaluate_gets_it(tmp_path: Path) -> None:
    workdir = tmp_path / "work dir"
    evaluate, reward = run_test_sh(tmp_path, trajectory=True)
    assert evaluate == [
        *evaluate_call(workdir),
        "--format",
        "harbor",
        "--trajectory",
        str(workdir / "trajectory.json"),
    ]
    assert reward == REWARD_CALL


def test_a_failing_evaluate_still_reaches_the_reward_writer(tmp_path: Path) -> None:
    evaluate, reward = run_test_sh(tmp_path, evaluate_exit=1)
    assert evaluate == evaluate_call(tmp_path / "work dir")
    assert reward == REWARD_CALL

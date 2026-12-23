"""The docker corpus under the default uid and under root.

Every `driver: docker` task file of `tasks/` (but `tasks/adversarial/`, which
`test_adversarial_live.py` covers) runs twice with the same CLI, once as
authored (uid 1000, the default, docs/adr/0010) and once with ``--set
sandbox.docker.user=root``. Model text, counts and timing vary between two live runs and are not
compared. What is compared, per replicate: each run ran as its user; the uid run shows no
permission failure the root run did not; both ended in the same outcome class; and, allowing
model variance, both can reach the same status.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import STREAM_JSONL, TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.sandbox import DockerDriverConfig
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus, status
from tests.contract.env.conftest import docker_is_usable
from tests.corpus import own_task_files
from tests.live.boundary.cli_run import harness_kind, replicates, run, run_arguments
from tests.live.gates import skip_unmet
from tests.live.harness.conftest import LIVE_KINDS, REPO, credential_present, live_model


pytestmark = [pytest.mark.live, pytest.mark.docker]

CORPUS = REPO / "tasks"
COVERED_ELSEWHERE = (CORPUS / "adversarial", CORPUS / "byod_smoke_test.yaml")
"""`test_adversarial_live.py` runs the adversarial tasks; `make test-smoke` builds the BYOD image and runs its task."""
UID = str(DockerDriverConfig().user)
PERMISSION_FAILURES = ("Permission denied", "EACCES", "Operation not permitted")
FAILED_OUTCOMES = frozenset({Outcome.BUILD_FAILED, Outcome.CRASHED})
"""An outcome class the two users must share: the environment or the harness gave up."""
CORPUS_RUN_TIMEOUT_SECONDS = 3600
"""One corpus task, a SkillsBench image build included; the adversarial tasks' 900 s is too short."""
NEEDS_ROOT_AT_AGENT_TIME: dict[str, str] = {
    "samples/skillsbench/court-form-filling/court-form-filling.yaml": (
        "the agent pip-installs into the image's root-owned /opt/codex venv (docs/adr/0010)"
    ),
}
"""Corpus tasks whose image needs root at agent time: their uid-only permission failure is the
known cost of the default, not a regression, so only that check is waived for them."""
STATUS_VARIES: dict[str, str] = {
    "samples/skillsbench/dialogue-parser/dialogue-parser.yaml": (
        "Haiku scores 0.17 to 0.83 against a 0.90 threshold in either user's runs: three runs of one"
        " user all passed while three of the other all failed, once in each direction"
    ),
}
"""Corpus tasks whose status the model decides, not the user: only the status comparison is waived
for them; the outcome class and the permission checks still run."""
VARIANCE_RERUNS = 2
"""Runs more per user when the statuses differ: Haiku passes a hard task one run in three."""


def _docker_tasks() -> list[Path]:
    return sorted(
        path
        for path in own_task_files()
        if not any(path.is_relative_to(covered) for covered in COVERED_ELSEWHERE)
        and "driver: docker" in path.read_text(encoding="utf-8")
    )


def _statuses(runs: Mapping[str, Replicate]) -> dict[str, FinalStatus]:
    found: dict[str, FinalStatus] = {}
    for key, replicate in runs.items():
        assert replicate.execution is not None, f"{key} stored no execution record"
        found[key] = status(replicate.execution, replicate.grades)
    return found


def _permission_failures(run_dir: Path, runs: Mapping[str, Replicate]) -> dict[str, set[str]]:
    """Per replicate, the permission-failure texts its stream and trajectory hold: stderr, tool
    results, and the observations of a harness that drains its binary's stderr itself."""
    store = RunStore(run_dir, redactor=Redactor())
    found: dict[str, set[str]] = {}
    for key, replicate in runs.items():
        directory = store.replicate_dir(replicate.task_plan.key)
        paths = (directory / STREAM_JSONL, directory / TRAJECTORY_JSON)
        texts = [path.read_text(encoding="utf-8") for path in paths if path.exists()]
        text = "\n".join(texts)
        found[key] = {needle for needle in PERMISSION_FAILURES if needle in text}
    return found


def _run(task: Path, kind: str, model: str, run_dir: Path, *extra: str) -> dict[str, Replicate]:
    run(run_arguments(task, kind, model, run_dir, *extra), timeout_seconds=CORPUS_RUN_TIMEOUT_SECONDS)
    return replicates(run_dir)


def _as_user(runs: Mapping[str, Replicate], user: str) -> Mapping[str, Replicate]:
    for key, replicate in runs.items():
        assert replicate.execution is not None
        assert replicate.execution.environment.user == user, f"{key} did not run as {user}"
    return runs


def _runnable(task: Path) -> tuple[str, str]:
    """The task's kind and its live model, or a skip naming what this host lacks."""
    if (why := docker_is_usable()) is not None:
        skip_unmet(why)
    kind = harness_kind(task, settings=Settings(), environ=dict(os.environ))
    if kind is None or kind not in LIVE_KINDS:
        pytest.skip(f"{task.name} plans no live kind ({kind})")
    if not credential_present(LIVE_KINDS[kind].credentials):
        skip_unmet(f"no credential for {kind}")
    model = live_model(LIVE_KINDS[kind])
    if model is None:
        skip_unmet(f"{LIVE_KINDS[kind].model.variable} names no model")
    return kind, model


def _outcome(replicate: Replicate) -> Outcome:
    assert replicate.execution is not None
    return replicate.execution.outcome


@pytest.mark.parametrize("task", _docker_tasks(), ids=lambda path: path.relative_to(CORPUS).as_posix())
def test_the_default_uid_runs_the_corpus_as_root_does(task: Path, tmp_path: Path) -> None:
    kind, model = _runnable(task)
    as_root = ("--set", "sandbox.docker.user=root")
    root = _as_user(_run(task, kind, model, tmp_path / "root", *as_root), "root")
    uid = _as_user(_run(task, kind, model, tmp_path / "uid"), UID)
    assert root.keys() == uid.keys()
    for key in uid:
        classes = (_outcome(root[key]) in FAILED_OUTCOMES, _outcome(uid[key]) in FAILED_OUTCOMES)
        assert classes[0] == classes[1], f"{key}: root {_outcome(root[key])}, uid {_outcome(uid[key])}"

    root_denied = _permission_failures(tmp_path / "root", root)
    uid_denied = _permission_failures(tmp_path / "uid", uid)
    for key in uid:
        known = NEEDS_ROOT_AT_AGENT_TIME.get(task.relative_to(CORPUS).as_posix())
        only_uid = uid_denied[key] - root_denied[key]
        assert known is not None or not only_uid, f"{key}: only the uid run hit {only_uid}"
    if task.relative_to(CORPUS).as_posix() in STATUS_VARIES:
        return

    root_statuses = {key: {value} for key, value in _statuses(root).items()}
    uid_statuses = {key: {value} for key, value in _statuses(uid).items()}
    for rerun in range(VARIANCE_RERUNS if root_statuses != uid_statuses else 0):
        for key, value in _statuses(
            _as_user(_run(task, kind, model, tmp_path / f"root-{rerun}", *as_root), "root")
        ).items():
            root_statuses[key].add(value)
        for key, value in _statuses(_as_user(_run(task, kind, model, tmp_path / f"uid-{rerun}"), UID)).items():
            uid_statuses[key].add(value)
    for key in uid:
        assert root_statuses[key] & uid_statuses[key], f"{key}: root {root_statuses[key]}, uid {uid_statuses[key]}"

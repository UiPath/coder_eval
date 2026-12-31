"""A migrated 0.12.7 run re-grades with ``evaluate`` and reproduces what the old CLI graded.

Four real replicates of the v2 parity pass: A (file criteria), B (a dataset row whose
``run_command`` carries ``read_only``), C (three LiteLLM judges, one reading a workspace file) and
D (a simulated dialog with 0.12.7's post-grade stop record, on a Bedrock judge). The gate
compares every key of each deterministic criterion's projected entry with the old record's, the
route the judge factory receives, the model the judge is asked for, and the dialog and agent-output
blocks of the judge's user message.

It misses a real judge's verdict and a LiteLLM parameter the gateway rejects (the judge is canned),
and B's ``run_command`` (its ``$REFERENCE_DIR`` script is not in the fixture). The one edit to the
copied records: ``task_config.source_file`` is ``null``, so no host task directory is read.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.judge import LLMExecutor
from coder_eval.grading.registry import checkers
from coder_eval.kernel.fence import AGENT_OUTPUT_INFO, AGENT_REPLY_INFO, fenced
from coder_eval.kernel.llm.transport import ToolCallReply, ToolSpec
from coder_eval.kernel.ports import CompletionResult
from coder_eval.pipeline.evaluate import RecordedTrust, grade_stored
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.recorded_gate import recorded_commands
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.reports.publish import publish
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL
from coder_eval.schema.inputs.routing import BedrockRoute, LiteLLMRoute
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.settings import Settings


FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "migrate" / "2026-03-11_06-36-00"
A = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0)
B = ReplicateKey(variant_id="default", task_id="skill-flow-ixp-routing/forms-classify", replicate=0)
C = ReplicateKey(variant_id="default", task_id="skill-insights-smoke-alert-interpretation", replicate=0)
D = ReplicateKey(variant_id="default", task_id="python-echo-simulated-judged", replicate=2)
DETERMINISTIC = frozenset({"file_exists", "file_contains", "json_check", "command_executed"})
"""The types re-graded here with an old answer to equal: ``llm_judge`` is canned, and
``skill_triggered`` over a migrated record differs by design."""


class RecordingJudge:
    """A judge transport that answers a canned verdict and records the route, model and message."""

    def __init__(self) -> None:
        self.routes: list[Any] = []
        self.calls: list[tuple[str, str]] = []

    def factory(self, route: Any, settings: Settings) -> RecordingJudge:
        self.routes.append(route)
        return self

    async def verdict(
        self, *, model: str, system: str, user: str, temperature: float | None, max_tokens: int, tool: ToolSpec
    ) -> ToolCallReply:
        self.calls.append((model, user))
        return ToolCallReply(
            arguments={"score": 1.0, "rationale": "canned", "findings": ["gate"]}, error=None, usage=None, model=model
        )

    async def complete(self, **_: Any) -> CompletionResult:
        return CompletionResult(text="canned")


def _old(key: ReplicateKey) -> dict[str, Any]:
    directory = FIXTURE / key.variant_id / key.task_id / f"{key.replicate:02d}"
    return json.loads((directory / "task.json").read_text(encoding="utf-8"))


@pytest.fixture
def migrated(tmp_path: Path) -> RunStore:
    migrate_run(FIXTURE, tmp_path / "migrated", redactor=Redactor())
    return RunStore(tmp_path / "migrated", redactor=Redactor())


@pytest.fixture
def judge(monkeypatch: pytest.MonkeyPatch) -> RecordingJudge:
    recording = RecordingJudge()
    monkeypatch.setattr(
        "coder_eval.pipeline.grade.checkers",
        lambda: {**checkers(), "llm_judge": LLMExecutor(transport_factory=recording.factory)},
    )
    return recording


async def _regrade(
    store: RunStore, key: ReplicateKey, tmp_path: Path, *, before: tuple[str, ...] = ("migrate",)
) -> dict[str, Any]:
    """The projection of ``key`` after an ``evaluate``. ``before`` is the triggers of its grades until then."""
    await grade_stored(
        Session.from_environ({}, settings=Settings(runs_dir=tmp_path / "runs"), host_home=tmp_path / "home"),
        store,
        key,
        environ={},
        trigger="evaluate",
        allow_host_grading=True,
        trust=RecordedTrust(True),
    )
    replicate = store.load(key)
    assert [grade.grader.trigger for grade in replicate.grades] == [*before, "evaluate"]
    return task_json_view(replicate)


def _comparable(entry: dict[str, Any], roots: list[str]) -> dict[str, Any]:
    text = json.dumps(entry)
    for root in roots:
        text = text.replace(root, "<workspace>")
    return json.loads(text)


def test_no_replicate_is_quarantined(migrated: RunStore) -> None:
    rows = migrated.reindex().rows
    assert len(rows) == 4
    assert [row.quarantine for row in rows] == [None] * 4


def test_the_dataset_rows_run_command_keeps_read_only(migrated: RunStore) -> None:
    task = migrated.load(B).task_plan.task
    assert task is not None
    commands = [criterion.model_dump() for criterion in task.success_criteria if criterion.type == "run_command"]
    assert commands
    assert [command["read_only"] for command in commands] == [False] * len(commands)


@pytest.mark.parametrize(
    ("key", "files"), [(A, ["proof.txt"]), (C, ["alert-notes.md", "metrics.json"])], ids=["A", "C"]
)
def test_the_workspace_is_the_old_sandbox(migrated: RunStore, key: ReplicateKey, files: list[str]) -> None:
    assert [name for name in files if not (migrated.artifacts_dir(key) / name).is_file()] == []


@pytest.mark.parametrize("key", [A, C], ids=["A", "C"])
async def test_a_regrade_reproduces_the_deterministic_criteria(
    migrated: RunStore, judge: RecordingJudge, key: ReplicateKey, tmp_path: Path
) -> None:
    old = _old(key)
    view = await _regrade(migrated, key, tmp_path)
    roots = [str(migrated.artifacts_dir(key)), old["sandbox_path"]]
    pairs = [
        (index, _comparable(before, roots), _comparable(after, roots))
        for index, (before, after) in enumerate(
            zip(old["success_criteria_results"], view["success_criteria_results"], strict=True)
        )
        if before["criterion_type"] in DETERMINISTIC
    ]
    assert pairs
    assert [(index, after) for index, _, after in pairs] == [(index, before) for index, before, _ in pairs]


@pytest.mark.parametrize(
    ("old_status", "status", "score"),
    [("ERROR", "ERROR", 0.0), ("FAILURE", "SUCCESS", 1.0)],
    ids=["a crash", "an interrupted replicate"],
)
async def test_a_replicate_that_migrated_with_no_grade_gets_its_first_one(
    tmp_path: Path, old_status: str, status: str, score: float
) -> None:
    run = tmp_path / "old"
    shutil.copytree(FIXTURE / "default" / A.task_id, run / "default" / A.task_id)
    ungraded = {"final_status": old_status, "weighted_score": None, "success_criteria_results": []}
    task_json = run / "default" / A.task_id / "00" / "task.json"
    task_json.write_text(json.dumps(_old(A) | ungraded), encoding="utf-8")
    store = migrate_run(run, tmp_path / "migrated", redactor=Redactor()).store

    view = await _regrade(store, A, tmp_path, before=())

    assert (view["final_status"], view["weighted_score"]) == (status, score)
    (row,) = store.reindex().rows
    assert (row.status, row.has_grade) == (status, True)


def test_the_gate_names_the_model_the_judge_calls_and_its_recorded_route(migrated: RunStore, tmp_path: Path) -> None:
    lines = recorded_commands(migrated.load(C).task_plan, workspace=migrated.artifacts_dir(C), trusted_root=tmp_path)
    recorded = _old(C)["task_config"]["resolved"]["checker_context"]["api_route"]
    judges = [line for line in lines if line.startswith("<llm_judge:")]
    assert len(judges) == 3
    for line in judges:
        assert f"sends artifacts to {recorded['model']} on your credentials" in line
        assert all(name in line for name in [*recorded["params"], *recorded["env_params"].values()])
    assert not any(DEFAULT_JUDGE_MODEL in line for line in lines)


async def test_a_litellm_judge_keeps_its_route(migrated: RunStore, judge: RecordingJudge, tmp_path: Path) -> None:
    recorded = dict(_old(C)["task_config"]["resolved"]["checker_context"]["api_route"])
    recorded.pop("route")
    expected = LiteLLMRoute.model_validate({"kind": "litellm", **recorded})

    await _regrade(migrated, C, tmp_path)

    assert judge.routes == [expected] * 3
    assert [model for model, _ in judge.calls] == [recorded["model"]] * 3
    notes = (migrated.artifacts_dir(C) / "alert-notes.md").read_bytes().decode("utf-8")
    assert any(notes.strip() in user for _, user in judge.calls)


async def test_a_dialog_judge_reads_one_pair_per_answered_turn(
    migrated: RunStore, judge: RecordingJudge, tmp_path: Path
) -> None:
    old = _old(D)
    answered = [
        turn for turn in old["iterations"] if any(message["role"] == "assistant" for message in turn["messages"])
    ]

    await _regrade(migrated, D, tmp_path)

    assert len(judge.calls) == 1
    user = judge.calls[0][1]
    assert user.count("] USER:") == len(answered) == 2
    for index, turn in enumerate(answered, 1):
        reply = fenced(turn["result_summary"]["result"], info=AGENT_REPLY_INFO)
        assert f"[Turn {index}] USER:\n{turn['user_input']}\n[Turn {index}] AGENT:\n{reply}" in user
    assert fenced(answered[-1]["result_summary"]["result"], info=AGENT_OUTPUT_INFO) in user
    assert judge.routes == [BedrockRoute(region=old["environment_info"]["aws_region"])]


def test_a_migrated_dataset_row_keeps_its_suite(tmp_path: Path) -> None:
    result = migrate_run(FIXTURE, tmp_path / "migrated", redactor=Redactor())
    tallies = result.index.tallies.by_variant_suite
    assert list(tallies) == ["default/skill-flow-ixp-routing"]
    suite = tallies["default/skill-flow-ixp-routing"].suite
    assert suite is not None
    assert suite.passed is False
    (row,) = [row for row in result.index.rows if row.key == B]
    assert row.suite_id == "skill-flow-ixp-routing"
    execution = result.store.load(B).execution
    assert execution is not None
    assert execution.identity.suite_id == "skill-flow-ixp-routing"
    publish(result.store, result.index)
    assert (tmp_path / "migrated" / "default" / "skill-flow-ixp-routing" / "suite.json").is_file()

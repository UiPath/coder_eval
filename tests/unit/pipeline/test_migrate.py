"""``migrate_run``: what it writes, what it copies, and what it does with a replicate it cannot read."""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.grading.suite import NO_MEASURED_ROW, gate_verdict
from coder_eval.pipeline.legacy.bridge import bridge_fields
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.reader import UNSET_LEGACY_KEYS, UnheldLegacyValueError
from coder_eval.pipeline.legacy.rollups import legacy_rollups
from coder_eval.pipeline.legacy.run import MigratedRun, migrate_run
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import (
    EXECUTION_JSON,
    EXPERIMENT_JSON,
    GRADES_JSONL,
    RUN_ID_FORMAT,
    RUN_JSON,
    TASK_LOG,
    TRAJECTORY_JSON,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.agent_config import kind_configs
from coder_eval.schema.records.common import ReplicateKey, Usage, score_value
from coder_eval.schema.records.grade import JudgeDetail


FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"
SMOKE_RUN = FIXTURE_RUNS / "2026-02-27_20-16-41"
JUDGE_RUN = FIXTURE_RUNS / "2026-02-22_04-18-06"
JUDGE_TASK = "skill-troubleshooting-rpa-selector-healing-disabled"


def _copy_run(source: Path, destination: Path, *tasks: str) -> Path:
    """A working copy of one run, narrowed to the replicates whose directories exist."""
    destination.mkdir(parents=True)
    shutil.copyfile(source / "run.json", destination / "run.json")
    for task in tasks:
        shutil.copytree(source / "default" / task, destination / "default" / task)
    return destination


def test_a_migrated_replicate_holds_the_three_records(tmp_path: Path) -> None:
    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    directory = tmp_path / "out" / "default" / "agentless_smoke_test" / "00"
    assert (directory / EXECUTION_JSON).is_file()
    assert (directory / TRAJECTORY_JSON).is_file()
    assert (directory / GRADES_JSONL).is_file()


def test_a_migrated_run_writes_the_plan_and_the_index(tmp_path: Path) -> None:
    index = migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor()).index
    assert (tmp_path / "out" / "plan.json").is_file()
    assert (tmp_path / "out" / RUN_JSON).is_file()
    assert index.run_id == json.loads((SMOKE_RUN / "run.json").read_text(encoding="utf-8"))["run_id"]


def test_a_docker_replicate_migrates_with_its_container(tmp_path: Path) -> None:
    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    key = ReplicateKey(variant_id="default", task_id="record_cli_responses", replicate=0)
    execution = RunStore(tmp_path / "out", redactor=Redactor()).load(key).execution
    assert execution is not None
    assert (execution.environment.kind, execution.environment.isolation) == ("docker", "container")


def test_the_experiment_description_is_carried_to_the_plan(tmp_path: Path) -> None:
    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    plan = RunStore(tmp_path / "out", redactor=Redactor()).read_plan()
    old = json.loads((SMOKE_RUN / "experiment.json").read_text(encoding="utf-8"))
    assert plan.experiment_description == old["description"]


@pytest.mark.parametrize("experiment", [None, {"experiment_id": "x"}])
def test_no_experiment_description_is_none(experiment: dict[str, str] | None, tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    if experiment is not None:
        (run / "experiment.json").write_text(json.dumps(experiment), encoding="utf-8")
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert RunStore(tmp_path / "out", redactor=Redactor()).read_plan().experiment_description is None


def test_no_stream_file_is_invented(tmp_path: Path) -> None:
    """The old run has no raw stream, and the store never writes a file nobody produced."""
    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    assert list((tmp_path / "out").rglob("stream.jsonl")) == []


def test_the_logs_are_copied_to_the_store_paths(tmp_path: Path) -> None:
    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    key = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0)
    assert store.task_log_path(key).is_file()
    assert store.task_log_path(key).name == TASK_LOG


def test_a_judge_transcript_lands_under_the_grade_it_belongs_to(tmp_path: Path) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    key = ReplicateKey(variant_id="default", task_id=JUDGE_TASK, replicate=0)
    assert store.judge_transcript_path(key, 1, 1).is_file()


JUDGE_KEY = ReplicateKey(variant_id="default", task_id=JUDGE_TASK, replicate=0)


def _judge_files(store: RunStore, *, diagnostics: bool = False) -> list[str | None]:
    grades = store.load(JUDGE_KEY).grades
    results = [result for grade in grades for result in (grade.diagnostics if diagnostics else grade.criteria)]
    return [result.detail.transcript_file for result in results if isinstance(result.detail, JudgeDetail)]


def _edit_judge_record(run: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    path = run / "default" / JUDGE_TASK / "00" / "task.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    edit(record)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_a_migrated_judge_detail_names_the_copied_transcript(tmp_path: Path) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    expected = store.judge_transcript_path(JUDGE_KEY, 1, 1).relative_to(store.replicate_dir(JUDGE_KEY)).as_posix()
    assert _judge_files(store) == [expected]
    assert store.read_judge_transcript(JUDGE_KEY, expected) is not None


def test_a_diagnostic_judge_is_relinked_too(tmp_path: Path) -> None:
    """A judge that ran after a gate failed is a diagnostic; its link is renamed the same way."""
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)

    def to_diagnostics(record: dict[str, Any]) -> None:
        judges = [item for item in record["success_criteria_results"] if item.get("transcript_path")]
        record["post_failure_criteria_results"] = judges

    _edit_judge_record(run, to_diagnostics)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    assert _judge_files(store, diagnostics=True) == ["judge/1-1.yaml"]


@pytest.mark.parametrize("priced", [True, False])
def test_a_migrated_judge_keeps_its_spend(tmp_path: Path, priced: bool) -> None:
    """Tokens that 0.12 did not price leave the row's cost a floor."""
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)

    def spend(record: dict[str, Any]) -> None:
        price = {"total_cost_usd": 0.25} if priced else {}
        for item in record["success_criteria_results"]:
            if item.get("transcript_path"):
                item["token_usage"] = {"uncached_input_tokens": 10, "output_tokens": 20, **price}

    _edit_judge_record(run, spend)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    (grade,) = store.load(JUDGE_KEY).grades
    (judged,) = [item for item in grade.criteria if isinstance(item.detail, JudgeDetail)]
    assert judged.usage is not None
    assert (judged.usage.uncached_input, judged.usage.output) == (10, 20)
    row = store.row(JUDGE_KEY)
    assert row.judge_cost_usd == (0.25 if priced else None)
    assert row.cost_complete is priced


JUDGE_FILE = "judge/1-1.yaml"


def _edit_transcript(run: Path, edit: Callable[[dict[str, Any]], None]) -> str:
    """Edit the old ``judge-1.yaml`` of the judge replicate; answer with the text it now holds."""
    path = run / "default" / JUDGE_TASK / "00" / "judge-1.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(document)
    text = yaml.safe_dump(document, sort_keys=False)
    path.write_text(text, encoding="utf-8")
    return text


def test_an_old_agent_judge_transcript_reads_back_with_its_tokens(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    old_usage = {
        "uncached_input_tokens": 10,
        "output_tokens": 20,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 40,
        "total_cost_usd": 0.01,
        "input_tokens": 80,
    }
    _edit_transcript(run, lambda document: document.update(token_usage=old_usage))
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
        transcript = RunStore(tmp_path / "out", redactor=Redactor()).read_judge_transcript(JUDGE_KEY, JUDGE_FILE)
    assert transcript is not None
    assert transcript.token_usage == Usage(uncached_input=10, output=20, cache_creation=30, cache_read=40)
    assert "does not read as one" not in caplog.text


@pytest.mark.parametrize(("field", "value"), [("tool_calls", 5), ("token_usage", 5), ("token_usage", ["x"])])
def test_a_transcript_that_does_not_read_as_one_is_copied_as_it_is(
    field: str, value: object, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    text = _edit_transcript(run, lambda document: document.update({field: value}))
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    assert store.judge_transcript_path(JUDGE_KEY, 1, 1).read_text(encoding="utf-8") == text
    assert [r.getMessage() for r in caplog.records if "judge-1.yaml" in r.getMessage()] != []


def _with_aliased_tool_call(text: str) -> str:
    return text.replace("tool_calls: []", "tool_calls:\n- tool_name: &name Read\n  detail: *name")


@pytest.mark.parametrize(
    "text",
    [
        lambda _: "{ not yaml",
        lambda _: "- a list\n",
        lambda _: "x: " + "[" * 2000 + "]" * 2000,
        _with_aliased_tool_call,
        lambda text: text.replace("tool_calls: []", "tool_calls: []\nraw: \x01"),
    ],
    ids=["invalid-yaml", "not-a-mapping", "deeply-nested", "an-alias", "a-control-character"],
)
def test_an_old_file_that_does_not_parse_as_a_transcript_is_copied_as_it_is(
    text: Callable[[str], str], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    path = run / "default" / JUDGE_TASK / "00" / "judge-1.yaml"
    raw = text(path.read_text(encoding="utf-8"))
    path.write_text(raw, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    assert store.judge_transcript_path(JUDGE_KEY, 1, 1).read_text(encoding="utf-8") == raw
    assert [r.getMessage() for r in caplog.records if "judge-1.yaml" in r.getMessage()] != []


def test_a_symlinked_transcript_is_copied_as_a_link_and_not_read(tmp_path: Path) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    outside = tmp_path / "outside.yaml"
    outside.write_text("judge_prompt: a host file\n", encoding="utf-8")
    old = run / "default" / JUDGE_TASK / "00" / "judge-1.yaml"
    old.unlink()
    old.symlink_to(outside)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    copied = RunStore(tmp_path / "out", redactor=Redactor()).judge_transcript_path(JUDGE_KEY, 1, 1)
    assert copied.is_symlink()
    assert copied.readlink().samefile(outside)


def test_a_secret_in_an_old_transcript_is_redacted_on_migrate(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    secret = "migrated" + "-token-9"
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    _edit_transcript(run, lambda document: document.update(judge_prompt=f"the key is {secret}"))
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor(frozenset({secret})))
    assert "copied as it is" not in caplog.text
    store = RunStore(tmp_path / "out", redactor=Redactor())
    transcript = store.read_judge_transcript(JUDGE_KEY, JUDGE_FILE)
    assert transcript is not None
    assert transcript.judge_prompt == f"the key is {REDACTED}"


@pytest.mark.parametrize(
    "prompt",
    [lambda secret: f"x\ufeff{secret}", lambda secret: f'"x\\\n  {secret}"'],
    ids=["a-byte-order-mark", "a-line-continuation"],
)
def test_a_secret_the_store_yaml_would_reshape_is_redacted_on_migrate(
    prompt: Callable[[str], str], tmp_path: Path
) -> None:
    """The source text is redacted before it is parsed: the dump can escape or join what was at a word edge."""
    secret = "migrated" + "-token-9"
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    path = run / "default" / JUDGE_TASK / "00" / "judge-1.yaml"
    path.write_text(f"judge_prompt: {prompt(secret)}\n", encoding="utf-8")
    migrate_run(run, tmp_path / "out", redactor=Redactor(frozenset({secret})))
    store = RunStore(tmp_path / "out", redactor=Redactor())
    assert store.read_judge_transcript(JUDGE_KEY, JUDGE_FILE) is not None
    assert "token-9" not in store.judge_transcript_path(JUDGE_KEY, 1, 1).read_text(encoding="utf-8")


def test_a_directory_named_like_a_transcript_is_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    (run / "default" / JUDGE_TASK / "00" / "judge-2.yaml").mkdir()
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    assert not store.judge_transcript_path(JUDGE_KEY, 1, 2).exists()
    assert "judge-2.yaml" in caplog.text


def test_two_old_names_for_one_number_keep_the_first_in_sorted_order(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)
    (run / "default" / JUDGE_TASK / "00" / "judge-01.yaml").write_text("judge_prompt: the first\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    transcript = RunStore(tmp_path / "out", redactor=Redactor()).read_judge_transcript(JUDGE_KEY, JUDGE_FILE)
    assert transcript is not None
    assert transcript.judge_prompt == "the first"
    assert "judge-1.yaml" in caplog.text


def test_a_transcript_name_with_no_copied_file_is_kept(tmp_path: Path) -> None:
    run = _copy_run(JUDGE_RUN, tmp_path / "run", JUDGE_TASK)

    def rename(record: dict[str, Any]) -> None:
        for item in record["success_criteria_results"]:
            if item.get("transcript_path"):
                item["transcript_path"] = "judge-9.yaml"

    _edit_judge_record(run, rename)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert _judge_files(RunStore(tmp_path / "out", redactor=Redactor())) == ["judge-9.yaml"]


def test_two_directories_for_one_key_migrate_the_first(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    task = run / "default" / "agentless_smoke_test"
    shutil.copytree(task / "00", task / "0")
    (task / "00" / "task.json").write_text("{ not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        result = migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert [(row.task_id, row.quarantine) for row in result.index.rows] == [("agentless_smoke_test", None)]
    assert any("00 addresses the same replicate as" in record.getMessage() for record in caplog.records)
    assert result.shadowed == (task / "00",)


def test_a_torn_replicate_is_quarantined_and_the_run_continues(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    (run / "default" / "record_cli_responses" / "00" / "task.json").write_text("{ not json", encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    quarantined = [row for row in index.rows if row.quarantine is not None]
    assert [row.task_id for row in quarantined] == ["record_cli_responses"]
    assert len(index.rows) == 2
    assert (tmp_path / "out" / "default" / "agentless_smoke_test" / "00" / EXECUTION_JSON).is_file()


def test_a_route_name_that_is_not_a_string_is_quarantined(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    task_json = run / "default" / "record_cli_responses" / "00" / "task.json"
    record = json.loads(task_json.read_text(encoding="utf-8"))
    record["environment_info"]["api_routing"] = ["anthropic_direct"]
    task_json.write_text(json.dumps(record), encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    reasons = {row.task_id: row.quarantine for row in index.rows}
    assert reasons == {"agentless_smoke_test": None, "record_cli_responses": "task.json: TypeError"}


@pytest.mark.parametrize("weighted_score", [None, 1.0])
def test_a_criterion_result_that_is_not_an_object_is_quarantined(tmp_path: Path, weighted_score: float | None) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    task_json = run / "default" / "record_cli_responses" / "00" / "task.json"
    record = json.loads(task_json.read_text(encoding="utf-8"))
    record |= {"weighted_score": weighted_score, "success_criteria_results": ["not an object"]}
    task_json.write_text(json.dumps(record), encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    reasons = {row.task_id: row.quarantine for row in index.rows}
    assert reasons == {"agentless_smoke_test": None, "record_cli_responses": "task.json: AttributeError"}


def _set_resolved(task_json: Path, **blocks: dict[str, Any]) -> None:
    """Add ``blocks``' keys to the record's resolved ``agent`` and ``sandbox.docker``."""
    record = json.loads(task_json.read_text(encoding="utf-8"))
    resolved = record["task_config"]["resolved"]
    resolved["agent"].update(blocks.get("agent", {}))
    resolved["sandbox"]["docker"].update(blocks.get("docker", {}))
    task_json.write_text(json.dumps(record), encoding="utf-8")


def test_a_0_12_20_run_with_its_new_keys_at_their_defaults_migrates_every_row(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    for task_json in run.rglob("task.json"):
        kind = json.loads(task_json.read_text(encoding="utf-8"))["task_config"]["resolved"]["agent"]["type"]
        legacy = {key: value for key, value in kind_configs()[kind].legacy_unset_keys.items() if value is not ...}
        _set_resolved(task_json, agent=legacy, docker=UNSET_LEGACY_KEYS[("sandbox", "docker")])

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.quarantine for row in index.rows] == [None, None]
    assert all(entry.task is not None for entry in RunStore(tmp_path / "out", redactor=Redactor()).read_plan().tasks)


def test_a_0_12_row_that_sets_a_new_key_is_quarantined_by_its_name(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    _set_resolved(run / "default" / "record_cli_responses" / "00" / "task.json", agent={"context_window": 200000})

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    reasons = {row.task_id: row.quarantine for row in index.rows}
    assert reasons == {
        "agentless_smoke_test": None,
        "record_cli_responses": f"task.json: {UnheldLegacyValueError('agent.context_window')}",
    }
    assert (tmp_path / "out" / "default" / "agentless_smoke_test" / "00" / EXECUTION_JSON).is_file()


def test_a_0_12_row_whose_criterion_type_is_not_installed_is_quarantined_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    task_json = run / "default" / "record_cli_responses" / "00" / "task.json"
    record = json.loads(task_json.read_text(encoding="utf-8"))
    record["task_config"]["resolved"]["success_criteria"] = [{"type": "not_installed", "description": "d"}]
    task_json.write_text(json.dumps(record), encoding="utf-8")

    with caplog.at_level("WARNING"):
        index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert {row.task_id for row in index.rows if row.quarantine is not None} == {"record_cli_responses"}
    assert "unknown criterion type 'not_installed'" in caplog.text


def test_a_0_12_17_scripted_dialog_that_ran_its_script_stops_at_max_turns(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    task_json = run / "default" / "agentless_smoke_test" / "00" / "task.json"
    record = json.loads(task_json.read_text(encoding="utf-8"))
    record["simulation"] = {"n_trials": 1, "replicate_index": 0, "stop_reason": "script_exhausted", "total_turns": 2}
    task_json.write_text(json.dumps(record), encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.quarantine for row in index.rows] == [None]
    key = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0)
    dialog = RunStore(tmp_path / "out", redactor=Redactor()).load(key).execution.dialog
    assert dialog is not None
    assert dialog.stop_reason == "max_turns"


def test_a_torn_replicate_is_logged_with_its_traceback(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    (run / "default" / "agentless_smoke_test" / "00" / "task.json").write_text("{}", encoding="utf-8")

    with caplog.at_level("WARNING"):
        migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert any(record.exc_info is not None for record in caplog.records)


def test_a_quarantined_replicate_writes_no_records(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    (run / "default" / "agentless_smoke_test" / "00" / "task.json").write_text("{}", encoding="utf-8")
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert list((tmp_path / "out").rglob(EXECUTION_JSON)) == []


def test_migrating_into_the_same_directory_twice_is_refused(tmp_path: Path) -> None:
    from coder_eval.pipeline.run_layout import RunStoreError

    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    other = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    with pytest.raises(RunStoreError, match="already holds a different plan"):
        migrate_run(other, tmp_path / "out", redactor=Redactor())


@pytest.mark.parametrize(
    ("variant", "task"),
    [
        ("con", "agentless_smoke_test"),
        pytest.param(
            "default",
            "x.",
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Windows strips the trailing dot of a directory it makes, so no run holds it",
            ),
        ),
    ],
)
def test_a_run_with_an_unportable_directory_name_is_refused_before_anything_is_written(
    tmp_path: Path, variant: str, task: str
) -> None:
    """ADR 0004#ids-are-portable-names: the user renames the directory and migrates again."""
    from coder_eval.pipeline.run_layout import RunStoreError

    run = tmp_path / "run"
    shutil.copytree(SMOKE_RUN / "default" / "agentless_smoke_test" / "00", run / variant / task / "00")
    with pytest.raises(RunStoreError, match="not every host can hold as a directory; rename it"):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert not (tmp_path / "out").exists()


def test_a_run_without_a_run_json_still_migrates(tmp_path: Path) -> None:
    run = tmp_path / "2026-02-27_20-16-41"
    run.mkdir()
    shutil.copytree(SMOKE_RUN / "default" / "agentless_smoke_test", run / "default" / "agentless_smoke_test")
    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index
    assert index.run_id == "2026-02-27_20-16-41"
    assert len(index.rows) == 1


def test_a_sidecar_is_not_mistaken_for_a_replicate(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    directory = run / "default" / "agentless_smoke_test" / "00"
    shutil.copyfile(directory / "task.json", directory / "task.json.graded")
    assert len(migrate_run(run, tmp_path / "out", redactor=Redactor()).index.rows) == 1


def test_the_projection_survives_a_write_then_read_cycle(tmp_path: Path) -> None:
    """The other projection cases read records held in memory; this one reads them back off disk,
    so it also covers what the store's own serialisation does to them. The store rounds
    durations to the microsecond (arch#values-records)."""
    from coder_eval.pipeline.legacy.compat import task_json_view
    from coder_eval.pipeline.legacy.reader import normalise_legacy
    from tests.contract.schema.legacy_compare import compare, new_keys

    run = FIXTURE_RUNS / "timing-cc-conc"
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    key = ReplicateKey(variant_id="default", task_id="timing-concurrent-sleep", replicate=0)
    replicate = store.load(key)

    view = json.loads(
        json.dumps(
            task_json_view(replicate),
            default=str,
        )
    )
    old = json.loads(
        json.dumps(
            normalise_legacy(
                json.loads((run / "default" / key.task_id / "00" / "task.json").read_text(encoding="utf-8"))
            ),
            default=str,
        )
    )
    assert compare(view, old, rounded_durations=True) == []
    assert new_keys(view, old) == []


def test_a_task_json_inside_a_vnext_run_is_not_a_replicate(tmp_path: Path) -> None:
    """A bridged current run has ``task.json`` files too. Under a run store, they are
    not old replicates to migrate: the ``plan.json`` above them says so."""
    store_dir = _copy_run(SMOKE_RUN, tmp_path / "store" / "old", "agentless_smoke_test").parent
    vnext = store_dir / "2026-03-07_10-00-00"
    (vnext / "default" / "a_task" / "00").mkdir(parents=True)
    (vnext / "default" / "a_task" / "00" / "task.json").write_text("{}", encoding="utf-8")
    (vnext / "plan.json").write_text("{}", encoding="utf-8")
    index = migrate_run(store_dir, tmp_path / "out", redactor=Redactor()).index
    assert [row.key.variant_id for row in index.rows] == ["old"]


def test_a_published_task_json_equals_the_old_one(tmp_path: Path) -> None:
    """The Evalboard bridge: the file `publish` writes, read back off disk."""
    from coder_eval.pipeline.legacy.reader import normalise_legacy
    from coder_eval.pipeline.run_layout import TASK_JSON
    from coder_eval.reports.publish import publish
    from tests.contract.schema.legacy_compare import compare

    run = FIXTURE_RUNS / "timing-cc-conc"
    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index
    store = RunStore(tmp_path / "out", redactor=Redactor())
    publish(store, index)
    key = ReplicateKey(variant_id="default", task_id="timing-concurrent-sleep", replicate=0)
    written = json.loads((store.replicate_dir(key) / TASK_JSON).read_text(encoding="utf-8"))
    old_record = json.loads((run / "default" / key.task_id / "00" / TASK_JSON).read_text(encoding="utf-8"))
    old = json.loads(json.dumps(normalise_legacy(old_record), default=str))
    assert compare(written, old, rounded_durations=True) == []


def test_a_task_directory_whose_record_names_another_task_still_migrates(tmp_path: Path) -> None:
    """The directory is the key's one home, so a renamed directory does not split the key set."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    (run / "default" / "agentless_smoke_test").rename(run / "default" / "renamed_task")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.task_id for row in index.rows] == ["renamed_task"]
    assert (tmp_path / "out" / "default" / "renamed_task" / "00" / EXECUTION_JSON).is_file()


def test_a_directory_that_is_not_a_replicate_does_not_stop_the_run(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    latest = run / "default" / "agentless_smoke_test" / "latest"
    shutil.copytree(run / "default" / "agentless_smoke_test" / "00", latest)

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.key.replicate for row in index.rows] == [0]


def test_a_malformed_stack_trace_quarantines_one_row_rather_than_the_run(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    record = run / "default" / "record_cli_responses" / "00" / "task.json"
    old = json.loads(record.read_text(encoding="utf-8"))
    old["error_details"] = {"error_category": "unknown", "error_message": "x", "stack_trace": "   \n  "}
    record.write_text(json.dumps(old), encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert len(index.rows) == 2


def test_a_replicate_the_old_index_lists_with_no_directory_is_reported(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    absent = migrate_run(run, tmp_path / "out", redactor=Redactor()).absent
    assert len(absent) == 8
    assert all(key.variant_id == "default" for key in absent)
    assert list(absent) == sorted(absent, key=lambda key: (key.variant_id, key.task_id, key.replicate))


def test_a_complete_run_lists_nothing_absent(tmp_path: Path) -> None:
    assert migrate_run(FIXTURE_RUNS / "timing-cc-conc", tmp_path / "out", redactor=Redactor()).absent == ()


def test_migrate_walks_the_old_run_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    stray = run / "default" / "agentless_smoke_test" / "notes"
    stray.mkdir()
    (stray / "task.json").write_text("{}", encoding="utf-8")
    with caplog.at_level("WARNING"):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert [record.getMessage() for record in caplog.records].count(
        f"{stray} is not a replicate directory; skipping it"
    ) == 1


def test_the_run_id_is_the_same_on_the_plan_and_on_every_record(tmp_path: Path) -> None:
    run = tmp_path / "2026-02-27_20-16-41"
    run.mkdir()
    shutil.copytree(SMOKE_RUN / "default" / "agentless_smoke_test", run / "default" / "agentless_smoke_test")
    migrate_run(run, tmp_path / "out", redactor=Redactor())

    store = RunStore(tmp_path / "out", redactor=Redactor())
    key = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0)
    execution = store.load(key).execution
    assert execution is not None
    assert execution.identity.run_id == store.read_plan().run_id == "2026-02-27_20-16-41"


def test_a_nested_task_id_is_migrated(tmp_path: Path) -> None:
    """Dataset fan-out writes ``<variant>/<task>/<row>/<NN>/``; a fixed-depth search misses it."""
    run = tmp_path / "run"
    source = SMOKE_RUN / "default" / "agentless_smoke_test" / "00"
    shutil.copytree(source, run / "default" / "dataset-example" / "alpha" / "00")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.task_id for row in index.rows] == ["dataset-example/alpha"]
    assert (tmp_path / "out" / "default" / "dataset-example" / "alpha" / "00" / EXECUTION_JSON).is_file()


def test_every_migrated_execution_names_the_plan_it_was_written_under(tmp_path: Path) -> None:
    from coder_eval.schema.records.plan import plan_digest

    migrate_run(SMOKE_RUN, tmp_path / "out", redactor=Redactor())
    store = RunStore(tmp_path / "out", redactor=Redactor())
    digest = plan_digest(store.read_plan())

    for task_plan in store.read_plan().tasks:
        execution = store.load(task_plan.key).execution
        if execution is not None:
            assert execution.plan_ref.plan_digest == digest


def test_a_judge_sidecar_with_a_name_that_is_no_number_is_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An old run is untrusted input: one odd file name must not abort the whole migration."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    (run / "default" / "agentless_smoke_test" / "00" / "judge-x.yaml").write_text("{}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index
    assert [row.key.task_id for row in index.rows] == ["agentless_smoke_test"]
    assert "judge-x.yaml" in caplog.text


def test_malformed_index_entries_are_skipped_not_fatal(tmp_path: Path) -> None:
    """An old run is untrusted input: a bad `task_results` or `skipped_tasks` entry is dropped."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    index = json.loads((run / "run.json").read_text(encoding="utf-8"))
    index["task_results"] = [*index.get("task_results", []), "not an object", 3]
    index["skipped_tasks"] = [{"unexpected": True}]
    (run / "run.json").write_text(json.dumps(index), encoding="utf-8")
    migrated = migrate_run(run, tmp_path / "out", redactor=Redactor()).index
    assert [row.key.task_id for row in migrated.rows] == ["agentless_smoke_test"]


RUN_NAME = "2026-02-27_20-16-41"
NAME_STAMP = datetime.strptime(RUN_NAME, RUN_ID_FORMAT).astimezone().astimezone(UTC).replace(tzinfo=None)
"""What a run with no usable ``start_time`` is stamped: its directory name, read on this host's clock."""


@pytest.mark.parametrize(
    ("file", "key", "value", "field", "fallback"),
    [
        (RUN_JSON, "max_parallel", True, "max_parallel", 1),
        (RUN_JSON, "max_parallel", 0, "max_parallel", 1),
        (RUN_JSON, "max_parallel", -1, "max_parallel", 1),
        (RUN_JSON, "max_parallel", "4", "max_parallel", 1),
        (RUN_JSON, "start_time", "garbage", "created_at", NAME_STAMP),
        (RUN_JSON, "start_time", 10**20, "created_at", NAME_STAMP),
        (RUN_JSON, "start_time", "9999-12-31T23:59:59-01:00", "created_at", NAME_STAMP),
        (RUN_JSON, "start_time", "0001-01-01T00:00:00+01:00", "created_at", NAME_STAMP),
        (RUN_JSON, "run_id", 7, "run_id", RUN_NAME),
        (EXPERIMENT_JSON, "experiment_id", 7, "experiment_id", "default"),
        (EXPERIMENT_JSON, "description", 7, "experiment_description", None),
    ],
)
def test_a_header_value_the_plan_refuses_takes_its_fallback_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, file: str, key: str, value: object, field: str, fallback: object
) -> None:
    """An old run is untrusted input: one bad header value must not stop the migration."""
    run = _copy_run(SMOKE_RUN, tmp_path / RUN_NAME, "agentless_smoke_test")
    path = run / file
    record = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    path.write_text(json.dumps(record | {key: value}), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index
    assert [row.key.task_id for row in index.rows] == ["agentless_smoke_test"]
    assert getattr(RunStore(tmp_path / "out", redactor=Redactor()).read_plan(), field) == fallback
    assert f"ignoring {key} {value!r} in the old run: it is not a valid plan {field}" in caplog.text


def test_a_header_value_the_plan_accepts_is_kept_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / RUN_NAME, "agentless_smoke_test")
    record = json.loads((run / RUN_JSON).read_text(encoding="utf-8"))
    (run / RUN_JSON).write_text(json.dumps(record | {"max_parallel": 3, "run_id": "old-run"}), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        migrate_run(run, tmp_path / "out", redactor=Redactor())
    plan = RunStore(tmp_path / "out", redactor=Redactor()).read_plan()
    assert (plan.max_parallel, plan.run_id) == (3, "old-run")
    assert "ignoring" not in caplog.text


def test_a_symlinked_json_record_is_not_followed(tmp_path: Path) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    outside = tmp_path / "host.json"
    outside.write_text(json.dumps({"run_id": "from-the-host"}), encoding="utf-8")
    (run / "run.json").unlink()
    (run / "run.json").symlink_to(outside)
    migrate_run(run, tmp_path / "out", redactor=Redactor())
    assert "from-the-host" not in (tmp_path / "out" / "plan.json").read_text(encoding="utf-8")


def test_copied_logs_and_the_plan_are_redacted(tmp_path: Path) -> None:
    secret = "migrated-" + "s" * 12
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    replicate = next(path for path in run.rglob("task.json")).parent
    (replicate / "task.log").write_text(f"token {secret}\n", encoding="utf-8")
    migrate_run(run, tmp_path / "out", redactor=Redactor.from_environ({"CUSTOM_TOKEN": secret}))
    written = [path.read_text(encoding="utf-8") for path in (tmp_path / "out").rglob("*") if path.is_file()]
    assert not any(secret in text for text in written)


SMOKE_TASK = "agentless_smoke_test"


def _smoke_artifacts(tmp_path: Path) -> tuple[Path, Path]:
    """A working copy of the smoke run and the ``artifacts/`` path of its one replicate."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", SMOKE_TASK)
    return run, run / "default" / SMOKE_TASK / "00" / "artifacts"


def _migrated_artifacts(tmp_path: Path, *task: str) -> Path:
    return tmp_path.joinpath("out", "default", *(task or (SMOKE_TASK,)), "00", "artifacts")


def test_the_workspace_is_the_old_sandbox_directory(tmp_path: Path) -> None:
    run, artifacts = _smoke_artifacts(tmp_path)
    (artifacts / SMOKE_TASK).mkdir(parents=True)
    (artifacts / SMOKE_TASK / "proof.txt").write_text("done\n", encoding="utf-8")

    migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert (_migrated_artifacts(tmp_path) / "proof.txt").read_text(encoding="utf-8") == "done\n"
    assert not (_migrated_artifacts(tmp_path) / SMOKE_TASK).exists()


def test_a_nested_task_ids_workspace_is_its_nested_directory(tmp_path: Path) -> None:
    run = tmp_path / "run"
    replicate = run / "default" / "dataset-example" / "alpha" / "00"
    shutil.copytree(SMOKE_RUN / "default" / SMOKE_TASK / "00", replicate)
    (replicate / "artifacts" / "dataset-example" / "alpha").mkdir(parents=True)
    (replicate / "artifacts" / "dataset-example" / "alpha" / "out.txt").write_text("row\n", encoding="utf-8")

    migrate_run(run, tmp_path / "out", redactor=Redactor())

    migrated = _migrated_artifacts(tmp_path, "dataset-example", "alpha")
    assert (migrated / "out.txt").is_file()
    assert not (migrated / "dataset-example").exists()


def test_a_workspace_that_is_a_symlink_is_not_followed(tmp_path: Path) -> None:
    run, artifacts = _smoke_artifacts(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("host\n", encoding="utf-8")
    artifacts.mkdir()
    (artifacts / SMOKE_TASK).symlink_to(outside, target_is_directory=True)

    migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert (_migrated_artifacts(tmp_path) / SMOKE_TASK).is_symlink()
    assert "secret.txt" not in {name for _, _, files in os.walk(tmp_path / "out") for name in files}


def test_a_link_on_a_middle_level_of_a_nested_task_id_is_not_followed(tmp_path: Path) -> None:
    run = tmp_path / "run"
    replicate = run / "default" / "dataset-example" / "alpha" / "00"
    shutil.copytree(SMOKE_RUN / "default" / SMOKE_TASK / "00", replicate)
    outside = tmp_path / "outside"
    (outside / "alpha").mkdir(parents=True)
    (outside / "alpha" / "secret.txt").write_text("host\n", encoding="utf-8")
    (replicate / "artifacts").mkdir()
    (replicate / "artifacts" / "dataset-example").symlink_to(outside, target_is_directory=True)

    migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert (_migrated_artifacts(tmp_path, "dataset-example", "alpha") / "dataset-example").is_symlink()
    assert "secret.txt" not in {name for _, _, files in os.walk(tmp_path / "out") for name in files}


def test_a_linked_artifacts_directory_stays_a_link(tmp_path: Path) -> None:
    run, artifacts = _smoke_artifacts(tmp_path)
    outside = tmp_path / "outside"
    (outside / SMOKE_TASK).mkdir(parents=True)
    (outside / SMOKE_TASK / "proof.txt").write_text("host\n", encoding="utf-8")
    artifacts.symlink_to(outside, target_is_directory=True)

    migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert _migrated_artifacts(tmp_path).is_symlink()
    assert "proof.txt" not in {name for _, _, files in os.walk(tmp_path / "out") for name in files}


def test_artifacts_without_the_task_directory_are_copied_as_they_are(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run, artifacts = _smoke_artifacts(tmp_path)
    artifacts.mkdir()
    (artifacts / "flat.txt").write_text("flat\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.legacy.run"):
        migrate_run(run, tmp_path / "out", redactor=Redactor())

    assert (_migrated_artifacts(tmp_path) / "flat.txt").is_file()
    assert any(f"no plain directory at artifacts/{SMOKE_TASK}" in record.getMessage() for record in caplog.records)


def test_a_migrated_row_reads_expected_commands_from_its_resolved_task(tmp_path: Path) -> None:
    """The 0.12.7 orchestrator copied the task's value, so the resolved task carries it."""
    run = _copy_run(FIXTURE_RUNS / "timing-cc-conc", tmp_path / "run", "timing-concurrent-sleep")
    record_path = run / "default" / "timing-concurrent-sleep" / "00" / "task.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["task_config"]["resolved"]["expected_commands"] = 4
    record["expected_commands"] = 4
    record["commands_efficiency"] = 4 / max(record["actual_commands"], 4)
    record_path.write_text(json.dumps(record), encoding="utf-8")
    (row,) = migrate_run(run, tmp_path / "out", redactor=Redactor()).index.rows
    assert row.expected_commands == 4
    assert score_value(row.commands_efficiency) == record["commands_efficiency"]


@pytest.mark.parametrize("value", [True, False])
def test_working_directory_prefix_is_retired_at_either_value(tmp_path: Path, value: bool) -> None:
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    for task_json in run.rglob("task.json"):
        record = json.loads(task_json.read_text(encoding="utf-8"))
        record["task_config"]["resolved"]["working_directory_prefix"] = value
        task_json.write_text(json.dumps(record), encoding="utf-8")

    index = migrate_run(run, tmp_path / "out", redactor=Redactor()).index

    assert [row.quarantine for row in index.rows] == [None, None]


NOT_EVALUATED = {
    "criterion_type": "file_exists",
    "description": "the file exists",
    "score": 0.0,
    "details": "Not evaluated after terminal agent failure: the task_timeout budget was exhausted.",
    "evaluation_status": "not_evaluated",
    "pass_threshold": 1.0,
    "gating": True,
}
"""What 0.12 wrote for each criterion of a task timeout, also under ``execute``."""

EVALUATED = NOT_EVALUATED | {"score": 1.0, "details": "found", "evaluation_status": "evaluated"}


def _ended(
    status: str,
    score: float | None = None,
    *,
    results: tuple[dict[str, Any], ...] = (),
    diagnostics: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """The verdict fields of an old record: by default, those of a replicate that 0.12 did not grade."""
    return {
        "final_status": status,
        "weighted_score": score,
        "grading_ms": None,
        "success_criteria_results": list(results),
        "post_failure_criteria_results": list(diagnostics),
    }


def _migrated(tmp_path: Path, first: dict[str, Any], second: dict[str, Any]) -> MigratedRun:
    """A migrated run of two tasks, whose old records have the fields ``first`` and ``second``."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test", "record_cli_responses")
    for task, fields in (("agentless_smoke_test", first), ("record_cli_responses", second)):
        path = run / "default" / task / "00" / "task.json"
        old = json.loads(path.read_text(encoding="utf-8")) | fields
        path.write_text(json.dumps(old), encoding="utf-8")
    return migrate_run(run, tmp_path / "out", redactor=Redactor())


def _rates(migrated: MigratedRun) -> set[tuple[int, float | None]]:
    """The measured count and the pass rate of each view: the typed tally, the bridge header and the
    bridge's variant roll-up. One element means that they agree."""
    index, plan = migrated.index, migrated.store.read_plan()
    grades = [migrated.store.load(row.key).last_grade for row in index.rows]
    bridge = bridge_fields(index, plan, grades, None)
    experiment = legacy_rollups(index, plan, grades, lambda key: key.label).experiment
    typed = (index.tallies.run.measured, score_value(index.tallies.run.pass_rate))
    views = (bridge, experiment["variant_aggregates"]["default"])
    return {typed, *((view["tasks_measured"], view["pass_rate"]) for view in views)}


def _old_scores(migrated: MigratedRun) -> list[float | None]:
    return [task_json_view(migrated.store.load(row.key))["weighted_score"] for row in migrated.index.rows]


@pytest.mark.parametrize(
    ("ended", "migrated_status"),
    [
        (_ended("ERROR"), "ERROR"),
        (_ended("TIMEOUT", diagnostics=(NOT_EVALUATED,)), "TIMEOUT"),
        (_ended("TOKEN_BUDGET_EXCEEDED"), "TOKEN_BUDGET_EXCEEDED"),
        (_ended("FAILURE"), "NOT_GRADED"),
    ],
    ids=["crash", "task timeout", "budget stop", "interrupted before a verdict"],
)
def test_a_0_12_execute_run_migrates_with_no_grade_and_no_pass_rate(
    tmp_path: Path, ended: dict[str, Any], migrated_status: str
) -> None:
    """0.12 ``execute`` graded nothing. Beside an ungraded row, every view says that nothing was measured."""
    migrated = _migrated(tmp_path, ended, _ended("NOT_GRADED"))

    assert {row.task_id: (row.status, row.has_grade) for row in migrated.index.rows} == {
        "agentless_smoke_test": (migrated_status, False),
        "record_cli_responses": ("NOT_GRADED", False),
    }
    assert _rates(migrated) == {(0, None)}
    assert _old_scores(migrated) == [None, None]


def test_a_0_12_execute_run_in_which_every_replicate_failed_keeps_its_zero(tmp_path: Path) -> None:
    """With no ungraded row the 0.0 stands, as in the ``run.json`` of 0.12, though nothing was measured."""
    migrated = _migrated(tmp_path, _ended("ERROR"), _ended("TIMEOUT", diagnostics=(NOT_EVALUATED,)))

    assert [row.has_grade for row in migrated.index.rows] == [False, False]
    assert _rates(migrated) == {(0, 0.0)}


@pytest.mark.parametrize(
    ("status", "migrated_status", "pass_rate"),
    [
        ("FAILURE", "NOT_GRADED", 1.0),
        ("MAX_TURNS_EXHAUSTED", "NOT_GRADED", 1.0),
        ("TOOL_CALLS_EXHAUSTED", "NOT_GRADED", 1.0),
        ("ERROR", "ERROR", 0.5),
        ("TOKEN_BUDGET_EXCEEDED", "TOKEN_BUDGET_EXCEEDED", 0.5),
        ("COST_BUDGET_EXCEEDED", "COST_BUDGET_EXCEEDED", 0.5),
    ],
)
def test_a_null_score_beside_a_graded_row_is_not_graded(
    tmp_path: Path, status: str, migrated_status: str, pass_rate: float
) -> None:
    """0.12 ``evaluate`` grades one replicate at a time, so a run can hold both. A status that needs a verdict
    leaves the pass rate; an execution fact stays in it."""
    migrated = _migrated(tmp_path, _ended(status), _ended("SUCCESS", 1.0, results=(EVALUATED,)))

    assert {row.task_id: (row.status, row.has_grade) for row in migrated.index.rows} == {
        "agentless_smoke_test": (migrated_status, False),
        "record_cli_responses": ("SUCCESS", True),
    }
    assert _rates(migrated) == {(1, pass_rate)}


def test_a_null_score_beside_an_evaluated_result_is_measured_in_every_view(tmp_path: Path) -> None:
    """The grade that holds the result is evidence, though the ``tasks_measured`` of 0.12 did not count it."""
    migrated = _migrated(tmp_path, _ended("ERROR", results=(EVALUATED,)), _ended("NOT_GRADED"))

    assert _rates(migrated) == {(1, 0.0)}
    assert _old_scores(migrated) == [None, None]


@pytest.mark.parametrize(
    ("other", "gate", "reason", "mean"),
    [("NOT_GRADED", "not evaluated", NO_MEASURED_ROW, None), ("ERROR", "failed", None, 0.0)],
    ids=["beside an ungraded row", "beside another crash"],
)
def test_the_gate_of_a_suite_that_0_12_did_not_grade(
    tmp_path: Path, other: str, gate: str, reason: str | None, mean: float | None
) -> None:
    """The gate follows the pass rate: it is not evaluated beside an ungraded row, and a suite of crashes fails."""
    criterion = {"type": "file_exists", "description": "c", "path": "a.txt", "suite_thresholds": {"mean": 0.5}}
    task = {"description": "d", "initial_prompt": "go", "suite_id": "s", "success_criteria": [criterion]}
    first, second = ({"task_config": {"resolved": task | {"task_id": f"s/{row}", "row_id": row}}} for row in "ab")

    migrated = _migrated(tmp_path, _ended("ERROR") | first, _ended(other) | second)

    tally = migrated.index.tallies.by_variant_suite["default/s"]
    assert tally.suite is not None
    assert (gate_verdict(tally), tally.suite.not_evaluated_reason) == (gate, reason)
    assert score_value(tally.suite.average_weighted_score) == mean


@pytest.mark.parametrize("status", ["ERROR", "NOT_GRADED"])
def test_a_replicate_with_no_grade_and_no_start_time_is_not_quarantined(tmp_path: Path, status: str) -> None:
    """Only a grade needs a time. A fact that the old record does not carry stays ``None``."""
    run = _copy_run(SMOKE_RUN, tmp_path / "run", "agentless_smoke_test")
    task_json = run / "default" / "agentless_smoke_test" / "00" / "task.json"
    old = json.loads(task_json.read_text(encoding="utf-8")) | _ended(status)
    del old["started_at"], old["completed_at"]
    task_json.write_text(json.dumps(old), encoding="utf-8")

    migrated = migrate_run(run, tmp_path / "out", redactor=Redactor())

    (row,) = migrated.index.rows
    assert (row.status, row.quarantine) == (status, None)
    execution = migrated.store.load(row.key).execution
    assert execution is not None
    assert execution.started_at is None

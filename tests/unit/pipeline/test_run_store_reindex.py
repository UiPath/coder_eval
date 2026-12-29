"""``reindex``: last-wins per key, one row per planned key, idempotent, and the rederive path."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.checkers import result
from coder_eval.grading.suite import for_variant
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import (
    EXECUTION_JSON,
    GRADES_JSONL,
    PLAN_JSON,
    ROWS_JSONL,
    RUN_JSON,
    RunStoreError,
)
from coder_eval.pipeline.run_store import _JSON_OBJECT, RunStore
from coder_eval.reports.publish import publish
from coder_eval.schema.inputs.criteria import RunCommandCriterion
from coder_eval.schema.records.common import Cost, ErrorCategory, FailureBoundary, Measured, Outcome, ReplicateKey
from coder_eval.schema.records.execution import (
    EnvironmentInfo,
    ExecutionError,
    Identity,
    PhaseTiming,
    PlanRef,
    Versions,
)
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan, plan_digest
from coder_eval.schema.status import FinalStatus
from tests import factories
from tests.factories import T0
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for, plan_for
from tests.unit.pipeline.test_legacy_bridge import bridge_keys


REPO = Path(__file__).resolve().parents[3]


def _row(store: RunStore, key: ReplicateKey, *, rederive: bool = False):
    return next(row for row in store.reindex(rederive=rederive).rows if row.key == key)


def test_the_index_has_one_row_per_planned_key(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    index = store.reindex()
    assert [row.key for row in index.rows] == [KEY_A, KEY_B]


def test_a_planned_key_nothing_wrote_is_ungraded_not_absent(store: RunStore) -> None:
    row = _row(store, KEY_B)
    assert row.status is FinalStatus.NOT_GRADED
    assert row.outcome is None
    assert row.quarantine is None


def test_the_last_line_for_a_key_wins(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=Outcome.TIMEOUT))
    store.append_grade(KEY_A, factories.grade())
    assert len(_lines(store)) == 3
    assert _row(store, KEY_A).status is FinalStatus.TIMEOUT


def test_a_torn_row_line_falls_back_to_the_previous_one(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write('{"key": {"variant_id": "def\n')
    assert _row(store, KEY_A).status is FinalStatus.NOT_GRADED


def test_an_append_after_a_torn_last_line_is_still_read(store: RunStore) -> None:
    """The crash-during-append shape: the fragment has no trailing newline."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write('{"key": {"variant_i')
    store.append_grade(KEY_A, factories.grade())
    assert _row(store, KEY_A).status is FinalStatus.SUCCESS


def test_an_append_after_a_one_byte_fragment_starts_a_new_line(store: RunStore) -> None:
    """The boundary of the tail check: the fragment is the file's only byte, at offset 0."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    (store.run_dir / ROWS_JSONL).write_text("{", encoding="utf-8")
    store.append_grade(KEY_A, factories.grade())
    lines = (store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "{"
    assert json.loads(lines[1])


def test_reindex_without_a_plan_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RunStoreError, match="does not exist"):
        RunStore(tmp_path / "unplanned", redactor=Redactor()).reindex()


def test_a_store_reopened_over_an_existing_run_reads_its_plan(store: RunStore) -> None:
    """The resume and migrate shape: a fresh process opens a run directory it did not create."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    reopened = RunStore(store.run_dir, redactor=Redactor())
    assert [task.key for task in reopened.read_plan().tasks] == [KEY_A, KEY_B]
    assert [row.key for row in reopened.reindex().rows] == [KEY_A, KEY_B]


def test_a_whole_grade_line_that_is_no_grade_refuses_the_run(store: RunStore) -> None:
    """To skip it would make the earlier grade the current verdict (ADR 0032#unread-grade-refuses-run)."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    with (store.replicate_dir(KEY_A) / "grades.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"not": "a grade"}\n')
    for read in (store.check_grades, store.reindex, lambda: store.status(KEY_A)):
        with pytest.raises(RunStoreError, match=r"grades\.jsonl holds a grade that does not read"):
            read()


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_a_line_separator_in_a_checks_text_keeps_its_grade_whole(store: RunStore, separator: str) -> None:
    """JSON holds each one unescaped, and the ``5`` between two of them is JSON of its own."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    check = RunCommandCriterion(description="d", command="true")
    failed = factories.grade(
        verdict="FAIL", criteria=[result(check, score=0.0, details=f"a{separator} 5 {separator}b")]
    )
    store.append_grade(KEY_A, factories.grade())
    store.append_grade(KEY_A, failed)
    assert store.load(KEY_A).last_grade == failed
    assert _row(store, KEY_A).quarantine is None


def test_a_row_line_for_an_unplanned_key_adds_no_row(store: RunStore) -> None:
    """``plan.json`` is the source of truth for the key set, so a stray line adds no row."""
    _add_stray_row(store)
    assert [row.key for row in store.reindex().rows] == [KEY_A, KEY_B]


def test_an_unplanned_key_is_reported_rather_than_dropped(store: RunStore) -> None:
    _add_stray_row(store)
    assert [key.task_id for key in store.reindex().quarantined_keys] == ["never-planned"]


def test_a_healthy_index_quarantines_nothing(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    assert store.reindex().quarantined_keys == []


def _add_stray_row(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    stray = json.loads(_lines(store)[0])
    stray["key"]["task_id"] = "never-planned"
    stray["task_id"] = "never-planned"
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(stray) + "\n")


@pytest.mark.parametrize(
    "record",
    [
        {},
        {
            "outcome": Outcome.CRASHED,
            "error": ExecutionError(category=ErrorCategory.AGENT_CRASH, message="échec — ワークスペース"),
        },
    ],
    ids=["a success", "a non-ascii error"],
)
def test_reindexing_twice_is_byte_identical(store: RunStore, record: dict[str, Any]) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A, **record))
    store.append_grade(KEY_A, factories.grade())
    store.reindex()
    first = (store.run_dir / RUN_JSON).read_text(encoding="utf-8")
    store.reindex()
    assert (store.run_dir / RUN_JSON).read_text(encoding="utf-8") == first


def test_reindex_writes_an_index_that_parses_and_tallies(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    index = store.reindex()
    assert index.tallies.run.rows == 2
    assert index.tallies.run.succeeded == 1
    assert index.tallies.run.ungraded == 1
    assert index.run_id == "2026-03-01_10-00-00"


def test_reindex_with_no_rows_file_still_writes_an_index(store: RunStore) -> None:
    index = store.reindex()
    assert not (store.run_dir / ROWS_JSONL).exists()
    assert [row.status for row in index.rows] == [FinalStatus.NOT_GRADED, FinalStatus.NOT_GRADED]
    assert (store.run_dir / RUN_JSON).is_file()


def test_the_rederive_path_agrees_with_the_fast_path_on_a_healthy_store(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.write_trajectory(KEY_A, factories.trajectory())
    store.append_grade(KEY_A, factories.grade())
    assert store.reindex(rederive=True).rows == store.reindex().rows


def test_the_rederive_path_ignores_a_hand_corrupted_row_line(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    rows = _lines(store)
    corrupted = json.loads(rows[0]) | {"status": FinalStatus.TIMEOUT.value, "category": "failed"}
    (store.run_dir / ROWS_JSONL).write_text(json.dumps(corrupted) + "\n", encoding="utf-8")
    assert _row(store, KEY_A).status is FinalStatus.TIMEOUT
    assert _row(store, KEY_A, rederive=True).status is FinalStatus.NOT_GRADED


def test_rederive_of_a_replicate_with_no_files_matches_the_fast_path(store: RunStore) -> None:
    assert _row(store, KEY_B, rederive=True) == _row(store, KEY_B)


def test_a_rederive_appends_nothing_for_a_row_that_differs_only_by_its_json_rounding(store: RunStore) -> None:
    """A stored line holds the JSON view, rounded; `aggregate` rederives on every call, and must not
    append the same row again each time."""
    store.write_execution(KEY_A, execution_for(KEY_A, timing=PhaseTiming(total_ms=15.717)))
    store.reindex(rederive=True)
    store.reindex(rederive=True)
    assert len(_lines(store)) == 1


def test_a_rederive_appends_nothing_for_a_row_that_differs_only_by_its_redaction(store: RunStore) -> None:
    """A stored line is redacted by the shell that wrote it; the rebuilt row is compared as it would
    be written, so a shell that masks more repairs a stale line once, not on every `aggregate`."""
    shown = "the-aggregating-shells-own-value"
    error = ExecutionError(category=ErrorCategory.AGENT_CRASH, message=f"it printed {shown}")
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=Outcome.CRASHED, error=error))
    stale = json.loads(_lines(store)[-1]) | {"status": FinalStatus.SUCCESS.value}
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(stale) + "\n")
    masking = RunStore(store.run_dir, redactor=Redactor(frozenset({shown})))
    for _ in range(3):
        masking.reindex(rederive=True)
    assert len(_lines(store)) == 3
    assert shown not in _lines(store)[-1]


def test_a_rederive_drops_a_quarantine_of_a_record_it_now_reads(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    path = store.replicate_dir(KEY_A) / EXECUTION_JSON
    good = path.read_text(encoding="utf-8")
    path.write_text(good[: len(good) // 2], encoding="utf-8")
    assert (_row(store, KEY_A, rederive=True).quarantine or "").startswith(f"{EXECUTION_JSON}: ")
    path.write_text(good, encoding="utf-8")
    assert _row(store, KEY_A, rederive=True).quarantine is None


def test_rederive_keeps_a_stored_quarantine_the_records_cannot_explain(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    assert _row(store, KEY_A, rederive=True).quarantine is None
    last = json.loads(_lines(store)[-1])
    remembered = RowSummary.model_validate(last).model_copy(update={"quarantine": "artifacts/: unreadable"})
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write(remembered.model_dump_json() + "\n")
    assert _row(store, KEY_A).quarantine == "artifacts/: unreadable"
    assert _row(store, KEY_A, rederive=True).quarantine == "artifacts/: unreadable"


def test_a_grade_with_no_row_line_is_healed_by_reindex(store: RunStore) -> None:
    """The crash window between the grade line and its row line: the fast path rebuilds the row."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    store._append_record(KEY_A, GRADES_JSONL, factories.grade().model_dump_json())
    row = _row(store, KEY_A)
    assert (row.has_grade, row.status, row.category) == (True, FinalStatus.SUCCESS, "succeeded")
    assert len(_lines(store)) == 2


def test_an_execution_with_no_row_line_is_healed_by_reindex(store: RunStore) -> None:
    """The crash window between ``execution.json`` and its row line, after the trajectory's row."""
    store.write_trajectory(KEY_A, factories.trajectory())
    store._write_record(KEY_A, EXECUTION_JSON, execution_for(KEY_A).model_dump_json())
    assert _row(store, KEY_A).outcome is Outcome.COMPLETED
    assert len(_lines(store)) == 2


def test_a_healed_row_is_appended_once(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The healed line is the fast path of every later reindex: no record is read again."""
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_row(KEY_B)
    store._append_record(KEY_A, GRADES_JSONL, factories.grade().model_dump_json())
    store.reindex()
    store.reindex()
    assert len(_lines(store)) == 3
    assert sorted(_names_read_by_a_reindex(store, monkeypatch)) == ["grades.jsonl", "grades.jsonl", "rows.jsonl"]


@pytest.mark.parametrize("graded", [False, True], ids=["no grade", "a readable grade"])
def test_a_torn_execution_record_beside_a_remembered_row_is_appended_once(store: RunStore, graded: bool) -> None:
    store.append_row(KEY_A)
    if graded:
        store._append_record(KEY_A, GRADES_JSONL, factories.grade().model_dump_json())
    store.replicate_dir(KEY_A).mkdir(parents=True, exist_ok=True)
    (store.replicate_dir(KEY_A) / EXECUTION_JSON).write_text("{torn", encoding="utf-8")
    store.reindex()
    row = _row(store, KEY_A)
    assert len(_lines(store)) == 2
    assert (row.quarantine or "").startswith(f"{EXECUTION_JSON}: ")


def _lines(store: RunStore) -> list[str]:
    path = store.run_dir / ROWS_JSONL
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _names_read_by_a_reindex(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of every file one `reindex` reads, in order."""
    opened: list[str] = []
    real_read_text = Path.read_text

    def spy(self: Path, *args: Any, **kwargs: Any) -> str:
        opened.append(self.name)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    store.reindex()
    return opened


def _compiled(task: str) -> Plan:
    from datetime import UTC, datetime

    from coder_eval.harness.registry import load_harnesses
    from coder_eval.resolve.load import load_experiments
    from coder_eval.resolve.options import PlanOptions
    from coder_eval.resolve.plan import compile_plan
    from coder_eval.schema.settings import Settings

    load_harnesses()
    experiment, default_experiment = load_experiments(None, environ={})
    plan = compile_plan(
        [REPO / "tasks" / task],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=REPO),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="2026-03-01_10-00-00",
        created_at=datetime(2026, 3, 1, 10, 0, tzinfo=UTC),
    )
    assert isinstance(plan, Plan), plan
    return plan


def test_a_plan_stored_with_the_removed_prompt_file_keys_as_null_resumes(tmp_path: Path) -> None:
    """A run written before the prompt-file keys went stores both keys as ``null``; a fresh compile resumes it."""
    plan = _compiled("hello_date.yaml")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    path = store.run_dir / PLAN_JSON
    stored = json.loads(path.read_text(encoding="utf-8"))
    for entry in stored["tasks"]:
        entry["task"]["initial_prompt_file"] = None
        entry["task"]["agent"]["system_prompt_file"] = None
    path.write_text(json.dumps(stored), encoding="utf-8")
    reopened = RunStore(store.run_dir, redactor=Redactor())
    reopened.write_plan(plan)
    assert plan_digest(reopened.read_plan()) == plan_digest(plan)


def _labelled_grade(criterion: Any, expected: str, observed: str) -> Grade:
    from coder_eval.grading.checkers import result
    from coder_eval.schema.records.grade import ClassificationDetail

    score = 1.0 if expected == observed else 0.0
    found = result(
        criterion, score=score, detail=ClassificationDetail(observed_label=observed, expected_label=expected)
    )
    return factories.grade(criteria=[found], weighted_score=Measured(value=score), verdict="PASS" if score else "FAIL")


def test_a_dataset_tasks_run_json_carries_the_suite_verdict_with_the_golden_numbers(tmp_path: Path) -> None:
    """`tasks/sentiment_classification.yaml` over its three rows, a correct model."""
    plan = _compiled("sentiment_classification.yaml")
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    observed = {"r1": "positive", "r2": "negative", "r3": "positive"}
    for entry in plan.tasks:
        assert entry.task is not None
        criterion = entry.task.success_criteria[0]
        row_id = entry.key.task_id.rpartition("/")[2]
        identity = Identity(
            run_id=plan.run_id,
            task_id=entry.key.task_id,
            variant_id=entry.key.variant_id,
            replicate=0,
            row_id=row_id,
            suite_id=entry.task.suite_id,
        )
        store.write_execution(
            entry.key,
            factories.execution(identity=identity, plan_ref=PlanRef(task_key=entry.key, plan_digest="0" * 64)),
        )
        store.append_grade(entry.key, _labelled_grade(criterion, criterion.expected_label, observed[row_id]))
        store.append_row(entry.key)

    index = store.reindex()
    tally = index.tallies.by_variant_suite["default/sentiment-classification"]
    assert tally.rows == 3
    assert tally.suite is not None
    assert index.tallies.by_suite["sentiment-classification"].suite is None, "the pooled tally carries no verdict"
    (agg,) = tally.suite.criterion_aggregates
    assert agg.criterion_type == "classification_match"
    assert agg.metrics["accuracy"] == pytest.approx(2 / 3)
    assert agg.metrics["precision.positive"] == pytest.approx(1 / 2)
    assert agg.metrics["recall.positive"] == pytest.approx(1.0)
    assert agg.metrics["precision.negative"] == pytest.approx(1.0)
    assert agg.metrics["recall.negative"] == pytest.approx(1 / 2)
    assert agg.metrics["f1.positive"] == pytest.approx(2 / 3)
    assert agg.metrics["f1.negative"] == pytest.approx(2 / 3)
    assert agg.metrics["macro_f1"] == pytest.approx(2 / 3)
    assert agg.rows_total == 3
    assert agg.rows_excluded == 0
    assert [(c.metric, c.passed) for c in agg.threshold_checks] == [
        ("accuracy", True),
        ("macro_f1", True),
        ("recall.positive", True),
    ]
    assert tally.suite.passed is True
    assert index.tallies.run.suite is None, "the run tally is not a suite"
    assert index.tallies.experiment is None, "one variant is no experiment"
    again = RunIndex.model_validate(_vnext_part(store))
    assert again.tallies.by_variant_suite["default/sentiment-classification"].suite == tally.suite


def _two_variant_suite_store(tmp_path: Path) -> RunStore:
    """``sentiment_classification.yaml`` planned for variants ``a`` and ``b``: ``a`` scores 2/3
    and passes the suite, ``b`` answers ``negative`` to every row and fails it."""
    plan = _compiled("sentiment_classification.yaml")
    keys = [entry.key.model_copy(update={"variant_id": variant}) for variant in ("a", "b") for entry in plan.tasks]
    tasks = [
        entry.model_copy(update={"key": key})
        for key in keys
        for entry in plan.tasks
        if entry.key.task_id == key.task_id
    ]
    two_variant_plan = plan.model_copy(update={"tasks": tasks})
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(two_variant_plan)
    observed = {
        "a": {"r1": "positive", "r2": "negative", "r3": "positive"},
        "b": {"r1": "negative", "r2": "negative", "r3": "negative"},
    }
    for entry in tasks:
        assert entry.task is not None
        criterion = entry.task.success_criteria[0]
        row_id = entry.key.task_id.rpartition("/")[2]
        identity = Identity(
            run_id=plan.run_id,
            task_id=entry.key.task_id,
            variant_id=entry.key.variant_id,
            replicate=0,
            row_id=row_id,
            suite_id=entry.task.suite_id,
        )
        store.write_execution(
            entry.key,
            factories.execution(identity=identity, plan_ref=PlanRef(task_key=entry.key, plan_digest="0" * 64)),
        )
        store.append_grade(
            entry.key,
            _labelled_grade(criterion, criterion.expected_label, observed[entry.key.variant_id][row_id]),
        )
        store.append_row(entry.key)
    return store


def test_two_variants_over_one_suite_get_one_verdict_each(tmp_path: Path) -> None:
    """A suite's verdict is per variant: the rows of two variants are never pooled into one number."""
    tallies = _two_variant_suite_store(tmp_path).reindex().tallies
    a, b = (
        tallies.by_variant_suite["a/sentiment-classification"],
        tallies.by_variant_suite["b/sentiment-classification"],
    )
    assert a.rows == b.rows == 3
    assert a.suite is not None
    assert b.suite is not None
    assert a.suite.criterion_aggregates[0].metrics["accuracy"] == pytest.approx(2 / 3)
    assert b.suite.criterion_aggregates[0].metrics["accuracy"] == pytest.approx(2 / 3)
    assert b.suite.criterion_aggregates[0].metrics["recall.positive"] == 0.0
    assert (a.suite.passed, b.suite.passed) == (True, False)
    assert tallies.by_suite["sentiment-classification"].rows == 6
    assert tallies.experiment is not None


def test_a_narrowed_index_keeps_one_variants_suite_verdict(tmp_path: Path) -> None:
    store = _two_variant_suite_store(tmp_path)
    full = store.index().tallies.by_variant_suite
    narrowed = store.index(where=lambda key: key.variant_id in {"a"}).tallies.by_variant_suite
    assert list(narrowed) == ["a/sentiment-classification"]
    assert narrowed["a/sentiment-classification"].suite is not None
    assert narrowed["a/sentiment-classification"].suite == full["a/sentiment-classification"].suite


def _torn(store: RunStore) -> RunStore:
    """One variant-``b`` key's ``execution.json`` torn and its ``rows.jsonl`` lines removed; its
    ``grades.jsonl`` still reads."""
    victim = store.read_plan().tasks[3].key
    (store.replicate_dir(victim) / EXECUTION_JSON).write_text("{torn", encoding="utf-8")
    rows = store.run_dir / ROWS_JSONL
    wanted = victim.model_dump(mode="json")
    kept = [line for line in rows.read_text(encoding="utf-8").splitlines() if json.loads(line)["key"] != wanted]
    rows.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return store


def _stray(store: RunStore) -> RunStore:
    """A ``rows.jsonl`` line for a key the plan does not carry, in variant ``b``."""
    rows = store.run_dir / ROWS_JSONL
    stray = json.loads(rows.read_text(encoding="utf-8").splitlines()[0])
    stray["key"] = {"variant_id": "b", "task_id": "never-planned", "replicate": 0}
    stray["task_id"] = "never-planned"
    with rows.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(stray) + "\n")
    return store


@pytest.mark.parametrize("shape", [lambda store: store, _torn, _stray], ids=["clean", "torn", "stray"])
@pytest.mark.parametrize("variant", ["a", "b"])
def test_a_variant_narrowed_in_memory_is_the_store_s_narrowed_index(
    tmp_path: Path, shape: Callable[[RunStore], RunStore], variant: str
) -> None:
    """`for_variant` reads no grade and equals `store.index(where=...)`."""
    store = shape(_two_variant_suite_store(tmp_path))
    assert for_variant(store.index(), variant) == store.index(where=lambda key: key.variant_id == variant)


def test_an_index_narrowed_to_whole_variants_narrows_the_same(tmp_path: Path) -> None:
    store = _two_variant_suite_store(tmp_path)
    both = store.index(where=lambda key: key.variant_id in {"a", "b"})
    assert for_variant(both, "a") == store.index(where=lambda key: key.variant_id == "a")


def test_the_fast_path_reads_only_the_grades_beside_the_rows_file(
    store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second reindex over an unchanged store reads `rows.jsonl` and each key's `grades.jsonl`,
    nothing else."""
    for key in (KEY_A, KEY_B):
        store.write_execution(key, execution_for(key))
        store.append_grade(key, factories.grade())
        store.append_row(key)
    store.reindex()
    assert sorted(_names_read_by_a_reindex(store, monkeypatch)) == ["grades.jsonl", "grades.jsonl", "rows.jsonl"]


def test_two_variants_carry_the_experiment_statistics(tmp_path: Path) -> None:
    keys = [
        ReplicateKey(variant_id=variant, task_id=task, replicate=0) for variant in ("a", "b") for task in ("t1", "t2")
    ]
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(*keys))
    scores = {("a", "t1"): 0.9, ("a", "t2"): 0.8, ("b", "t1"): 0.2, ("b", "t2"): 0.3}
    for key in keys:
        store.write_execution(key, execution_for(key))
        store.append_grade(key, factories.grade(weighted_score=Measured(value=scores[key.variant_id, key.task_id])))
        store.append_row(key)
    index = store.reindex()
    experiment = index.tallies.experiment
    assert experiment is not None
    assert [(c.task_id, c.best_variant) for c in experiment.tasks] == [("t1", "a"), ("t2", "a")]
    assert experiment.tasks[0].per_variant_scores == {"a": [0.9], "b": [0.2]}
    assert experiment.welch_p_value is not None
    assert all(tally.suite is None for tally in index.tallies.by_suite.values())


def test_a_narrowed_index_has_no_experiment_statistics(tmp_path: Path) -> None:
    keys = [
        ReplicateKey(variant_id=variant, task_id=task, replicate=0) for variant in ("a", "b") for task in ("t1", "t2")
    ]
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(*keys))
    for key in keys:
        store.write_execution(key, execution_for(key))
        store.append_grade(key, factories.grade(weighted_score=Measured(value=0.5 if key.variant_id == "a" else 0.1)))
    full = store.index().tallies.experiment
    assert full is not None
    assert store.index(where=lambda key: key.variant_id in {"a"}).tallies.experiment is None
    assert store.index(where=lambda key: key.variant_id in {"a", "b"}).tallies.experiment == full


def test_a_task_one_variant_infra_errored_is_stored_as_not_compared(tmp_path: Path) -> None:
    keys = [
        ReplicateKey(variant_id=variant, task_id=task, replicate=0) for variant in ("a", "b") for task in ("t1", "t2")
    ]
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(*keys))
    infra = ExecutionError(
        category=ErrorCategory.AGENT_CRASH, boundary=FailureBoundary.PROVIDER, message="the provider refused"
    )
    for key in keys:
        if (key.variant_id, key.task_id) == ("b", "t2"):
            store.write_execution(key, execution_for(key, outcome=Outcome.CRASHED, error=infra))
        else:
            store.write_execution(key, execution_for(key))
            store.append_grade(key, factories.grade(weighted_score=Measured(value=0.5)))
        store.append_row(key)
    store.reindex()
    written = _written(store)
    stored = {task["task_id"]: task for task in written["tallies"]["experiment"]["tasks"]}
    assert (stored["t2"]["best_variant"], stored["t2"]["is_tie"], stored["t2"]["score_spread"]) == (None, False, None)
    assert stored["t1"]["best_variant"] == "b"
    assert stored["t1"]["score_spread"] == 0.0
    reread = RunIndex.model_validate(_vnext_part(store))
    assert reread.tallies.experiment is not None
    assert reread.tallies.experiment.tasks[1].best_variant is None


def _written(store: RunStore) -> dict[str, Any]:
    return json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))


def _published(store: RunStore) -> RunIndex:
    """Reindex and publish, as every command that reindexes does: `publish` writes the bridge keys."""
    index = store.reindex()
    publish(store, index)
    return index


def _vnext_part(store: RunStore) -> dict[str, Any]:
    """``run.json`` without the Evalboard bridge keys: the ``RunIndex`` JSON."""
    return {name: value for name, value in _written(store).items() if name not in bridge_keys()}


def test_run_json_carries_every_bridge_key_with_plain_scores(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade(weighted_score=Measured(value=0.5)))
    _published(store)
    written = _written(store)
    assert bridge_keys() <= set(written)
    assert [result["weighted_score"] for result in written["task_results"]] == [0.5, None]
    assert [row["weighted_score"]["kind"] for row in written["rows"]] == ["measured", "unmeasured"]


def test_a_row_carries_the_execute_end_and_a_not_started_row_none(store: RunStore) -> None:
    ended = T0.replace(minute=5)
    store.write_execution(KEY_A, execution_for(KEY_A, ended_at=ended))
    index = _published(store)
    assert [row.ended_at for row in index.rows] == [ended, None]
    assert _written(store)["end_time"] == "2026-03-01T10:05:00Z"


def test_the_environment_comes_from_the_first_executed_replicate(store: RunStore) -> None:
    for key, version in ((KEY_A, "1.0.0"), (KEY_B, "2.0.0")):
        environment = EnvironmentInfo(kind="local", isolation="none", versions=Versions(coder_eval=version))
        store.write_execution(key, execution_for(key, environment=environment))
    _published(store)
    assert _written(store)["framework_version"] == "1.0.0"
    assert _written(store)["environment_info"] == {"coder_eval": "1.0.0"}


def test_a_torn_first_execution_gives_the_next_rows_versions(store: RunStore) -> None:
    for key in (KEY_A, KEY_B):
        environment = EnvironmentInfo(kind="local", isolation="none", versions=Versions(coder_eval="1.0.0"))
        store.write_execution(key, execution_for(key, environment=environment))
    (store.replicate_dir(KEY_A) / EXECUTION_JSON).write_text("{", encoding="utf-8")
    _published(store)
    assert (_written(store)["environment_info"], _written(store)["framework_version"]) == (
        {"coder_eval": "1.0.0"},
        "1.0.0",
    )


def test_reindex_writes_no_bridge_key(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    index = store.reindex()
    assert _written(store) == index.model_dump(mode="json")


def test_write_index_refuses_an_extra_key_that_is_an_index_field(store: RunStore) -> None:
    with pytest.raises(ValueError, match=r"\['rows'\] are RunIndex fields"):
        store.write_index(store.index(), extra={"rows": [], "start_time": None})
    assert not (store.run_dir / RUN_JSON).exists()


def test_the_vnext_part_keeps_today_s_bytes(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A, cost=Cost(usd=1e-05, source="rate_card")))
    index = store.reindex()
    assert '"agent_cost_usd": 0.00001' in index.model_dump_json(indent=2), "the float spelling json.dumps would change"
    assert _JSON_OBJECT.dump_json(_vnext_part(store), indent=2).decode() == index.model_dump_json(indent=2)


def test_export_index_copies_the_run_s_own_run_json(store: RunStore, tmp_path: Path) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.reindex()
    exported = store.export_index(tmp_path / "out")
    assert exported.read_bytes() == (store.run_dir / RUN_JSON).read_bytes()

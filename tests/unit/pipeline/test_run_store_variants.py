"""``index(where=…)`` by variant, the variant folder's reports, the 0.12.7 bridge files and the names
a plan may not use."""

from __future__ import annotations

import json
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import (
    EXPERIMENT_JSON,
    PLAN_JSON,
    REPORT_NAMES,
    ROWS_JSONL,
    RUN_JSON,
    RUN_MD,
    SUITE_JSON,
    VARIANT_HTML,
    VARIANT_JSON,
    VARIANT_MD,
    RunStoreError,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import Measured, ReplicateKey
from coder_eval.schema.records.plan import plan_digest, variant_ids
from coder_eval.schema.records.tally import rollup
from tests import factories
from tests.unit.pipeline.conftest import execution_for, plan_for


KEYS = [ReplicateKey(variant_id=variant, task_id=task, replicate=0) for variant in ("a", "b") for task in ("t1", "t2")]
SCORES = {("a", "t1"): 0.9, ("a", "t2"): 0.8, ("b", "t1"): 0.2, ("b", "t2"): 0.3}
ONLY_A = frozenset({"a"})


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    """Two variants of two tasks; every key but ``b/t2`` executed and graded."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(*KEYS))
    for key in KEYS[:-1]:
        store.write_execution(key, execution_for(key))
        store.append_grade(key, factories.grade(weighted_score=Measured(value=SCORES[key.variant_id, key.task_id])))
    return store


def _of(variants: AbstractSet[str]) -> Callable[[ReplicateKey], bool]:
    """The index narrowing of the variant pages: keep the keys of ``variants``."""
    return lambda key: key.variant_id in variants


def _add_stray_row(store: RunStore, variant_id: str) -> None:
    stray = json.loads((store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()[0])
    stray["key"] = {"variant_id": variant_id, "task_id": "never-planned", "replicate": 0}
    stray["task_id"] = "never-planned"
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(stray) + "\n")


def test_index_without_variants_is_the_whole_run(store: RunStore) -> None:
    assert [row.key for row in store.index().rows] == KEYS
    assert store.index(where=None) == store.index()


def test_index_narrows_rows_to_the_named_variant(store: RunStore) -> None:
    assert [row.key for row in store.index(where=_of(ONLY_A)).rows] == KEYS[:2]


def test_narrowed_tallies_are_composed_over_the_narrowed_rows(store: RunStore) -> None:
    narrowed = store.index(where=_of(ONLY_A))
    assert narrowed.tallies.run == rollup(narrowed.rows)
    assert set(narrowed.tallies.by_variant) == {"a"}


def test_narrowed_run_tally_equals_the_full_by_variant_tally(store: RunStore) -> None:
    full = store.index()
    for variant in variant_ids(store.read_plan()):
        assert store.index(where=_of({variant})).tallies.run == full.tallies.by_variant[variant]
    assert store.index(where=_of({"a", "b"})).tallies == full.tallies


def test_quarantined_keys_are_kept_for_the_named_variant_only(store: RunStore) -> None:
    _add_stray_row(store, "a")
    _add_stray_row(store, "b")
    assert [key.variant_id for key in store.index().quarantined_keys] == ["a", "b"]
    assert [key.variant_id for key in store.index(where=_of(ONLY_A)).quarantined_keys] == ["a"]


def test_a_planned_key_of_another_variant_is_not_quarantined(store: RunStore) -> None:
    assert store.index(where=_of(ONLY_A)).quarantined_keys == []


def test_plan_digest_is_the_full_plans(store: RunStore) -> None:
    assert store.index(where=_of(ONLY_A)).plan_digest == plan_digest(store.read_plan())


def test_an_unknown_variant_gives_an_empty_index(store: RunStore) -> None:
    for variants in (frozenset({"nope"}), frozenset[str]()):
        index = store.index(where=_of(variants))
        assert index.rows == []
        assert index.tallies.run.rows == 0
        assert index.tallies.by_variant == {}


def test_reindex_writes_the_whole_run(store: RunStore) -> None:
    store.index(where=_of(ONLY_A))
    store.reindex()
    written = json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert [ReplicateKey.model_validate(row["key"]) for row in written["rows"]] == KEYS


def test_write_report_with_a_variant_writes_into_the_variant_folder(store: RunStore) -> None:
    path = store.write_report(VARIANT_MD, "# a\n", variant_id="a")
    assert path == store.run_dir / "a" / VARIANT_MD
    assert path.read_text(encoding="utf-8") == "# a\n"


def test_write_report_with_a_variant_makes_the_folder(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(*KEYS))
    assert store.write_report(VARIANT_HTML, "<p>", variant_id="b").is_file()


def test_write_report_with_a_variant_refuses_a_run_report_name(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match="is not a variant report"):
        store.write_report(RUN_MD, "x", variant_id="a")


@pytest.mark.parametrize("variant_id", ["../x", "a/b", ""])
def test_write_report_with_a_variant_refuses_a_traversing_variant_id(store: RunStore, variant_id: str) -> None:
    with pytest.raises(RunStoreError):
        store.write_report(VARIANT_MD, "x", variant_id=variant_id)
    assert not (store.run_dir.parent / "x").exists()


def test_write_report_without_a_variant_refuses_a_variant_name(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match="is not a run report"):
        store.write_report(VARIANT_MD, "x")


@pytest.mark.parametrize("name", sorted(REPORT_NAMES | {PLAN_JSON, ROWS_JSONL, RUN_JSON, EXPERIMENT_JSON}))
def test_write_plan_refuses_a_variant_named_like_a_run_file(tmp_path: Path, name: str) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match="names a run file; rename the variant"):
        store.write_plan(plan_for(ReplicateKey(variant_id=name, task_id="t1", replicate=0)))
    assert not store.run_dir.exists()


@pytest.mark.parametrize("task_id", [VARIANT_MD, f"{VARIANT_HTML}/r1", VARIANT_JSON, f"{VARIANT_JSON}/r1"])
def test_write_plan_refuses_a_task_named_like_a_variant_page(tmp_path: Path, task_id: str) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match="names a variant file; rename the task"):
        store.write_plan(plan_for(ReplicateKey(variant_id="a", task_id=task_id, replicate=0)))
    assert not store.run_dir.exists()


@pytest.mark.parametrize("task_id", [f"s/{SUITE_JSON}", "s/Suite.JSON/x", f"a/b/{SUITE_JSON}"])
def test_write_plan_refuses_a_suite_file_as_a_row(tmp_path: Path, task_id: str) -> None:
    """A dataset task id is ``<suite>/<row>``, and a suite id can hold ``/``: every later segment can collide."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match="names a suite file; rename the task"):
        store.write_plan(plan_for(ReplicateKey(variant_id="a", task_id=task_id, replicate=0)))
    assert not store.run_dir.exists()


def test_a_first_segment_named_suite_json_is_allowed(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(ReplicateKey(variant_id="a", task_id=SUITE_JSON, replicate=0)))
    assert (store.run_dir / PLAN_JSON).is_file()


@pytest.mark.parametrize(
    ("variant_id", "task_id"),
    [
        (RUN_MD.upper(), "t1"),
        ("Plan.JSON", "t1"),
        ("a", VARIANT_MD.title()),
        ("a", "VARIANT.HTML/r1"),
        ("EXPERIMENT.JSON", "t1"),
        ("a", "VARIANT.JSON"),
    ],
)
def test_write_plan_refuses_a_reserved_name_in_any_case(tmp_path: Path, variant_id: str, task_id: str) -> None:
    """A case-insensitive file system (APFS, NTFS) makes ``RUN.MD`` and ``run.md`` one file."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match="rename the"):
        store.write_plan(plan_for(ReplicateKey(variant_id=variant_id, task_id=task_id, replicate=0)))


def test_write_plan_refuses_a_reserved_name_before_the_digest_compare(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match="names a run file"):
        store.write_plan(plan_for(ReplicateKey(variant_id=RUN_MD, task_id="t1", replicate=0)))


@pytest.mark.parametrize(
    ("field", "name"),
    [
        *(
            (field, name)
            for field in ("variant_id", "task_id")
            for name in ("a:b", "con", "Nul.txt", "x.", "x ", "\x01")
        ),
        ("task_id", "a\\b"),
    ],
)
def test_write_plan_refuses_an_id_that_a_host_cannot_hold_as_a_directory(tmp_path: Path, field: str, name: str) -> None:
    """ADR 0004#ids-are-portable-names: the refusal holds on every host."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    key = ReplicateKey.model_validate({"variant_id": "a", "task_id": "t1", "replicate": 0} | {field: name})
    with pytest.raises(RunStoreError, match="that not every host can hold as a directory; rename it"):
        store.write_plan(plan_for(key))
    assert not store.run_dir.exists()


def test_write_plan_refuses_an_unportable_segment_of_a_grouped_task_id(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match=r"task id 'grp/con' segment 'con'"):
        store.write_plan(plan_for(ReplicateKey(variant_id="a", task_id="grp/con", replicate=0)))


@pytest.mark.parametrize(
    ("variant_id", "task_id", "message"),
    [
        ("a", "..", "outside the run directory"),
        ("..", "t1", "outside the run directory"),
        ("a", ".", "outside the run directory"),
        ("a", "a//b", "outside the run directory"),
        ("a", "/a", "outside the run directory"),
        ("a/b", "t1", "cannot contain a path separator"),
        ("a\\b", "t1", "cannot contain a path separator"),
    ],
)
def test_write_plan_refuses_a_key_that_does_not_address_one_directory(
    tmp_path: Path, variant_id: str, task_id: str, message: str
) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    with pytest.raises(RunStoreError, match=message):
        store.write_plan(plan_for(ReplicateKey(variant_id=variant_id, task_id=task_id, replicate=0)))
    assert not (store.run_dir / PLAN_JSON).exists()


@pytest.mark.parametrize("name", ["COM0", "LPT0", "a.b", "console", "grp/a.b"])
def test_write_plan_takes_a_name_that_only_looks_unportable(tmp_path: Path, name: str) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(ReplicateKey(variant_id=name.split("/")[-1], task_id=name, replicate=0)))
    assert (store.run_dir / PLAN_JSON).is_file()


def test_task_report_href_from_variant_is_relative_to_the_variant_folder(store: RunStore) -> None:
    key = KEYS[0]
    assert store.task_report_href(key, from_variant=True) == "t1/00/task.html"
    assert store.task_report_href(key) == "a/t1/00/task.html"


def test_variant_ids_are_in_plan_order_and_unique() -> None:
    keys = [ReplicateKey(variant_id=variant, task_id="t", replicate=n) for n, variant in enumerate("bab")]
    assert variant_ids(plan_for(*keys)) == ("b", "a")


def test_a_rederive_leaves_rows_jsonl_describing_the_rebuilt_rows(store: RunStore) -> None:
    """Every later index (a variant page, `report`) reads the rows a repair rebuilt."""
    stale = json.loads((store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()[-1])
    stale["model_used"] = "stale-model"
    with (store.run_dir / ROWS_JSONL).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(stale) + "\n")
    assert "stale-model" in {row.model_used for row in store.index().rows}
    repaired = store.reindex(rederive=True)
    assert "stale-model" not in {row.model_used for row in repaired.rows}
    assert store.index() == repaired
    assert store.index(where=_of(ONLY_A)).rows == [row for row in repaired.rows if row.key.variant_id == "a"]
    lines = len((store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines())
    store.reindex(rederive=True)
    assert len((store.run_dir / ROWS_JSONL).read_text(encoding="utf-8").splitlines()) == lines, (
        "a row equal to the stored one is not appended"
    )


def test_any_key_filter_narrows_the_rows_and_every_tally(store: RunStore) -> None:
    """`evaluate`'s epilogue narrows to the keys it tried, through the same filter the variant pages use."""
    narrowed = store.index(where=lambda key: key == KEYS[0])
    assert [row.key for row in narrowed.rows] == [KEYS[0]]
    assert narrowed.tallies.run.rows == 1


def test_the_bridge_json_writers_put_each_file_in_its_folder(store: RunStore) -> None:
    view = {"answer": [1, None, "x"]}
    written = [
        (store.write_experiment_json(view), store.run_dir / EXPERIMENT_JSON),
        (store.write_variant_json("b", view), store.run_dir / "b" / VARIANT_JSON),
        (store.write_suite_json("b", "grp/suite", view), store.run_dir / "b" / "grp" / "suite" / SUITE_JSON),
    ]
    for path, expected in written:
        assert path == expected
        assert json.loads(path.read_text(encoding="utf-8")) == view


@pytest.mark.parametrize("suite_id", ["..", "", "a/../../x", "/abs"])
def test_write_suite_json_refuses_a_suite_id_that_climbs(store: RunStore, suite_id: str) -> None:
    with pytest.raises(RunStoreError, match="outside the run directory"):
        store.write_suite_json("a", suite_id, {"x": 1})
    assert not list(store.run_dir.parent.rglob(SUITE_JSON))


def test_a_bridge_json_file_is_redacted(tmp_path: Path) -> None:
    secret = "plain-" + "a" * 30
    store = RunStore(tmp_path / "run", redactor=Redactor.from_environ({"CUSTOM_TOKEN": secret}))
    store.write_plan(plan_for(*KEYS))
    view = {"description": f"the key is {secret}"}
    for path in (
        store.write_experiment_json(view),
        store.write_variant_json("a", view),
        store.write_suite_json("a", "s", view),
    ):
        assert json.loads(path.read_text(encoding="utf-8")) == {"description": f"the key is {REDACTED}"}

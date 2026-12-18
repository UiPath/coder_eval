"""A key never addresses a path outside its run directory.

``variant_id`` and ``task_id`` are unvalidated strings: a dataset row id becomes a ``task_id``
(``schema/inputs/task.py``), and a row id holding ``/`` or ``..`` is ordinary in a real dataset.
The store is the one choke point where the containment has to hold.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import PLAN_JSON, RunStoreError, replicate_dir, suite_dir, variant_dir
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import Identity, PlanRef
from tests import factories


ESCAPES = [
    ("../../..", "escaped"),
    ("default", "../../etc"),
    ("default", ".."),
    ("..", ".."),
    ("default", "a/../../../b"),
]


@pytest.mark.parametrize(("variant_id", "task_id"), ESCAPES, ids=lambda value: value.replace("/", "_"))
def test_a_key_that_escapes_the_run_directory_is_refused(variant_id: str, task_id: str, tmp_path: Path) -> None:
    key = ReplicateKey(variant_id=variant_id, task_id=task_id, replicate=0)
    with pytest.raises(RunStoreError, match="outside the run directory"):
        replicate_dir(tmp_path / "run", key)


def test_an_escaping_key_cannot_be_written_through_the_store(tmp_path: Path) -> None:
    """`write_plan` refuses the key; a stored plan that holds it still writes nothing outside the run."""
    key = ReplicateKey(variant_id="../../..", task_id="escaped", replicate=0)
    store = RunStore(tmp_path / "deep" / "run", redactor=Redactor())
    plan = factories.plan(tasks=[factories.task_plan(key=key)])
    with pytest.raises(RunStoreError, match="outside the run directory"):
        store.write_plan(plan)
    store.run_dir.mkdir(parents=True)
    (store.run_dir / PLAN_JSON).write_text(plan.model_dump_json(), encoding="utf-8")
    record = factories.execution(
        identity=Identity(run_id="r", task_id="escaped", variant_id="../../..", replicate=0),
        plan_ref=PlanRef(task_key=key, plan_digest="0" * 64),
    )

    with pytest.raises(RunStoreError, match="outside the run directory"):
        store.write_execution(key, record)

    assert not (tmp_path / "escaped").exists()
    assert list(tmp_path.glob("**/execution.json")) == []


@pytest.mark.skipif(os.name == "nt", reason="a directory symlink needs privileges on Windows")
def test_a_variant_folder_that_links_outside_is_refused_and_nothing_is_written_there(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=factories.KEY)]))
    (store.run_dir / factories.KEY.variant_id).symlink_to(outside, target_is_directory=True)

    with pytest.raises(RunStoreError, match="outside the run directory"):
        variant_dir(store.run_dir, factories.KEY.variant_id)
    with pytest.raises(RunStoreError, match="outside the run directory"):
        store.write_execution(factories.KEY, factories.execution())

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="a directory symlink needs privileges on Windows")
def test_a_task_folder_that_links_outside_is_refused_for_a_replicate_and_a_suite(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = tmp_path / "run"
    (run_dir / factories.KEY.variant_id).mkdir(parents=True)
    (run_dir / factories.KEY.variant_id / factories.KEY.task_id).symlink_to(outside, target_is_directory=True)

    with pytest.raises(RunStoreError, match="outside the run directory"):
        replicate_dir(run_dir, factories.KEY)
    with pytest.raises(RunStoreError, match="outside the run directory"):
        suite_dir(run_dir, factories.KEY.variant_id, factories.KEY.task_id)


def test_a_record_written_under_another_key_is_refused(tmp_path: Path) -> None:
    """The record's directory and the row it produces must describe one replicate."""
    other = ReplicateKey(variant_id="default", task_id="other", replicate=0)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=factories.KEY), factories.task_plan(key=other)]))

    with pytest.raises(RunStoreError, match="not the key it is written under"):
        store.write_execution(other, factories.execution())


def test_an_ordinary_nested_task_id_is_still_allowed(tmp_path: Path) -> None:
    """A ``/`` in a task id is a grouping, not an escape, and the corpus uses one."""
    key = ReplicateKey(variant_id="default", task_id="skills/smoke", replicate=0)
    directory = replicate_dir(tmp_path / "run", key)
    assert directory == tmp_path / "run" / "default" / "skills" / "smoke" / "00"


def test_every_store_path_for_an_escaping_key_is_refused(tmp_path: Path) -> None:
    key = ReplicateKey(variant_id="default", task_id="../out", replicate=0)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    for path_of in (store.task_log_path, store.grade_log_path, store.stream_path, store.artifacts_dir):
        with pytest.raises(RunStoreError, match="outside the run directory"):
            path_of(key)


def test_a_variant_id_with_a_separator_is_refused(tmp_path: Path) -> None:
    """Two keys must not address one directory: ``("a/b", "c")`` and ``("a", "b/c")`` would."""
    key = ReplicateKey(variant_id="a/b", task_id="c", replicate=0)
    with pytest.raises(RunStoreError, match="cannot contain a path separator"):
        replicate_dir(tmp_path / "run", key)


def test_a_nested_task_id_is_still_allowed(tmp_path: Path) -> None:
    """Dataset fan-out writes ``<task>/<row>``, so a task id groups where a variant id cannot."""
    key = ReplicateKey(variant_id="default", task_id="dataset-example/alpha", replicate=0)
    assert replicate_dir(tmp_path / "run", key).parts[-3:] == ("dataset-example", "alpha", "00")


def test_a_symlinked_source_is_copied_as_a_link_not_as_its_target(tmp_path: Path) -> None:
    """``migrate`` reads a run directory it did not write, so a link must not pull in its target."""
    secret = tmp_path / "secret"
    secret.write_text("a private key", encoding="utf-8")
    source = tmp_path / "artifacts"
    source.mkdir()
    (source / "link").symlink_to(secret)

    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=factories.KEY)]))
    store.copy_into(store.artifacts_dir(factories.KEY), source)

    copied = store.artifacts_dir(factories.KEY) / "link"
    assert copied.is_symlink()
    assert not copied.resolve().is_relative_to(store.run_dir)


def test_a_copy_aimed_outside_the_run_directory_is_refused(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    source = tmp_path / "source"
    source.write_text("x", encoding="utf-8")
    with pytest.raises(RunStoreError, match="is not inside"):
        store.copy_into(tmp_path / "run" / ".." / "escaped", source)

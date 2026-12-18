"""`publish`: `run.md` always, JUnit on request, one read per executed replicate, and a page that
fails to render is logged and reported while the rest is still written."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as SafeET
import pytest

import coder_eval.reports.publish as publish_module
from coder_eval.kernel.errors import execution_error
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import (
    EXECUTION_JSON,
    EXPERIMENT_JSON,
    JUNIT_XML,
    RUN_HTML,
    RUN_JSON,
    RUN_MD,
    TASK_JSON,
    VARIANT_HTML,
    VARIANT_JSON,
    VARIANT_MD,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import loaded
from coder_eval.reports.publish import publish, publish_pages
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.execution import EnvironmentInfo, Versions
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RunIndex
from coder_eval.schema.records.plan import Plan
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for, plan_for


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    """Two planned replicates; only ``KEY_A`` executed and was graded."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A, KEY_B))
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    return store


def test_it_writes_run_md_and_no_junit_unless_asked(store: RunStore) -> None:
    published = publish(store, store.reindex())
    assert published.failures == ()
    assert (store.run_dir / RUN_MD).read_text(encoding="utf-8") == published.run_md
    task_page = store.run_dir / store.task_report_href(KEY_A)
    task_json = store.replicate_dir(KEY_A) / TASK_JSON
    variant = store.run_dir / KEY_A.variant_id
    assert set(published.written) == {
        store.run_dir / RUN_MD,
        store.run_dir / RUN_HTML,
        store.run_dir / RUN_JSON,
        task_page,
        task_json,
        variant / VARIANT_MD,
        variant / VARIANT_HTML,
        store.run_dir / EXPERIMENT_JSON,
        variant / VARIANT_JSON,
    }
    assert not (store.run_dir / JUNIT_XML).exists()


def test_publish_pages_writes_no_rollups(store: RunStore) -> None:
    published = publish_pages(store, store.reindex())
    assert not (store.run_dir / EXPERIMENT_JSON).exists()
    assert not (store.run_dir / KEY_A.variant_id / VARIANT_JSON).exists()
    assert not [path for path in published.written if path.name in {EXPERIMENT_JSON, VARIANT_JSON}]


def test_a_rollup_that_fails_to_build_is_one_failure_line_and_run_json_stays(
    store: RunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> object:
        raise RuntimeError("fold exploded")

    monkeypatch.setattr(publish_module, "legacy_rollups", broken)
    with caplog.at_level(logging.WARNING, logger="coder_eval.reports.publish"):
        published = publish(store, store.reindex())
    assert published.failures == ("could not build the 0.12.7 roll-ups: RuntimeError: fold exploded",)
    assert len([r for r in caplog.records if r.exc_info]) == 1
    assert store.run_dir / RUN_JSON in published.written
    assert "task_results" in json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert not (store.run_dir / EXPERIMENT_JSON).exists()


def test_a_rollup_that_fails_to_write_is_one_failure_line_and_the_others_are_written(
    store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_only(*_: object) -> Path:
        raise PermissionError("read-only variant")

    monkeypatch.setattr(store, "write_variant_json", read_only)
    published = publish(store, store.reindex())
    assert published.failures == (
        f"could not write {KEY_A.variant_id}/{VARIANT_JSON}: PermissionError: read-only variant",
    )
    assert {store.run_dir / RUN_JSON, store.run_dir / EXPERIMENT_JSON} <= set(published.written)
    experiment = json.loads((store.run_dir / EXPERIMENT_JSON).read_text(encoding="utf-8"))
    assert list(experiment["variant_aggregates"]) == [KEY_A.variant_id]


def test_a_failed_run_json_still_writes_the_rollups(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def read_only(*_: object, **__: object) -> Path:
        raise PermissionError("read-only run")

    index = store.reindex()
    monkeypatch.setattr(store, "write_index", read_only)
    published = publish(store, index)
    assert published.failures == ("could not write run.json: PermissionError: read-only run",)
    assert store.run_dir / EXPERIMENT_JSON in published.written


def test_publish_writes_the_bridge_keys_beside_the_index_and_publish_pages_does_not(store: RunStore) -> None:
    index = store.reindex()
    publish_pages(store, index)
    assert json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8")) == index.model_dump(mode="json")
    publish(store, index)
    written = json.loads((store.run_dir / RUN_JSON).read_text(encoding="utf-8"))
    assert set(index.model_dump(mode="json")) | {"start_time", "task_results", "framework_version"} <= set(written)
    assert [result["task_id"] for result in written["task_results"]] == [row.task_id for row in index.rows]


def test_it_writes_junit_to_the_named_path(store: RunStore, tmp_path: Path) -> None:
    target = tmp_path / "out" / "junit.xml"
    published = publish(store, store.reindex(), junit_xml=target)
    assert target in published.written
    root = SafeET.fromstring(target.read_text(encoding="utf-8"))
    assert root.get("tests") == "2"


def test_a_failing_renderer_is_logged_per_page_and_the_other_pages_are_written(
    store: RunStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> str:
        raise RuntimeError("template exploded")

    monkeypatch.setattr(publish_module, "render_run_md", broken)
    with caplog.at_level(logging.WARNING, logger="coder_eval.reports.publish"):
        published = publish(store, store.reindex(), junit_xml=tmp_path / "junit.xml")
    assert published.run_md is None
    assert published.failures == (
        "could not write run.md: RuntimeError: template exploded",
        f"could not write {KEY_A.variant_id}/{VARIANT_MD}: RuntimeError: template exploded",
    )
    assert len([r for r in caplog.records if r.exc_info]) == 2
    assert (tmp_path / "junit.xml").exists()
    assert not (store.run_dir / RUN_MD).exists()
    assert (store.run_dir / KEY_A.variant_id / VARIANT_HTML).exists()


def test_loaded_reads_each_executed_row_once_and_never_a_not_started_one(
    store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = store.reindex()
    reads: list[object] = []
    real = store.load

    def counting(key: object) -> object:
        reads.append(key)
        return real(key)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "load", counting)
    assert [row.key for row, _ in loaded(store, index)] == [KEY_A]
    assert reads == [KEY_A]


def test_formats_md_writes_no_html(store: RunStore) -> None:
    published = publish(store, store.reindex(), formats=frozenset({"md"}))
    assert published.written == (
        store.replicate_dir(KEY_A) / TASK_JSON,
        store.run_dir / RUN_MD,
        store.run_dir / KEY_A.variant_id / VARIANT_MD,
        store.run_dir / RUN_JSON,
        store.run_dir / EXPERIMENT_JSON,
        store.run_dir / KEY_A.variant_id / VARIANT_JSON,
    )
    assert not (store.run_dir / RUN_HTML).exists()
    assert not (store.run_dir / store.task_report_href(KEY_A)).exists()


def test_a_task_page_render_failure_is_logged_and_others_are_written(
    store: RunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> str:
        raise RuntimeError("task page exploded")

    monkeypatch.setattr(publish_module, "render_task_html", broken)
    with caplog.at_level(logging.WARNING, logger="coder_eval.reports.publish"):
        published = publish(store, store.reindex())
    href = store.task_report_href(KEY_A)
    assert published.failures == (f"could not write {href}: RuntimeError: task page exploded",)
    assert len([r for r in caplog.records if r.exc_info]) == 1
    assert not (store.run_dir / href).exists()
    variant = store.run_dir / KEY_A.variant_id
    assert set(published.written) == {
        store.run_dir / RUN_MD,
        store.run_dir / RUN_HTML,
        store.run_dir / RUN_JSON,
        store.replicate_dir(KEY_A) / TASK_JSON,
        variant / VARIANT_MD,
        variant / VARIANT_HTML,
        store.run_dir / EXPERIMENT_JSON,
        variant / VARIANT_JSON,
    }
    assert "task.html" not in (store.run_dir / RUN_HTML).read_text(encoding="utf-8"), "no link to a page not written"
    assert "task.html" not in (variant / VARIANT_HTML).read_text(encoding="utf-8"), "no link to a page not written"


def test_junit_is_exported_even_when_the_run_view_cannot_be_built(
    store: RunStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> object:
        raise RuntimeError("view exploded")

    monkeypatch.setattr(publish_module, "run_view", broken)
    target = tmp_path / "junit.xml"
    published = publish(store, store.reindex(), junit_xml=target)
    assert target in published.written
    assert published.failures == (
        "could not build the run view: RuntimeError: view exploded",
        f"could not build the {KEY_A.variant_id} view: RuntimeError: view exploded",
    )


def test_it_writes_task_json_for_each_executed_replicate(store: RunStore) -> None:
    """The Evalboard bridge: the file is `task_json_view` of the stored records."""
    publish(store, store.reindex())
    replicate = store.load(KEY_A)
    assert replicate.execution is not None
    expected = task_json_view(replicate)
    written = json.loads((store.replicate_dir(KEY_A) / TASK_JSON).read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(expected))
    assert not (store.replicate_dir(KEY_B) / TASK_JSON).exists()


def test_a_torn_execution_record_gets_no_task_json_and_no_failure(store: RunStore) -> None:
    index = store.reindex()
    (store.replicate_dir(KEY_A) / EXECUTION_JSON).write_text("{", encoding="utf-8")
    published = publish(store, index, formats=frozenset({"md"}))
    assert not (store.replicate_dir(KEY_A) / TASK_JSON).exists()
    assert not [failure for failure in published.failures if TASK_JSON in failure]


def test_a_task_json_that_cannot_be_projected_is_one_failure_line(
    store: RunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> object:
        raise RuntimeError("view exploded")

    monkeypatch.setattr(publish_module, "task_json_view", broken)
    with caplog.at_level(logging.WARNING, logger="coder_eval.reports.publish"):
        published = publish(store, store.reindex())
    label = (store.replicate_dir(KEY_A) / TASK_JSON).relative_to(store.run_dir).as_posix()
    assert published.failures == (f"could not write {label}: RuntimeError: view exploded",)
    assert len([r for r in caplog.records if r.exc_info]) == 1
    assert (store.run_dir / RUN_MD).is_file()
    assert (store.run_dir / store.task_report_href(KEY_A)).is_file()


def test_task_json_is_redacted(tmp_path: Path) -> None:
    """The plan is written unredacted, so its text reaches the view as it is; the store redacts it.

    The plan was written under a shell that did not hold the value; the publishing shell does.
    """
    secret = "plain-" + "a" * 30
    RunStore(tmp_path / "run", redactor=Redactor()).write_plan(
        factories.plan(tasks=[factories.task_plan(key=KEY_A, load_error=f"the key is {secret}")])
    )
    store = RunStore(tmp_path / "run", redactor=Redactor.from_environ({"CUSTOM_TOKEN": secret}))
    store.write_execution(KEY_A, execution_for(KEY_A))
    publish(store, store.reindex())
    written = json.loads((store.replicate_dir(KEY_A) / TASK_JSON).read_text(encoding="utf-8"))
    assert written["task_description"] == f"the key is {REDACTED}"


def test_a_second_publish_rewrites_task_json_with_the_newest_grade(store: RunStore) -> None:
    publish(store, store.reindex())
    store.append_grade(KEY_A, factories.grade(verdict="FAIL"))
    publish(store, store.reindex())
    written = json.loads((store.replicate_dir(KEY_A) / TASK_JSON).read_text(encoding="utf-8"))
    assert written["final_status"] == "FAILURE"


@pytest.mark.parametrize(
    "second",
    [Versions(coder_eval="0.20.0"), Versions()],
    ids=["the-second-row-recorded-versions", "no-row-recorded-any"],
)
def test_the_versions_are_the_first_rows_that_recorded_any(tmp_path: Path, second: Versions) -> None:
    """A refused first row records no versions, so the run's come from the next row that did."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(KEY_A, KEY_B))
    refused = execution_error(outcome=Outcome.REFUSED, message="refused")
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=Outcome.REFUSED, error=refused))
    environment = EnvironmentInfo(kind="local", isolation="none", versions=second)
    store.write_execution(KEY_B, execution_for(KEY_B, environment=environment))
    assert publish_pages(store, store.reindex()).versions == second


def test_the_bridge_reads_each_rows_last_grade_in_row_order(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    last = factories.grade(duration_ms=250.0)
    store.append_grade(KEY_A, last)
    seen: list[object] = []
    real = publish_module.bridge_fields

    def spy(index: RunIndex, plan: Plan, grades: Sequence[Grade | None], versions: Versions | None) -> dict[str, Any]:
        seen.append(grades)
        return real(index, plan, grades, versions)

    monkeypatch.setattr(publish_module, "bridge_fields", spy)
    publish(store, store.reindex())
    assert seen == [(last, None)]


def test_a_bridge_that_cannot_be_written_is_one_failure_line(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def read_only(*_: object, **__: object) -> Path:
        raise PermissionError("read-only run")

    index = store.reindex()
    monkeypatch.setattr(store, "write_index", read_only)
    published = publish(store, index)
    assert published.failures == ("could not write run.json: PermissionError: read-only run",)
    assert store.run_dir / RUN_JSON not in published.written
    assert store.run_dir / RUN_MD in published.written


def test_no_bridge_is_written_when_the_replicates_cannot_be_read(
    store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*_: object) -> object:
        raise OSError("disk gone")

    index = store.reindex()
    monkeypatch.setattr(publish_module, "loaded", unreadable)
    published = publish(store, index)
    assert published.failures == ("could not read the replicates: OSError: disk gone",)
    assert (published.grades, published.written) == (None, ())

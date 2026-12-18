"""The variant pages: `publish` writes ``<variant>/variant.md`` and ``variant.html`` per variant.

The page is the run page over the variant's narrowed index (ADR 0016).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import coder_eval.reports.publish as publish_module
from coder_eval.cli.report_command import _variant_markdown
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import RUN_HTML, RUN_MD, TASK_HTML, VARIANT_HTML, VARIANT_MD, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import ReplicateExtract, extracts
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.publish import publish, publish_variants
from coder_eval.reports.run_view import RunView, run_view
from coder_eval.reports.templating import task_link
from coder_eval.schema.records.common import Measured, ReplicateKey
from coder_eval.schema.records.index import RunIndex
from coder_eval.schema.records.plan import Plan
from tests import factories
from tests.unit.pipeline.conftest import execution_for


KEY_A = ReplicateKey(variant_id="a", task_id="t1", replicate=0)
KEY_B = ReplicateKey(variant_id="b", task_id="t1", replicate=0)
EXPERIMENT = "model-comparison"
DESCRIPTION = "Compare two prompts"


def _store(tmp_path: Path, *keys: ReplicateKey, description: str | None = DESCRIPTION) -> RunStore:
    """Every key executed; each variant's score differs, so the run has experiment statistics."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    plan = factories.plan(
        experiment_id=EXPERIMENT,
        experiment_description=description,
        tasks=[factories.task_plan(key=key) for key in keys],
    )
    store.write_plan(plan)
    for n, key in enumerate(keys):
        store.write_execution(key, execution_for(key))
        store.append_grade(key, factories.grade(weighted_score=Measured(value=0.9 / (n + 1))))
    return store


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    return _store(tmp_path, KEY_A, KEY_B)


def _page(store: RunStore, variant_id: str, name: str) -> str:
    return (store.run_dir / variant_id / name).read_text(encoding="utf-8")


def test_publish_writes_a_page_pair_per_variant(store: RunStore) -> None:
    published = publish(store, store.reindex())
    assert published.failures == ()
    for variant_id in ("a", "b"):
        for name in (VARIANT_MD, VARIANT_HTML):
            assert store.run_dir / variant_id / name in published.written
            assert (store.run_dir / variant_id / name).is_file()


def test_variant_md_header_names_the_variant_and_the_experiment(store: RunStore) -> None:
    publish(store, store.reindex())
    page = _page(store, "a", VARIANT_MD)
    assert page.startswith(f"# Variant Report: a\n\n**Experiment**: {EXPERIMENT}\n**Description**: {DESCRIPTION}\n\n")
    assert "## Summary" in page
    assert "Pass Rate" in page
    assert "Task Details" in page


def test_variant_md_has_description_only_when_the_plan_has_one(tmp_path: Path) -> None:
    store = _store(tmp_path, KEY_A, description=None)
    publish(store, store.reindex())
    page = _page(store, "a", VARIANT_MD)
    assert page.startswith(f"# Variant Report: a\n\n**Experiment**: {EXPERIMENT}\n\n**Run ID**")
    assert "**Description**" not in page


def test_variant_md_counts_only_the_variants_rows(tmp_path: Path) -> None:
    store = _store(tmp_path, KEY_A, KEY_A.model_copy(update={"replicate": 1}), KEY_B)
    publish(store, store.reindex())
    assert "- **Total Tasks**: 2\n" in _page(store, "a", VARIANT_MD)
    assert "- **Total Tasks**: 1\n" in _page(store, "b", VARIANT_MD)
    assert "- **Total Tasks**: 3\n" in (store.run_dir / RUN_MD).read_text(encoding="utf-8")


def test_variant_page_has_no_experiment_report(store: RunStore) -> None:
    publish(store, store.reindex())
    assert "Experiment Report" in (store.run_dir / RUN_MD).read_text(encoding="utf-8")
    assert "Experiment Report" in (store.run_dir / RUN_HTML).read_text(encoding="utf-8")
    for variant_id in ("a", "b"):
        for name in (VARIANT_MD, VARIANT_HTML):
            assert "Experiment Report" not in _page(store, variant_id, name)


def _rebased(store: RunStore, pulled: tuple[ReplicateExtract, ...], variant_id: str) -> list[ReplicateExtract]:
    return [
        ReplicateExtract(**{**vars(e), "href": task_link(store.task_report_href(e.key, from_variant=True))})
        for e in pulled
        if e.key.variant_id == variant_id
    ]


def _after_run_id(text: str) -> str:
    return text[text.index("**Run ID**") :]


def test_variant_md_body_equals_the_run_page_over_the_narrowed_index(store: RunStore) -> None:
    """The whole page but its header block is the run template over the same narrowed index."""
    publish(store, store.reindex())
    plan: Plan = store.read_plan()
    narrowed = store.index(where=lambda key: key.variant_id in {"a"})
    view: RunView = run_view(narrowed, _rebased(store, extracts(store, store.index()), "a"), plan=plan)
    expected = render_run_md(view)
    page = _page(store, "a", VARIANT_MD)
    assert expected.startswith("# Evaluation Run Report\n\n**Run ID**")
    assert page.startswith("# Variant Report: a\n")
    assert _after_run_id(page) == _after_run_id(expected)


def test_variant_html_links_are_relative_to_the_variant_folder(store: RunStore) -> None:
    publish(store, store.reindex())
    page = _page(store, "a", VARIANT_HTML)
    assert f'href="./t1/00/{TASK_HTML}"' in page
    assert f'href="./a/t1/00/{TASK_HTML}"' not in page
    assert (store.run_dir / "a" / "t1" / "00" / TASK_HTML).is_file()


def test_a_hostile_variant_id_is_escaped_in_the_variant_html(tmp_path: Path) -> None:
    hostile = ReplicateKey(variant_id="a&b'c", task_id="t1", replicate=0)
    store = _store(tmp_path, hostile)
    published = publish(store, store.reindex())
    assert published.failures == ()
    page = _page(store, hostile.variant_id, VARIANT_HTML)
    assert "a&amp;b&#39;c" in page
    assert "a&b'c" not in page


def test_a_failing_variant_view_is_one_failure_and_the_rest_is_written(
    store: RunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = publish_module.variant_view

    def broken_for_a(store: RunStore, plan: Plan, index: RunIndex, variant_id: str, pulled: object) -> RunView:
        if variant_id == "a":
            raise RuntimeError("view exploded")
        return real(store, plan, index, variant_id, pulled)  # type: ignore[arg-type]

    monkeypatch.setattr(publish_module, "variant_view", broken_for_a)
    with caplog.at_level(logging.WARNING, logger="coder_eval.reports.publish"):
        published = publish(store, store.reindex())
    assert published.failures == ("could not build the a view: RuntimeError: view exploded",)
    assert len([r for r in caplog.records if r.exc_info]) == 1
    for path in (
        store.run_dir / RUN_MD,
        store.run_dir / RUN_HTML,
        *(store.run_dir / "b" / n for n in (VARIANT_MD, VARIANT_HTML)),
    ):
        assert path.is_file()
    assert not (store.run_dir / "a" / VARIANT_MD).exists()


def test_publish_variants_writes_only_the_named_variants(store: RunStore) -> None:
    store.reindex()
    published = publish_variants(store, ["a"], formats=frozenset({"html"}))
    assert published.failures == ()
    assert published.run_md is None
    assert published.written == (store.run_dir / "a" / VARIANT_HTML,)
    assert not (store.run_dir / RUN_MD).exists()
    assert not (store.run_dir / RUN_HTML).exists()
    assert not (store.run_dir / "a" / VARIANT_MD).exists()
    assert list((store.run_dir / "a").rglob(TASK_HTML)) == []
    assert not (store.run_dir / "b" / VARIANT_HTML).exists()


def test_publish_html_only_writes_no_variant_md(store: RunStore) -> None:
    publish(store, store.reindex(), formats=frozenset({"html"}))
    assert (store.run_dir / "a" / VARIANT_HTML).is_file()
    assert not (store.run_dir / "a" / VARIANT_MD).exists()


def test_publish_md_only_writes_no_variant_html(store: RunStore) -> None:
    publish(store, store.reindex(), formats=frozenset({"md"}))
    assert (store.run_dir / "a" / VARIANT_MD).is_file()
    assert not (store.run_dir / "a" / VARIANT_HTML).exists()


def test_run_md_is_unchanged_by_the_variant_pages(store: RunStore) -> None:
    index = store.reindex()
    publish(store, index)
    expected = render_run_md(run_view(index, extracts(store, index), plan=store.read_plan()))
    assert (store.run_dir / RUN_MD).read_text(encoding="utf-8") == expected


def test_a_variant_with_no_executed_row_still_gets_its_page(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(factories.plan(tasks=[factories.task_plan(key=key) for key in (KEY_A, KEY_B)]))
    store.write_execution(KEY_A, execution_for(KEY_A))
    published = publish(store, store.reindex())
    assert published.failures == ()
    assert "- **Total Tasks**: 1\n" in _page(store, "b", VARIANT_MD)


def test_an_unreadable_plan_is_a_failure_line_never_an_exception(
    store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = store.reindex()

    def broken() -> Plan:
        raise RunStoreError("plan.json is gone")

    monkeypatch.setattr(store, "read_plan", broken)
    assert publish_variants(store, ["a"]).failures == (
        "could not read the variant replicates: RunStoreError: plan.json is gone",
    )
    assert publish(store, index).failures == ("could not read the replicates: RunStoreError: plan.json is gone",)


def test_publish_reads_the_variant_ids_under_attempt(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    index = store.reindex()
    monkeypatch.setattr(publish_module, "variant_ids", _raise_plan_is_gone)
    published = publish(store, index)
    assert published.failures == ("could not read the variant ids: RunStoreError: plan.json is gone",)
    assert (store.run_dir / RUN_MD).is_file()


def _raise_plan_is_gone(*_: object) -> tuple[str, ...]:
    raise RunStoreError("plan.json is gone")


def test_publish_variants_links_only_the_task_pages_that_exist(store: RunStore) -> None:
    store.reindex()
    publish_variants(store, ["a"], formats=frozenset({"html"}))
    assert TASK_HTML not in _page(store, "a", VARIANT_HTML), "no link to a task page that was never written"
    publish(store, store.index(), formats=frozenset({"html"}))
    publish_variants(store, ["a"], formats=frozenset({"html"}))
    assert f'href="./t1/00/{TASK_HTML}"' in _page(store, "a", VARIANT_HTML)


def test_report_variant_markdown_reads_the_index_once(store: RunStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each variant page narrows the one index in memory (`for_variant`), not by a store read per variant."""
    store.reindex()
    reads: list[object] = []
    real = RunStore.index

    def counted(self: RunStore, *args: object, **kwargs: object) -> RunIndex:
        reads.append(kwargs.get("where"))
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(RunStore, "index", counted)
    _variant_markdown(store, ("a", "b"), store.run_dir.parent / "variants.md")
    assert len(reads) == 1
    text = (store.run_dir.parent / "variants.md").read_text(encoding="utf-8")
    assert text.count("# Variant Report: ") == 2

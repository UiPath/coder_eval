"""Write a run's renderings after a command has reindexed it.

Every command that reindexes calls `publish`: `publish_pages`, then the Evalboard bridge keys of
``run.json`` through `RunStore.write_index`. `report` calls `publish_pages` alone and writes no
``run.json``. A page that fails to render is logged and reported back, and never changes the
command's exit code: the records are the result, a page is a view of them. While the Evalboard
bridge is on, each executed replicate also gets a ``task.json`` (`task_json_view`), whatever the
formats, and `publish` writes the 0.12.7 ``experiment.json``, ``<variant>/variant.json`` and
``<variant>/<suite>/suite.json`` (`legacy_rollups`) after ``run.json``. Each variant of the plan
gets ``<variant>/variant.md`` and ``variant.html``: the run page over the index narrowed to it.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from coder_eval.grading.suite import for_variant
from coder_eval.pipeline.legacy.bridge import bridge_fields
from coder_eval.pipeline.legacy.compat import task_json_view
from coder_eval.pipeline.legacy.rollups import legacy_rollups
from coder_eval.pipeline.run_layout import (
    EXPERIMENT_JSON,
    RUN_HTML,
    RUN_JSON,
    RUN_MD,
    SUITE_JSON,
    TASK_JSON,
    VARIANT_HTML,
    VARIANT_JSON,
    VARIANT_MD,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.reports.extract import ReplicateExtract, extracts, last_grades, loaded, replicate_extract
from coder_eval.reports.html import render_run_html, render_task_html
from coder_eval.reports.junit import render_junit
from coder_eval.reports.markdown import render_run_md
from coder_eval.reports.run_view import RunView, run_view
from coder_eval.reports.task_view import task_view
from coder_eval.reports.templating import task_link
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import Versions
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan, variant_ids
from coder_eval.schema.records.replicate import Replicate


logger = logging.getLogger(__name__)

type Format = Literal["md", "html"]
ALL_FORMATS: frozenset[Format] = frozenset({"md", "html"})


@dataclass(frozen=True)
class Published:
    """What a publish did: the `run.md` text (``None`` when not written), every file it wrote, and
    one line per failure. `publish_variants` writes no `run.md`, so its ``run_md`` is ``None``.

    ``grades`` holds each row's last grade, aligned to ``index.rows`` (``None`` for a row with no
    grade), and is ``None`` when the replicates could not be read; ``versions`` is the versions of
    the first execution that recorded any, else the first executed replicate's.
    """

    run_md: str | None
    written: tuple[Path, ...]
    failures: tuple[str, ...]
    grades: tuple[Grade | None, ...] | None = None
    versions: Versions | None = None


def publish(
    store: RunStore, index: RunIndex, *, junit_xml: Path | None = None, formats: frozenset[Format] = ALL_FORMATS
) -> Published:
    """`publish_pages`, then ``run.json`` with the Evalboard bridge keys beside the index, then the
    0.12.7 roll-up files.

    The bridge needs the replicates' last grades; when they could not be read none of it is written,
    and `publish_pages` already named that failure. Each bridge file is its own failure line.
    """
    published = publish_pages(store, index, junit_xml=junit_xml, formats=formats)
    grades = published.grades
    if grades is None:
        return published
    failures: list[str] = []
    bridge = functools.partial(_write_bridge, store, index, grades, published.versions)
    written = [path] if (path := _attempt(RUN_JSON, bridge, failures)) is not None else []
    written.extend(_write_rollups(store, index, grades, failures))
    return dataclasses.replace(
        published, written=(*published.written, *written), failures=(*published.failures, *failures)
    )


def publish_pages(
    store: RunStore, index: RunIndex, *, junit_xml: Path | None = None, formats: frozenset[Format] = ALL_FORMATS
) -> Published:
    """Write `run.md`, the HTML pages and every variant's pages into the run, and the JUnit
    document to ``junit_xml``; no ``run.json``.

    One pass over the executed replicates writes each `task.html` and keeps the replicate's
    extract; `formats` narrows the pages (``report -f html`` writes only the HTML). Each
    executed replicate's ``task.json`` is written whatever `formats` is, and is in ``written``.
    ``versions`` is the versions of the first execution that recorded any, else the first
    executed replicate's.
    """
    failures: list[str] = []
    written: list[Path] = []
    row_versions: list[Versions | None] = []
    pulled = _attempt(
        "the replicates",
        lambda: tuple(_one_pass(store, index, formats, written, failures, row_versions)),
        failures,
        verb="read",
    )
    if pulled is None:
        return Published(run_md=None, written=tuple(written), failures=tuple(failures))
    if junit_xml is not None:
        export = functools.partial(_export_junit, store, index, pulled, junit_xml)
        if (path := _attempt(str(junit_xml), export, failures)) is not None:
            written.append(path)
    view = _attempt("the run view", functools.partial(_run_page_view, store, index, pulled), failures, verb="build")
    texts: dict[str, str | None] = {}
    for page, name, render in (("md", RUN_MD, render_run_md), ("html", RUN_HTML, render_run_html)):
        if page in formats and view is not None:
            texts[name] = _attempt(name, functools.partial(_render_page, store, name, render, view), failures)
            if texts[name] is not None:
                written.append(store.run_dir / name)
    ids = _attempt("the variant ids", lambda: variant_ids(store.read_plan()), failures, verb="read")
    variants = publish_variants(store, ids or (), formats=formats, index=index, pulled=pulled)
    last = last_grades(pulled)
    return Published(
        run_md=texts.get(RUN_MD),
        written=(*written, *variants.written),
        failures=(*failures, *variants.failures),
        grades=tuple(last.get(row.key) for row in index.rows),
        versions=next(
            (v for v in row_versions if v is not None and v != Versions()), row_versions[0] if row_versions else None
        ),
    )


def run_md_text(store: RunStore, index: RunIndex, pulled: Sequence[ReplicateExtract]) -> str:
    """``run.md`` over ``index`` and its replicates' extracts, as `publish_pages` writes it."""
    return render_run_md(_run_page_view(store, index, pulled))


def junit_text(store: RunStore, index: RunIndex, pulled: Sequence[ReplicateExtract]) -> str:
    """The JUnit document over ``index``, each row's last grade read from its extract."""
    return render_junit(index, store.read_plan(), last_grades(pulled))


def variant_md_text(
    store: RunStore, plan: Plan, index: RunIndex, variant_id: str, pulled: Sequence[ReplicateExtract]
) -> str:
    """``<variant>/variant.md`` over ``index`` narrowed to ``variant_id``, as `publish_variants` writes it."""
    return render_run_md(variant_view(store, plan, index, variant_id, pulled))


def _run_page_view(store: RunStore, index: RunIndex, pulled: Sequence[ReplicateExtract]) -> RunView:
    return run_view(index, pulled, plan=store.read_plan())


def publish_variants(
    store: RunStore,
    ids: Sequence[str],
    *,
    formats: frozenset[Format] = ALL_FORMATS,
    index: RunIndex | None = None,
    pulled: Sequence[ReplicateExtract] | None = None,
) -> Published:
    """Write ``<variant>/variant.md`` and ``variant.html`` for each variant in ``ids``, in order.

    ``index`` and ``pulled`` are `publish_pages`'s index and the extracts of its one pass; without
    them the named variants' index and replicates are read here, once. Each page narrows that index
    in memory (`for_variant`). A view or a page that fails is one ``failures`` line, and the next is
    written.
    """
    failures: list[str] = []
    written: list[Path] = []
    if not ids:
        return Published(run_md=None, written=(), failures=())
    read = functools.partial(_plan_and_extracts, store, ids, index, pulled)
    if (setup := _attempt("the variant replicates", read, failures, verb="read")) is None:
        return Published(run_md=None, written=(), failures=tuple(failures))
    plan, narrowed, extracted = setup
    for variant_id in ids:
        build = functools.partial(variant_view, store, plan, narrowed, variant_id, extracted)
        view = _attempt(f"the {variant_id} view", build, failures, verb="build")
        if view is None:
            continue
        for page, name, render in (("md", VARIANT_MD, render_run_md), ("html", VARIANT_HTML, render_run_html)):
            if page in formats:
                write = functools.partial(_render_variant_page, store, variant_id, name, render, view)
                if (path := _attempt(f"{variant_id}/{name}", write, failures)) is not None:
                    written.append(path)
    return Published(run_md=None, written=tuple(written), failures=tuple(failures))


def variant_view(
    store: RunStore, plan: Plan, index: RunIndex, variant_id: str, pulled: Sequence[ReplicateExtract]
) -> RunView:
    """The run view over ``index`` narrowed to ``variant_id`` (`for_variant`), with each task link
    relative to its folder. ``index`` holds every row of the variant: the whole run's, or a narrowing
    to whole variants.

    An empty ``href`` (a task page that was not written) stays empty.
    """
    narrowed = for_variant(index, variant_id)
    own = [
        dataclasses.replace(e, href=task_link(store.task_report_href(e.key, from_variant=True)) if e.href else "")
        for e in pulled
        if e.key.variant_id == variant_id
    ]
    return run_view(narrowed, own, plan=plan, variant_id=variant_id)


def _one_pass(
    store: RunStore,
    index: RunIndex,
    formats: frozenset[Format],
    written: list[Path],
    failures: list[str],
    row_versions: list[Versions | None],
) -> Iterator[ReplicateExtract]:
    """Each executed row's extract; each row's versions go into ``row_versions``, in order:
    ``None`` when its execution record could not be read."""
    for row, replicate in loaded(store, index):
        execution = replicate.execution
        row_versions.append(execution.environment.versions if execution is not None else None)
        if execution is not None:
            label = _task_json_relpath(store, row.key)
            record = _attempt(label, functools.partial(_task_json, store, replicate), failures)
            if record is not None:
                written.append(record)
        href = store.task_report_href(row.key)
        link = task_link(href)
        if "html" in formats:
            page = _attempt(href, functools.partial(_task_page, store, row, replicate), failures)
            if page is None:
                link = ""
            else:
                written.append(page)
        yield replicate_extract(replicate, link)


def _write_bridge(store: RunStore, index: RunIndex, grades: Sequence[Grade | None], versions: Versions | None) -> Path:
    return store.write_index(index, extra=bridge_fields(index, store.read_plan(), grades, versions))


def _write_rollups(store: RunStore, index: RunIndex, grades: Sequence[Grade | None], failures: list[str]) -> list[Path]:
    """Build the 0.12.7 roll-ups and write each file; a build or a write that fails is one line."""
    build = functools.partial(_rollup_writes, store, index, grades)
    writes = _attempt("the 0.12.7 roll-ups", build, failures, verb="build")
    return [path for label, write in writes or () if (path := _attempt(label, write, failures)) is not None]


def _rollup_writes(
    store: RunStore, index: RunIndex, grades: Sequence[Grade | None]
) -> list[tuple[str, Callable[[], Path]]]:
    """Each roll-up file's label and its writer, in the order they are written."""
    rollups = legacy_rollups(index, store.read_plan(), grades, functools.partial(_task_json_relpath, store))
    return [
        (EXPERIMENT_JSON, functools.partial(store.write_experiment_json, rollups.experiment)),
        *(
            (f"{variant_id}/{VARIANT_JSON}", functools.partial(store.write_variant_json, variant_id, view))
            for variant_id, view in rollups.experiment["variant_aggregates"].items()
        ),
        *(
            (
                f"{variant_id}/{suite_id}/{SUITE_JSON}",
                functools.partial(store.write_suite_json, variant_id, suite_id, view),
            )
            for variant_id, suite_id, view in rollups.suites
        ),
    ]


def _task_json_relpath(store: RunStore, key: ReplicateKey) -> str:
    return (store.replicate_dir(key) / TASK_JSON).relative_to(store.run_dir).as_posix()


def _render_page(store: RunStore, name: str, render: Callable[[RunView], str], view: RunView) -> str:
    text = render(view)
    store.write_report(name, text)
    return text


def _plan_and_extracts(
    store: RunStore, ids: Sequence[str], index: RunIndex | None, pulled: Sequence[ReplicateExtract] | None
) -> tuple[Plan, RunIndex, Sequence[ReplicateExtract]]:
    """The plan, the index and the extracts to render. Read here, the index holds the named variants'
    rows and an extract links only a task page on disk."""
    plan = store.read_plan()
    if (index is None) != (pulled is None):
        raise ValueError("the index and its extracts come together, or neither does")
    if index is not None and pulled is not None:
        return plan, index, pulled
    narrowed = store.index(where=lambda key: key.variant_id in ids)
    read = extracts(store, narrowed)
    return (
        plan,
        narrowed,
        [
            e if (store.run_dir / store.task_report_href(e.key)).is_file() else dataclasses.replace(e, href="")
            for e in read
        ],
    )


def _render_variant_page(
    store: RunStore, variant_id: str, name: str, render: Callable[[RunView], str], view: RunView
) -> Path:
    return store.write_report(name, render(view), variant_id=variant_id)


def _export_junit(store: RunStore, index: RunIndex, pulled: Sequence[ReplicateExtract], path: Path) -> Path:
    return store.export_file(path, junit_text(store, index, pulled))


def _task_page(store: RunStore, row: RowSummary, replicate: Replicate) -> Path:
    transcripts = functools.partial(store.read_judge_transcript, row.key)
    return store.write_task_report(row.key, render_task_html(task_view(replicate, row, transcripts)))


def _task_json(store: RunStore, replicate: Replicate) -> Path:
    return store.write_task_json(replicate.task_plan.key, task_json_view(replicate))


def _attempt[T](label: str, action: Callable[[], T], failures: list[str], *, verb: str = "write") -> T | None:
    """``action()``, or ``None`` with the failure logged and recorded: a page never fails the run."""
    try:
        return action()
    except Exception as exc:
        logger.warning("could not %s %s", verb, label, exc_info=True)
        failures.append(f"could not {verb} {label}: {type(exc).__name__}: {exc}")
        return None

"""The only writer of a run directory: one lock over the names and writers of `run_layout`.

One coder-eval process writes a run (arch#rule-policy-host-processes), so the lock is a `threading.RLock` and no
cross-process locking exists. Every record write ends in :meth:`RunStore.append_row`, which
appends one line to ``rows.jsonl`` and reads nothing else, so a row costs the same at row 5,000
as at row 1. The index is composed only by :meth:`RunStore.index`, which writes nothing;
``run.json`` is written only by :meth:`RunStore.write_index`: `reindex` writes the index, and
`reports.publish.publish` writes it again with the Evalboard bridge keys beside it.

``rows.jsonl``, ``grades.jsonl`` and ``stream.jsonl`` are append-only: nothing rewrites or
truncates them, and ``run.json`` is never read back to compute anything; ``export_index`` only
copies it.

Rationale: docs/adr/0009-credentials-and-redaction.md#one-chokepoint-runstore-redacts
"""

from __future__ import annotations

import logging
import shutil
import threading
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, TypeAdapter, ValidationError

from coder_eval.grading.suite import with_verdicts
from coder_eval.pipeline.redact import RedactingFormatter, Redactor, refuse_inline_credentials
from coder_eval.pipeline.run_layout import (
    ARTIFACTS_DIR,
    EXECUTION_JSON,
    EXPERIMENT_JSON,
    GRADE_LOG,
    GRADES_JSONL,
    JUDGE_DIR,
    LATEST_LINK,
    PLAN_JSON,
    REPORT_NAMES,
    ROWS_JSONL,
    RUN_JSON,
    STREAM_JSONL,
    SUITE_JSON,
    TASK_HTML,
    TASK_JSON,
    TASK_LOG,
    TRAJECTORY_JSON,
    VARIANT_JSON,
    VARIANT_REPORT_NAMES,
    NoFollowFileHandler,
    RunStoreError,
    append_line_atomic,
    refuse_reserved_names,
    replicate_dir,
    resolved_path,
    suite_dir,
    variant_dir,
    write_text_atomic,
)
from coder_eval.pipeline.store_status import (
    Executed,
    Graded,
    Pending,
    StoreStatus,
    first_line,
    nonblank_lines,
    read_text,
)
from coder_eval.pipeline.transcript_yaml import load_transcript_yaml, transcript_yaml
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.grade import Grade, JudgeTranscript
from coder_eval.schema.records.index import RowSummary, RunIndex, not_started_row, row_summary
from coder_eval.schema.records.plan import Plan, TaskPlan, plan_differences, plan_digest
from coder_eval.schema.records.replicate import Replicate, last_of
from coder_eval.schema.records.stream import HarnessLine, RunnerLine, StreamLine, parse_stream_line
from coder_eval.schema.records.tally import tallies


_JSON_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
"""The one serialiser of a merged or projected JSON object. It writes a float as
``model_dump_json`` does, so the ``RunIndex`` part of ``run.json`` keeps its bytes."""

logger = logging.getLogger(__name__)

_RECORD_REASONS = tuple(f"{name}: " for name in (EXECUTION_JSON, TRAJECTORY_JSON, GRADES_JSONL))
"""How a quarantine that `_replicate_and_reasons` gave a record starts."""

type ReplicateLog = Literal["task", "grade"]
"""A replicate's two log files: ``task.log`` and ``grade.log``."""

current_replicate: ContextVar[ReplicateKey | None] = ContextVar("current_replicate", default=None)
"""The replicate the running phase works on. A `log_handler` keeps only that replicate's lines,
so one process logging many replicates at once writes each line into one file."""


class RunStore:
    """One run directory. Every filename and every write in the tree goes through here."""

    def __init__(self, run_dir: Path, *, redactor: Redactor) -> None:
        """Open ``run_dir``; nothing is created until `write_plan`."""
        self.run_dir = run_dir
        self._redactor = redactor
        self._lock = threading.RLock()
        self._plan: Plan | None = None
        self._by_key: dict[ReplicateKey, TaskPlan] = {}

    def write_plan(self, plan: Plan) -> None:
        """Write ``plan.json`` once, creating the run directory; every writer of a run writes its
        plan first. Writing a different plan into the same run is a refusal that names both digests
        and the fields that differ. A key that does not address one directory below the run, a
        variant or task id that names a run file, a variant file or a suite file or that not every
        host can hold as a directory (`refuse_reserved_names`), and a first plan that holds a credential inline
        (`refuse_inline_credentials`), are refused before anything is written. The file is created
        exclusively, so of two stores racing to write it one creates it and the other compares
        digests."""
        refuse_reserved_names(plan)
        path = self.run_dir / PLAN_JSON
        if not path.exists():
            refuse_inline_credentials(plan, self._redactor)
            self.run_dir.mkdir(parents=True, exist_ok=True)
            try:
                write_text_atomic(path, plan.model_dump_json(indent=2), exclusive=True)
            except FileExistsError:
                pass
            else:
                self._remember(plan)
                return
        existing = self.read_plan()
        stored, compiled = plan_digest(existing), plan_digest(plan)
        if stored != compiled:
            where = ", ".join(plan_differences(existing, plan)) or "run_id or created_at only"
            raise RunStoreError(
                f"{path} already holds a different plan (stored {stored[:12]}, compiled {compiled[:12]}; "
                + f"differs at {where}); to re-grade it, run: coder-eval evaluate <task.yaml> {self.run_dir}"
            )

    def read_plan(self) -> Plan:
        """The run's plan. A run without one is not a run."""
        if (plan := self._plan) is not None:
            return plan
        path = self.run_dir / PLAN_JSON
        if not path.is_file():
            raise RunStoreError(f"{path} does not exist")
        loaded = Plan.model_validate_json(path.read_text(encoding="utf-8"))
        self._remember(loaded)
        return loaded

    def write_execution(self, key: ReplicateKey, record: ExecutionRecord) -> None:
        """Write ``execution.json`` and append the key's row, as one step.

        The record has to name the key it is filed under: otherwise its directory and the row
        it produces describe two different replicates.
        """
        if record.plan_ref.task_key != key:
            raise RunStoreError(f"the record names {record.plan_ref.task_key}, not the key it is written under")
        with self._lock:
            self._write_record(key, EXECUTION_JSON, record.model_dump_json(indent=2, exclude_none=True))
            self.append_row(key)

    def write_trajectory(self, key: ReplicateKey, trajectory: Trajectory) -> None:
        """Write ``trajectory.json`` and append the key's row, as one step."""
        with self._lock:
            self._write_record(key, TRAJECTORY_JSON, trajectory.model_dump_json(indent=2, exclude_none=True))
            self.append_row(key)

    def append_grade(self, key: ReplicateKey, grade: Grade) -> None:
        """Append one ``grades.jsonl`` line — a re-grade is history, never an overwrite."""
        with self._lock:
            self._append_record(key, GRADES_JSONL, grade.model_dump_json())
            self.append_row(key)

    def append_stream_line(self, key: ReplicateKey, line: StreamLine) -> None:
        """Append one ``stream.jsonl`` line. The stream is written during the turn, so it
        appends no row and touches no index."""
        self._append_record(key, STREAM_JSONL, line.model_dump_json())

    def copy_into(self, destination: Path, source: Path) -> None:
        """Copy a file or a directory the store owns the destination of.

        Every write to a run directory goes through the store (arch#rule-one-writer-per), so a caller that has
        a file to bring in — a log, a judge transcript, a workspace — asks for it here rather
        than reaching for ``shutil`` itself. A symlink is copied AS a symlink, at the top level
        and inside a tree, so a link into somebody else's files never drags their contents into
        the run — which matters because ``migrate`` reads a run directory it did not write.
        """
        if not resolved_path(destination).is_relative_to(resolved_path(self.run_dir)):
            raise RunStoreError(f"{destination} is not inside {self.run_dir}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            destination.unlink(missing_ok=True)
            destination.symlink_to(source.readlink())
        elif source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copyfile(source, destination)

    def copy_text_into(self, destination: Path, source: Path) -> None:
        """Copy a text file in through the redaction chokepoint; a symlink stays a link."""
        if source.is_symlink():
            self.copy_into(destination, source)
            return
        if not resolved_path(destination).is_relative_to(resolved_path(self.run_dir)):
            raise RunStoreError(f"{destination} is not inside {self.run_dir}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._write_text(destination, source.read_text(encoding="utf-8", errors="replace"))

    def append_row(self, key: ReplicateKey, *, quarantine: str | None = None) -> None:
        """Append this key's current :class:`RowSummary` to ``rows.jsonl``.

        It reads only this key's own records: no walk over the run, no read of ``rows.jsonl``
        and no write of ``run.json``. That is what keeps a row the same cost at row 5,000 as at
        row 1. A record that will not parse becomes ``quarantine`` on the row, and a
        caller that already knows why — it could not build the records at all — says so here.

        The row is BUILT under the lock too, so a record write and the row that describes it are
        one step: otherwise two writers on one key could append their rows in the opposite order
        and leave the last line describing the older state.
        """
        with self._lock:
            row = self.row(key, quarantine=quarantine)
            self._append_text(self.run_dir / ROWS_JSONL, row.model_dump_json())

    def row(self, key: ReplicateKey, *, quarantine: str | None = None) -> RowSummary:
        """This key's current row, from its own records. Nothing is written."""
        with self._lock:
            return self._row_for(*self._replicate_and_reasons(self._task_plan(key)), quarantine=quarantine)

    def status(self, key: ReplicateKey) -> StoreStatus:
        """What this key has on disk. A missing or torn record reads as :class:`Pending`.

        Raises:
            RunStoreError: as `check_grades`.
        """
        if self._read_record(key, EXECUTION_JSON, ExecutionRecord) is None:
            return Pending()
        grades = self._read_grades(key)
        return Graded(n=len(grades)) if grades else Executed()

    def check_grades(self) -> None:
        """Read every planned key's grades, so that a caller can refuse the run before it writes or pays.

        Raises:
            RunStoreError: a whole grade line does not read: its criterion type is not installed, or an installed
                model refuses it. To skip it would make an earlier verdict the current one.
        """
        for task_plan in self.read_plan().tasks:
            self._read_grades(task_plan.key)

    def load(self, key: ReplicateKey) -> Replicate:
        """Every record stored for one key, with the plan entry that asked for it."""
        return self._replicate_and_reasons(self._task_plan(key))[0]

    def index(self, *, rederive: bool = False, where: Callable[[ReplicateKey], bool] | None = None) -> RunIndex:
        """Compose the index from ``rows.jsonl``, writing nothing. The only place it is built.

        ``plan.json`` is the source of truth for the key set, so a planned key with no readable
        line still gets a row and a line for an unplanned key becomes no row — it is reported
        through :attr:`RunIndex.quarantined_keys` instead. Each key's row is its LAST readable
        line while that line agrees with the key's ``grades.jsonl`` and with a stat of its
        ``execution.json`` (see :meth:`reindex`); otherwise the row is rebuilt from the records.
        Either way a repeated call gives the same index. ``rederive=True``
        ignores ``rows.jsonl`` and rebuilds every row from the records on disk — the repair
        path after a row-builder fix. ``where`` narrows the rows to the keys it accepts (the
        variant pages, `evaluate`'s epilogue), and every tally is composed over those rows; ``None``
        is the whole run.
        """
        return self._composed(self.read_plan(), rederive=rederive, where=where)[0]

    def reindex(self, *, rederive: bool = False) -> RunIndex:
        """Compose the index as :meth:`index` does and write it as ``run.json`` (:meth:`write_index`).

        It also appends each rebuilt row whose line, as it would be written (rounded and redacted),
        differs from its stored line, so every later :meth:`index` reads the repaired row and a
        repeated call appends nothing. A rederive rebuilds every row; otherwise a row is rebuilt
        only when its stored line has a grade and ``grades.jsonl`` holds none (or the reverse), or
        when it is a not-started row beside an ``execution.json``. A stored line that disagrees
        with its records in another way stays until a rederive. A key with no line is rebuilt
        from its records by every index already, and gets no line here.
        """
        plan = self.read_plan()
        with self._lock:
            index, repairs = self._composed(plan, rederive=rederive)
            for row, line in repairs:
                text = self._redactor.redact(row.model_dump_json())
                if line.model_dump_json() != text:
                    append_line_atomic(self.run_dir / ROWS_JSONL, text)
            self.write_index(index)
        return index

    def write_index(self, index: RunIndex, *, extra: Mapping[str, Any] | None = None) -> Path:
        """Write ``index`` as ``run.json``, with ``extra`` keys beside its fields, and answer where.

        Raises:
            ValueError: an ``extra`` key is also a `RunIndex` field.
        """
        shadowed = sorted(set(extra or {}) & RunIndex.model_fields.keys())
        if shadowed:
            raise ValueError(f"run.json extra keys {shadowed} are RunIndex fields")
        text = _JSON_OBJECT.dump_json(index.model_dump(mode="json") | dict(extra or {}), indent=2).decode()
        path = self.run_dir / RUN_JSON
        with self._lock:
            self._write_text(path, text)
        return path

    def export_index(self, directory: Path) -> Path:
        """Copy this run's ``run.json`` into ``directory``, atomically, and answer where."""
        return self.export_file(directory / RUN_JSON, (self.run_dir / RUN_JSON).read_text(encoding="utf-8"))

    def export_file(self, path: Path, text: str) -> Path:
        """Write ``text``, redacted, to an operator-named path (``-o``, ``--junit-xml``), atomically,
        creating its parents."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_text(path, text)
        return path

    def write_report(self, name: str, text: str, *, variant_id: str | None = None) -> Path:
        """Write one rendering and answer where: a member of `REPORT_NAMES` at the run's root, or,
        with ``variant_id``, a member of `VARIANT_REPORT_NAMES` in ``<run>/<variant>/``."""
        if variant_id is None:
            if name not in REPORT_NAMES:
                raise RunStoreError(f"{name!r} is not a run report")
            directory = self.run_dir
        else:
            if name not in VARIANT_REPORT_NAMES:
                raise RunStoreError(f"{name!r} is not a variant report")
            directory = variant_dir(self.run_dir, variant_id)
        with self._lock:
            directory.mkdir(parents=True, exist_ok=True)
            self._write_text(directory / name, text)
        return directory / name

    def task_report_href(self, key: ReplicateKey, *, from_variant: bool = False) -> str:
        """The relative POSIX link to ``key``'s ``task.html``: from the run's root, or with
        ``from_variant`` from ``key``'s variant folder. Every link to a task page is this."""
        base = variant_dir(self.run_dir, key.variant_id) if from_variant else self.run_dir
        return (self.replicate_dir(key) / TASK_HTML).relative_to(base).as_posix()

    def write_task_report(self, key: ReplicateKey, text: str) -> Path:
        """Write ``key``'s ``task.html`` into its replicate directory. An unplanned key is refused."""
        self._write_record(key, TASK_HTML, text)
        return self.replicate_dir(key) / TASK_HTML

    def write_task_json(self, key: ReplicateKey, view: dict[str, Any]) -> Path:
        """Write ``key``'s ``task.json``, the Evalboard bridge's record. An unplanned key is refused."""
        self._write_record(key, TASK_JSON, _JSON_OBJECT.dump_json(view, indent=2).decode())
        return self.replicate_dir(key) / TASK_JSON

    def write_experiment_json(self, view: dict[str, Any]) -> Path:
        """Write the run's 0.12.7 ``experiment.json``, an Evalboard bridge view
        (ADR 0030#bridge-writes-0-12-rollups)."""
        return self._write_bridge_json(self.run_dir / EXPERIMENT_JSON, view)

    def write_variant_json(self, variant_id: str, view: dict[str, Any]) -> Path:
        """Write ``variant_id``'s 0.12.7 ``variant.json``, an Evalboard bridge view
        (ADR 0030#bridge-writes-0-12-rollups)."""
        return self._write_bridge_json(variant_dir(self.run_dir, variant_id) / VARIANT_JSON, view)

    def write_suite_json(self, variant_id: str, suite_id: str, view: dict[str, Any]) -> Path:
        """Write a (variant, suite)'s 0.12.7 ``suite.json``, an Evalboard bridge view
        (ADR 0030#bridge-writes-0-12-rollups)."""
        return self._write_bridge_json(suite_dir(self.run_dir, variant_id, suite_id) / SUITE_JSON, view)

    def _write_bridge_json(self, path: Path, view: dict[str, Any]) -> Path:
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._write_text(path, _JSON_OBJECT.dump_json(view, indent=2).decode())
        return path

    def read_judge_transcript(self, key: ReplicateKey, name: str) -> JudgeTranscript | None:
        """The transcript `JudgeDetail.transcript_file` names, or ``None`` with a warning.

        ``name`` is record text, so it is resolved and refused unless it stays under the
        replicate's ``judge/`` (itself unresolved: a ``judge`` symlink out is refused too). A
        missing file, invalid YAML (an alias, or nesting too deep, included) or an invalid transcript is
        ``None``.
        """
        judge_dir = resolved_path(self.replicate_dir(key)) / JUDGE_DIR
        path = resolved_path(self.replicate_dir(key) / name)
        if not path.is_relative_to(judge_dir):
            logger.warning("judge transcript %r of %s is outside %s", name, key, JUDGE_DIR)
            return None
        text = read_text(path)
        if text is None:
            logger.warning("judge transcript %s is missing or unreadable", path)
            return None
        try:
            return JudgeTranscript.model_validate(load_transcript_yaml(text))
        except (yaml.YAMLError, ValidationError, RecursionError):
            logger.warning("judge transcript %s does not read as one", path, exc_info=True)
            return None

    def replicate_dir(self, key: ReplicateKey) -> Path:
        """The directory holding one replicate's records, logs and artifacts."""
        return replicate_dir(self.run_dir, key)

    def task_log_path(self, key: ReplicateKey) -> Path:
        return self.replicate_dir(key) / TASK_LOG

    def grade_log_path(self, key: ReplicateKey) -> Path:
        return self.replicate_dir(key) / GRADE_LOG

    def stream_path(self, key: ReplicateKey) -> Path:
        return self.replicate_dir(key) / STREAM_JSONL

    def read_stream(self, key: ReplicateKey) -> list[HarnessLine | RunnerLine] | None:
        """Every line of the stream that parses, in order; ``None`` when there is no stream.

        Decoded with replacement and a line that does not parse is skipped, so the fragment a
        crash mid-append leaves spoils only itself.
        """
        path = self.stream_path(key)
        if not path.is_file():
            return None
        lines: list[HarnessLine | RunnerLine] = []
        for text in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                lines.append(parse_stream_line(text))
            except ValueError:
                continue
        return lines

    def artifacts_dir(self, key: ReplicateKey) -> Path:
        return self.replicate_dir(key) / ARTIFACTS_DIR

    def judge_transcript_path(self, key: ReplicateKey, grade_n: int, n: int, k: int = 1) -> Path:
        """``judge/<grade>-<n>.yaml``, and ``judge/<grade>-<n>-<k>.yaml`` for the k-th transcript of one
        criterion, from the second: the path is derived from the grade's position, never stored."""
        suffix = "" if k == 1 else f"-{k}"
        return self.replicate_dir(key) / JUDGE_DIR / f"{grade_n}-{n}{suffix}.yaml"

    def write_judge_transcript(
        self, key: ReplicateKey, grade_n: int, n: int, transcript: JudgeTranscript, *, k: int = 1
    ) -> str:
        """Write one judge transcript beside the grade and answer with its replicate-relative name.

        YAML with block literals for the long fields, the seven keys in 0.12.7's order, so a
        reviewer reads it the way they read the old ``judge-<n>.yaml``. Atomic like every other
        write here. The name it answers with is what `JudgeDetail.transcript_file` carries.
        """
        path = self.judge_transcript_path(key, grade_n, n, k)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_text(path, transcript_yaml(transcript))
        return path.relative_to(self.replicate_dir(key)).as_posix()

    def transcript_sink(self, key: ReplicateKey, grade_n: int) -> Callable[[int, JudgeTranscript], str]:
        """`write_judge_transcript` bound to one replicate and one grade, for a judge to call.

        A criterion that writes several transcripts gets a file for each, so none replaces another.
        """
        written: Counter[int] = Counter()

        def write(n: int, transcript: JudgeTranscript) -> str:
            written[n] += 1
            return self.write_judge_transcript(key, grade_n, n, transcript, k=written[n])

        return write

    def set_aside(self, key: ReplicateKey) -> Path | None:
        """Move what an unfinished execution of ``key`` left out of the way, and answer where to.

        Only a `Pending` key's directory moves: a stream, a log or a workspace with no readable
        execution record is an execution that never finished, and the next one must not append
        to it. It is kept, as ``<NN>.aborted-<n>`` beside the replicate, not deleted.
        """
        directory = self.replicate_dir(key)
        with self._lock:
            if not directory.exists() or not isinstance(self.status(key), Pending):
                return None
            return _moved_beside(directory, "aborted")

    def retire(self, key: ReplicateKey) -> Path:
        """Move ``key``'s replicate to ``<NN>.retried-<n>`` beside it, and append its not-started row.

        `--retry-errors` executes the key again; the old records are kept, and ``rows.jsonl`` never
        shows the retired row as the key's current one.

        Raises:
            RunStoreError: the key has no replicate directory, or the host refused the move.
        """
        directory = self.replicate_dir(key)
        with self._lock:
            if not directory.exists():
                raise RunStoreError(f"{key} has no replicate directory; nothing to retire")
            try:
                target = _moved_beside(directory, "retried")
            except OSError as exc:
                raise RunStoreError(f"{directory} could not be retired: {exc}") from exc
            self.append_row(key)
        return target

    def log_handler(self, key: ReplicateKey, name: ReplicateLog) -> logging.Handler:
        """A handler appending ``key``'s own log lines to its ``task.log`` or ``grade.log``.

        It passes a record only while `current_replicate` names ``key``. The caller attaches it
        for the phase and closes it after. A link at the log's name is removed, never followed.
        """
        path = self.task_log_path(key) if name == "task" else self.grade_log_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        handler = NoFollowFileHandler(path, mode="a", encoding="utf-8", delay=True)
        handler.setFormatter(RedactingFormatter(self._redactor, "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        handler.addFilter(lambda _record: current_replicate.get() == key)
        return handler

    def link_latest(self) -> None:
        """Point ``<parent>/latest`` at this run, relatively, replacing an older link.

        Best effort: a filesystem without symlinks (Windows without the privilege) or a real
        directory already named ``latest`` leaves the link alone, with a log line.
        """
        link = self.run_dir.parent / LATEST_LINK
        try:
            if link.is_symlink():
                link.unlink()
            link.symlink_to(self.run_dir.name, target_is_directory=True)
        except OSError as exc:
            logger.warning("could not point %s at %s: %s", link, self.run_dir.name, exc)

    def _remember(self, plan: Plan) -> None:
        """Cache the plan and index its entries by key: a lookup per write must not scan it."""
        self._plan = plan
        self._by_key = {task_plan.key: task_plan for task_plan in plan.tasks}

    def _task_plan(self, key: ReplicateKey) -> TaskPlan:
        self.read_plan()
        task_plan = self._by_key.get(key)
        if task_plan is None:
            raise RunStoreError(f"{key.label} is not in the plan")
        return task_plan

    def _write_text(self, path: Path, text: str) -> None:
        """The one text write, redacted; `write_plan` alone bypasses it."""
        write_text_atomic(path, self._redactor.redact(text))

    def _append_text(self, path: Path, line: str) -> None:
        append_line_atomic(path, self._redactor.redact(line))

    def _write_record(self, key: ReplicateKey, name: str, text: str) -> None:
        directory = self.replicate_dir(self._task_plan(key).key)
        directory.mkdir(parents=True, exist_ok=True)
        self._write_text(directory / name, text)

    def _append_record(self, key: ReplicateKey, name: str, line: str) -> None:
        directory = self.replicate_dir(self._task_plan(key).key)
        directory.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._append_text(directory / name, line)

    def _read_record[T: BaseModel](self, key: ReplicateKey, name: str, model: type[T]) -> T | None:
        """Parse one record, or ``None`` when it is absent, unreadable or torn."""
        return self._read_or_reason(key, name, model)[0]

    def _read_or_reason[T: BaseModel](
        self, key: ReplicateKey, name: str, model: type[T]
    ) -> tuple[T | None, str | None]:
        """The record and why it could not be read. Both ``None`` when the file is absent."""
        path = self.replicate_dir(key) / name
        text = read_text(path)
        if text is None:
            return None, None if not path.exists() else f"{name}: unreadable"
        try:
            return model.model_validate_json(text), None
        except ValidationError as error:
            return None, f"{name}: {first_line(error)}"

    def _read_grades(self, key: ReplicateKey) -> list[Grade]:
        """Every grade line of ``key``. A torn one is skipped and quarantined.

        Raises:
            RunStoreError: as `check_grades`.
        """
        return self._grades_and_torn(self.replicate_dir(key) / GRADES_JSONL)[0]

    def _grades_and_torn(self, path: Path) -> tuple[list[Grade], int]:
        """The grades a file holds, and how many of its lines are torn: text that is no JSON.

        Raises:
            RunStoreError: as `check_grades`.
        """
        grades: list[Grade] = []
        torn = 0
        for line in nonblank_lines(path):
            try:
                grades.append(Grade.model_validate_json(line))
            except ValidationError as error:
                problem = error.errors()[0]
                if problem["type"] != "json_invalid":
                    where = ".".join(map(str, problem["loc"]))
                    raise RunStoreError(
                        f"{path} holds a grade that does not read: {where}: {problem['msg']}"
                    ) from error
                torn += 1
        return grades, torn

    def _replicate_and_reasons(self, task_plan: TaskPlan) -> tuple[Replicate, list[str]]:
        """Everything one key has on disk, read once, with a reason per unreadable file."""
        key = task_plan.key
        execution, execution_error = self._read_or_reason(key, EXECUTION_JSON, ExecutionRecord)
        trajectory, trajectory_error = self._read_or_reason(key, TRAJECTORY_JSON, Trajectory)
        grades, torn = self._grades_and_torn(self.replicate_dir(key) / GRADES_JSONL)
        reasons = [reason for reason in (execution_error, trajectory_error) if reason is not None]
        if torn:
            reasons.append(f"{GRADES_JSONL}: {torn} torn line(s)")
        return Replicate(task_plan=task_plan, execution=execution, trajectory=trajectory, grades=tuple(grades)), reasons

    def _indexed_row(
        self, task_plan: TaskPlan, stored: dict[ReplicateKey, RowSummary], *, rederive: bool
    ) -> tuple[RowSummary, Grade | None, bool]:
        """The row this key belongs in the index with, the last grade the suite verdict reads, and
        whether a stored line was rebuilt.

        The fast path is the last line the store wrote, plus the one ``grades.jsonl`` read the
        verdict needs, while that line agrees with what it can see cheaply: it has a grade exactly
        when ``grades.jsonl`` holds one, and it is not a not-started row beside an
        ``execution.json``. Otherwise, and on a rederive, the row is rebuilt from the records, but
        keeps a stored quarantine the records cannot explain — a replicate whose source was
        unreadable has nothing on disk to say so, and a repair must not silence it. A quarantine
        that names a record this rebuild read is dropped: the record is readable now.
        """
        key = task_plan.key
        remembered = stored.get(key)
        if not rederive and remembered is not None:
            grade = last_of(self._read_grades(key))
            if remembered.has_grade == (grade is not None) and not (
                remembered.outcome is None and (self.replicate_dir(key) / EXECUTION_JSON).is_file()
            ):
                return remembered, grade, False
        replicate, reasons = self._replicate_and_reasons(task_plan)
        rebuilt = self._row_for(replicate, reasons)
        if (
            rebuilt.quarantine is None
            and remembered is not None
            and remembered.quarantine is not None
            and not remembered.quarantine.startswith(_RECORD_REASONS)
        ):
            rebuilt = rebuilt.model_copy(update={"quarantine": remembered.quarantine})
        return rebuilt, replicate.last_grade, remembered is not None

    def _composed(
        self, plan: Plan, *, rederive: bool, where: Callable[[ReplicateKey], bool] | None = None
    ) -> tuple[RunIndex, list[tuple[RowSummary, RowSummary]]]:
        """The index of the keys ``where`` accepts (all when ``None``), read under the lock, and
        each row it rebuilt beside the stored line that row replaces."""
        with self._lock:
            stored = self._last_row_per_key()
            planned = frozenset(task_plan.key for task_plan in plan.tasks)
            indexed = [
                (task_plan.key, *self._indexed_row(task_plan, stored, rederive=rederive))
                for task_plan in plan.tasks
                if where is None or where(task_plan.key)
            ]
            rows = [row for _, row, _, _ in indexed]
            index = RunIndex(
                run_id=plan.run_id,
                experiment_id=plan.experiment_id,
                created_at=plan.created_at,
                plan_digest=plan_digest(plan),
                rows=rows,
                tallies=with_verdicts(tallies(rows), [(row, grade) for _, row, grade, _ in indexed], plan),
                quarantined_keys=[key for key in stored if key not in planned and (where is None or where(key))],
            )
            return index, [(row, stored[key]) for key, row, _, repaired in indexed if repaired]

    def _row_for(self, replicate: Replicate, reasons: list[str], *, quarantine: str | None = None) -> RowSummary:
        """This key's row from its records. Falls back to the not-started row."""
        quarantine = quarantine or ("; ".join(reasons) if reasons else None)
        if replicate.execution is None:
            return not_started_row(replicate.task_plan, quarantine=quarantine)
        return row_summary(replicate, quarantine=quarantine)

    def _last_row_per_key(self) -> dict[ReplicateKey, RowSummary]:
        """The last readable ``rows.jsonl`` line per key. A torn line falls back to the one before."""
        rows: dict[ReplicateKey, RowSummary] = {}
        for line in nonblank_lines(self.run_dir / ROWS_JSONL):
            try:
                row = RowSummary.model_validate_json(line)
            except ValidationError:
                continue
            rows[row.key] = row
        return rows


def _moved_beside(directory: Path, reason: str) -> Path:
    """Rename ``directory`` to the first free ``<name>.<reason>-<n>`` beside it, and answer where."""
    n = 1
    while (target := directory.with_name(f"{directory.name}.{reason}-{n}")).exists():
        n += 1
    directory.rename(target)
    return target


@contextmanager
def replicate_log(store: RunStore, key: ReplicateKey, name: ReplicateLog) -> Generator[None]:
    """While open, every log record is also appended to ``key``'s ``<name>.log`` (`RunStore.log_handler`)."""
    token = current_replicate.set(key)
    handler = store.log_handler(key, name)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        handler.close()
        current_replicate.reset(token)

"""Convert a 0.12.7 run directory into the current layout.

Each replicate's writers append their own
row, and the index is composed once at the end. A replicate that will not read is written as a
quarantined row and logged with its traceback, so one unreadable file does not lose the run. A
header value of ``run.json`` or ``experiment.json`` that the plan refuses takes its fallback and
is logged. The workspace is the old ``artifacts/<task_id>/``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from coder_eval.pipeline.legacy.execution import usage_of
from coder_eval.pipeline.legacy.reader import UnheldLegacyValueError, records_from_legacy
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import (
    EXPERIMENT_JSON,
    GRADE_LOG,
    RUN_ID_FORMAT,
    RUN_JSON,
    TASK_JSON,
    TASK_LOG,
    RunStoreError,
    key_of,
    run_root_of,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.transcript_yaml import load_transcript_yaml
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.extension import HarnessRef
from coder_eval.schema.records.grade import CriterionResult, Grade, JudgeDetail, JudgeTranscript
from coder_eval.schema.records.index import RunIndex
from coder_eval.schema.records.plan import Plan, SkippedTask, TaskPlan, plan_digest
from coder_eval.schema.records.replicate import Replicate


logger = logging.getLogger(__name__)

_COPIED_LOGS = (TASK_LOG, GRADE_LOG, "docker.log", "conversation.log")  # noqa: R02 reason: 0.12.7's own log names, which the migrator copies and the store never writes docs/adr/0030-the-0-12-7-bridge-and-migrate.md#migrate-converts-0-12
_ARTIFACTS = "artifacts"
_JUDGE_GLOB = "judge-*.yaml"
_MIGRATED_GRADE = 1

type OldReplicate = tuple[Path, ReplicateKey, Replicate | None, str | None]
"""One replicate to migrate: where it is, its key, its records, and why it has none."""


@dataclass(frozen=True)
class MigratedRun:
    """What `migrate_run` wrote, and what of the old run it could not migrate."""

    index: RunIndex
    store: RunStore
    absent: tuple[ReplicateKey, ...]
    """The replicates the old index lists with no directory to migrate, sorted. They get no row,
    but a run that lost most of its replicates must not migrate to a healthy-looking index in
    silence, so ``migrate`` exits non-zero."""
    shadowed: tuple[Path, ...]
    """The old directories skipped because an earlier one in sorted order addresses the same key
    (``0`` and ``00``)."""


def migrate_run(old_run_dir: Path, out_dir: Path, *, redactor: Redactor) -> MigratedRun:
    """Read every replicate of ``old_run_dir`` into ``out_dir``: one walk of the old run, one read
    of its ``run.json``.

    The records are redacted as a run's are, with ``redactor``.
    """
    old_run = _read_json(old_run_dir / RUN_JSON) or {}
    rows = {_row_key(row): row for row in _objects(old_run, "task_results")}
    run_id = _header(old_run, "run_id", "run_id") or old_run_dir.name
    store = RunStore(out_dir, redactor=redactor)

    kept, shadowed = _unique_replicate_dirs(old_run_dir)
    for directory, first in shadowed:
        logger.warning("%s addresses the same replicate as %s; skipping it", directory, first)
    read = [_read_replicate(directory, old_run_dir=old_run_dir, run_id=run_id, rows=rows) for directory in kept]
    found = {_key_tuple(key) for _, key, _, _ in read}
    absent = tuple(
        ReplicateKey(variant_id=variant, task_id=task, replicate=replicate)
        for variant, task, replicate in sorted(rows.keys() - found)
    )
    for key in absent:
        logger.warning("%s is in %s with no directory to migrate", key.label, RUN_JSON)

    entries = [
        records.task_plan if records is not None else _unreadable_entry(key, rows.get(_key_tuple(key)), reason)
        for _, key, records, reason in read
    ]
    built = _plan(old_run, old_run_dir=old_run_dir, run_id=run_id, tasks=entries)
    compiled = Plan.model_validate_json(redactor.redact(built.model_dump_json()))
    store.write_plan(compiled)
    digest = plan_digest(compiled)
    for directory, key, records, reason in read:
        if records is None:
            store.append_row(key, quarantine=reason)
        else:
            _write_replicate(store, directory, key=key, records=records, digest=digest, redactor=redactor)
    return MigratedRun(store.reindex(), store, absent, tuple(directory for directory, _ in shadowed))


def _unique_replicate_dirs(old_run_dir: Path) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """The first directory for each key, and each later one with the directory it lost to."""
    first: dict[tuple[str, str, int], Path] = {}
    shadowed: list[tuple[Path, Path]] = []
    for directory in _replicate_dirs(old_run_dir):
        key = _key_tuple(key_of(old_run_dir, directory))
        if key in first:
            shadowed.append((directory, first[key]))
        else:
            first[key] = directory
    return list(first.values()), shadowed


def _replicate_dirs(old_run_dir: Path) -> list[Path]:
    """``<run>/<variant>/<task>/<NN>/`` in a stable order.

    The task id may itself be nested — dataset fan-out writes ``<task>/<row>`` — so the search
    goes to any depth. A ``task.json.*`` sidecar is not a replicate, and neither is a directory
    whose leaf is not a replicate number: a ``latest`` link beside them must not stop the run.
    A ``task.json`` below a ``plan.json`` belongs to a current run (the Evalboard bridge).
    """
    found: list[Path] = []
    for path in sorted(old_run_dir.rglob(TASK_JSON)):
        directory = path.parent
        root = run_root_of(directory)
        if root is not None and root.is_relative_to(old_run_dir):
            logger.warning("%s is inside a current run; skipping it", directory)
        elif _is_replicate_dir(old_run_dir, directory):
            found.append(directory)
        else:
            logger.warning("%s is not a replicate directory; skipping it", directory)
    return found


def _is_replicate_dir(old_run_dir: Path, directory: Path) -> bool:
    try:
        key_of(old_run_dir, directory)
    except RunStoreError:
        return False
    return True


def _read_replicate(
    directory: Path, *, old_run_dir: Path, run_id: str, rows: dict[tuple[str, str, int], dict[str, Any]]
) -> OldReplicate:
    """One old replicate, read once: its records, or why they could not be built."""
    key = key_of(old_run_dir, directory)
    try:
        records = records_from_legacy(
            _read_json(directory / TASK_JSON) or {}, row=rows.get(_key_tuple(key)), run_id=run_id, key=key
        )
    except (AttributeError, LookupError, TypeError, ValueError) as error:
        logger.warning("%s could not be read; quarantining the row", directory, exc_info=error)
        reason = str(error) if isinstance(error, UnheldLegacyValueError) else type(error).__name__
        return directory, key, None, f"{TASK_JSON}: {reason}"
    return directory, key, records, None


def _key_tuple(key: ReplicateKey) -> tuple[str, str, int]:
    return key.variant_id, key.task_id, key.replicate


def _unreadable_entry(key: ReplicateKey, row: dict[str, Any] | None, reason: str | None) -> TaskPlan:
    return TaskPlan(
        key=key,
        load_error=reason or f"{TASK_JSON} could not be read",
        harness=HarnessRef(kind=(row or {}).get("agent_type") or "unknown"),
        tags=list(row["tags"] or []) if row is not None and "tags" in row else None,
        task_path=(row or {}).get("task_path"),
        preservation=PreservationMode.NONE,
    )


def _write_replicate(
    store: RunStore, directory: Path, *, key: ReplicateKey, records: Replicate, digest: str, redactor: Redactor
) -> None:
    """The plan is compiled from every replicate, so its digest is only known once they are read.

    The transcripts are copied before the grades, so each grade can name the file it now links.
    """
    execution = records.executed()
    plan_ref = execution.plan_ref.model_copy(update={"plan_digest": digest})
    store.write_execution(key, execution.model_copy(update={"plan_ref": plan_ref}))
    if records.trajectory is not None:
        store.write_trajectory(key, records.trajectory)
    names = _copy_transcripts(store, directory, key=key, redactor=redactor)
    for grade in records.grades:
        store.append_grade(key, _relinked(grade, names))
    _copy_sidecars(store, directory, key=key)


def _copy_transcripts(store: RunStore, directory: Path, *, key: ReplicateKey, redactor: Redactor) -> dict[str, str]:
    """Write each ``judge-<n>.yaml`` to the store's path; ``{old name: new replicate-relative name}``.

    A transcript is converted: its old ``token_usage`` keys are read by `usage_of`. A symlink, or a
    file that does not read as a transcript, is copied as it is. A name that is not a file, or whose
    number an earlier name in sorted order took, is skipped with a warning.
    """
    names: dict[str, str] = {}
    for transcript in sorted(directory.glob(_JUDGE_GLOB)):
        number = transcript.stem.removeprefix("judge-")
        if not (number.isascii() and number.isdigit()):
            logger.warning("skipping %s: a judge transcript is named judge-<number>.yaml", transcript)
            continue
        if not (transcript.is_symlink() or transcript.is_file()):
            logger.warning("skipping %s: a judge transcript is a file", transcript)
            continue
        path = store.judge_transcript_path(key, _MIGRATED_GRADE, int(number))
        name = path.relative_to(store.replicate_dir(key)).as_posix()
        if name in names.values():
            logger.warning("skipping %s: an earlier name has judge number %s", transcript, int(number))
            continue
        converted = None if transcript.is_symlink() else _converted_transcript(transcript, redactor)
        if converted is None:
            store.copy_text_into(path, transcript)
        else:
            store.write_judge_transcript(key, _MIGRATED_GRADE, int(number), converted)
        names[transcript.name] = name
    return names


def _converted_transcript(transcript: Path, redactor: Redactor) -> JudgeTranscript | None:
    """The old transcript with its ``token_usage`` in the five buckets, or ``None`` with a warning.

    The text is redacted before it is parsed, as well as after the store dumps it: the dump can
    escape or join the characters around a secret, and the redactor matches only at a word edge.
    A file that does not parse (too deep for the parser, or with an alias) or does not validate
    returns ``None``.
    """
    try:
        document = load_transcript_yaml(redactor.redact(transcript.read_text(encoding="utf-8", errors="replace")))
        if not isinstance(document, dict):
            raise ValueError("not a mapping")
        usage = document.get("token_usage")
        if isinstance(usage, dict) and usage:
            document["token_usage"] = usage_of(usage)
        return JudgeTranscript.model_validate(document)
    except (yaml.YAMLError, ValueError, RecursionError):
        logger.warning("judge transcript %s does not read as one; it is copied as it is", transcript)
        return None


def _relinked(grade: Grade, names: Mapping[str, str]) -> Grade:
    """``grade`` with every judge's ``transcript_file`` that names a migrated transcript renamed to its new name."""

    def relink(result: CriterionResult) -> CriterionResult:
        detail = result.detail
        if not isinstance(detail, JudgeDetail) or (name := names.get(detail.transcript_file or "")) is None:
            return result
        return result.model_copy(update={"detail": detail.model_copy(update={"transcript_file": name})})

    return grade.model_copy(
        update={"criteria": [relink(r) for r in grade.criteria], "diagnostics": [relink(r) for r in grade.diagnostics]}
    )


def _copy_sidecars(store: RunStore, directory: Path, *, key: ReplicateKey) -> None:
    """The logs and the workspace, through the store's own paths."""
    replicate_dir = store.replicate_dir(key)
    for name in _COPIED_LOGS:
        source = directory / name
        if source.is_file():
            store.copy_text_into(replicate_dir / name, source)
    artifacts = directory / _ARTIFACTS
    if artifacts.is_dir():
        store.copy_into(store.artifacts_dir(key), _workspace(artifacts, key))


def _workspace(artifacts: Path, key: ReplicateKey) -> Path:
    """0.12.7's workspace, ``artifacts/<task_id>``, when no link is on the way down to it.

    Otherwise ``artifacts`` itself, so a link stays a link through ``copy_into``.
    """
    candidate = artifacts / key.task_id
    linked = any(path.is_symlink() for path in (candidate, *candidate.parents) if path.is_relative_to(artifacts))
    if candidate.is_dir() and not linked:
        return candidate
    logger.warning(
        "%s has no plain directory at %s/%s (absent, or a link on the way); copying %s/ as it is",
        artifacts.parent,
        _ARTIFACTS,
        key.task_id,
        _ARTIFACTS,
    )
    return artifacts


def _plan(old_run: dict[str, Any], *, old_run_dir: Path, run_id: str, tasks: list[TaskPlan]) -> Plan:
    experiment = _read_json(old_run_dir / EXPERIMENT_JSON) or {}
    return Plan(
        run_id=run_id,
        created_at=_header(old_run, "start_time", "created_at") or _fallback_stamp(old_run_dir),
        experiment_id=_header(experiment, "experiment_id", "experiment_id") or "default",
        experiment_description=_header(experiment, "description", "experiment_description"),
        tasks=tasks,
        skipped=[SkippedTask.model_validate(item) for item in _objects(old_run, "skipped_tasks", SkippedTask)],
        max_parallel=_header(old_run, "max_parallel", "max_parallel", strict=True) or 1,
    )


def _header(record: dict[str, Any], key: str, field: str, *, strict: bool = False) -> Any:
    """``record[key]`` when the plan's ``field`` accepts it, else ``None``, so that the caller's fallback applies.

    An absent key logs nothing. A value that the field refuses is logged with the field's name, and
    ``migrate`` goes on; a stamp whose UTC value is out of range is such a value. ``strict`` also
    refuses a value that only coerces to the field's type (``true`` or ``"4"`` for an ``int``).
    """
    value = record.get(key)
    if value is None:
        return None
    annotation = Plan.model_fields[field].rebuild_annotation()
    try:
        TypeAdapter[Any](annotation, config=ConfigDict(strict=strict)).validate_python(value)
    except (ValidationError, OverflowError):
        logger.warning("ignoring %s %r in the old run: it is not a valid plan %s", key, value, field)
        return None
    return value


def _fallback_stamp(old_run_dir: Path) -> datetime:
    """A run with no ``run.json`` still has a directory stamp, or at worst an mtime.

    Both results are aware; the ``Stamp`` field makes them naive UTC. The directory name
    came from 0.12.7's local clock, so this host's local offset converts it. A 0.x
    ``start_time`` is not converted: it is kept as it is.
    """
    try:
        return datetime.strptime(old_run_dir.name, RUN_ID_FORMAT).astimezone()
    except ValueError:
        return datetime.fromtimestamp(old_run_dir.stat().st_mtime, tz=UTC)


def _row_key(row: dict[str, Any]) -> tuple[str, str, int]:
    return row.get("variant_id") or "default", row.get("task_id") or "", row.get("replicate_index") or 0


def _objects(record: dict[str, Any], field: str, model: type[BaseModel] | None = None) -> list[dict[str, Any]]:
    """The entries of an untrusted list field that are objects (and valid ``model``s); a
    malformed entry is logged and skipped, never a reason to abort the whole migration."""
    entries = record.get(field) or []
    if not isinstance(entries, list):
        logger.warning("skipping %s in %s: it is not a list", field, RUN_JSON)
        return []
    kept = [entry for entry in entries if isinstance(entry, dict) and (model is None or _valid(model, entry))]
    if len(kept) != len(entries):
        logger.warning("skipping %d malformed %s entries in %s", len(entries) - len(kept), field, RUN_JSON)
    return kept


def _valid(model: type[BaseModel], entry: dict[str, Any]) -> bool:
    try:
        model.model_validate(entry)
    except ValidationError:
        return False
    return True


def _read_json(path: Path) -> dict[str, Any] | None:
    """One untrusted JSON file, or ``None`` when it is absent, a symlink, or will not read."""
    if path.is_symlink():
        logger.warning("refusing %s: a symlink could point anywhere on the host", path)
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as error:
        logger.warning("%s is not valid JSON", path, exc_info=error)
        return None
    return loaded if isinstance(loaded, dict) else None

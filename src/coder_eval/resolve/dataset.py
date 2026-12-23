"""``dataset:`` fan-out: one task file becomes one ``TaskDefinition`` per row.

It runs before variant resolution, which is what makes "a variant cannot override the dataset"
an invariant rather than a convention.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.task import TaskDefinition


_SMOKE_SAMPLE_SEED = 0
"""Fixed seed for the ``--sample`` uniform draw: a smoke sample is reproducible run to run,
just not first-path-biased the way a raw slice would be."""

_ROW_VAR_PATTERN = re.compile(r"\$\{row\.([A-Za-z_][A-Za-z0-9_]*)\}")
_ROW_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file into a list of dicts, tolerating blank lines.

    Raises:
        FileNotFoundError: The file does not exist.
        ValueError: A line is not valid JSON, or is not a JSON object.
    """
    if not path.exists():
        raise FileNotFoundError(f"Dataset file not found: {path}")
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as f:
        for line_num, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"Dataset {path}: invalid JSON on line {line_num}: {e}") from e
            if not isinstance(row, dict):
                raise ValueError(f"Dataset {path}: row on line {line_num} is not a JSON object: {row!r}")
            rows.append(row)
    return rows


def _resolve_path(p: str, task_file_dir: Path) -> Path:
    path = Path(p)
    return path if path.is_absolute() else (task_file_dir / path).resolve()


def _load_dataset_rows(dataset: Dataset, task_file_dir: Path) -> list[dict[str, Any]]:
    """Load the rows from the inline list or from the JSONL files, in declared order."""
    if dataset.rows is not None:
        return [dict(r) for r in dataset.rows]
    rows: list[dict[str, Any]] = []
    for p in dataset.paths or ():
        rows.extend(_load_jsonl(_resolve_path(p, task_file_dir)))
    return rows


def derived_sample_seed(run_id: str, task_id: str) -> int:
    """The seed of an unseeded stratified draw: the first 8 bytes of ``sha256(run_id NUL task_id)``."""
    digest = hashlib.sha256(f"{run_id}\0{task_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _stratified_sample(
    rows: list[dict[str, Any]],
    field: str,
    n: int,
    seed: int | None,
) -> list[dict[str, Any]]:
    """Randomly keep up to ``n`` rows per stratum, keyed on ``str(row[field])``.

    A stratum of at most ``n`` rows is taken whole. First-seen stratum order is preserved; a
    sampled stratum keeps its drawn order. A row missing ``field`` falls into the ``""``
    stratum. ``seed=None`` draws from OS entropy; the plan always passes a seed.
    """
    rng = random.Random(seed)  # noqa: S311 — dataset coverage, not a security token
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row.get(field, "")), []).append(row)
    out: list[dict[str, Any]] = []
    for grp in groups.values():
        out.extend(grp if len(grp) <= n else rng.sample(grp, n))
    return out


def _substitute_row_in_str(s: str, row: dict[str, Any]) -> str:
    """Replace every ``${row.<field>}`` with that row's scalar value.

    Raises:
        KeyError: The row has no such field.
        TypeError: The value is a dict or a list.
    """

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in row:
            raise KeyError(f"${{row.{key}}}: key not found (available: {sorted(row.keys())})")
        value = row[key]
        if isinstance(value, dict | list):
            raise TypeError(
                f"${{row.{key}}}: value must be a scalar (str/int/float/bool/None), got {type(value).__name__}"
            )
        return "" if value is None else str(value)

    return _ROW_VAR_PATTERN.sub(replace, s)


def _substitute_row_in_tree(obj: Any, row: dict[str, Any]) -> Any:
    """Substitute ``${row.X}`` in every string leaf of a nested dict/list structure."""
    if isinstance(obj, str):
        return _substitute_row_in_str(obj, row)
    if isinstance(obj, list):
        return [_substitute_row_in_tree(x, row) for x in obj]
    if isinstance(obj, dict):
        return {k: _substitute_row_in_tree(v, row) for k, v in obj.items()}
    return obj


def _check_row_ids(rows: Sequence[dict[str, Any]], *, task_id: str, id_field: str) -> None:
    """Refuse, in row order, a row without ``id_field``, a malformed row id, or a repeated one.

    Raises:
        ValueError: The first row that breaks one of the three rules.
    """
    seen_ids: set[str] = set()
    for i, row in enumerate(rows):
        if id_field not in row:
            raise ValueError(f"Dataset row {i} for task '{task_id}' missing id_field '{id_field}': {row}")
        row_id = str(row[id_field])
        if not _ROW_ID_PATTERN.fullmatch(row_id):
            raise ValueError(
                f"Dataset row id {row_id!r} must match {_ROW_ID_PATTERN.pattern}"
                + " (letters, digits, underscore, hyphen, dot)"
            )
        if row_id in seen_ids:
            raise ValueError(f"Duplicate dataset row id for task '{task_id}': {row_id!r}")
        seen_ids.add(row_id)


def expand_dataset(
    task: TaskDefinition,
    task_file_dir: Path,
    max_rows: int | None = None,
    sample_per_stratum: int | None = None,
    *,
    run_id: str | None = None,
) -> list[TaskDefinition]:
    """Fan a task with a ``dataset:`` out into one ``TaskDefinition`` per row.

    A task without one passes through as ``[task]``, the same object. Each expanded task gets
    ``task_id`` rewritten to ``"<task_id>/<row_id>"``, its ``dataset`` cleared so nothing
    re-expands it, and ``${row.<field>}`` substituted in ``initial_prompt``, in each of
    ``simulation.turns`` and in every string leaf of ``success_criteria``. Row ids become
    directory names, so they are pattern-checked; every row is checked before any sampling, so a
    draw cannot hide a bad row.

    Args:
        task: The task, which may carry a dataset.
        task_file_dir: The directory of the source task YAML.
        max_rows: The ``--sample`` cap — a fixed-seed uniform draw over the whole dataset.
            Beats both ``sample_per_stratum`` sources.
        sample_per_stratum: Overrides ``dataset.sample_per_stratum``, so a runner can cap
            without editing the YAML. Ignored under ``max_rows``.
        run_id: The run the plan compiles for; it seeds an unseeded ``sample_per_stratum``
            draw. ``None`` draws from OS entropy, for a caller with no run.

    Returns:
        The expanded tasks, or ``[task]`` when there is no dataset.

    Raises:
        ValueError: The dataset is empty, a row lacks ``id_field``, a row id is malformed, or
            two rows share one.
        FileNotFoundError: A dataset path does not exist.
        TaskResolutionError: A ``${row.<field>}`` names a key the row does not have, or a dict
            or list value, or the filled-in task does not validate (a sentinel label, for
            example); the message names the row's index in the dataset and its id.
    """
    if task.dataset is None:
        return [task]

    rows = _load_dataset_rows(task.dataset, task_file_dir)
    if not rows:
        raise ValueError(f"Dataset for task '{task.task_id}' is empty")
    ds = task.dataset
    _check_row_ids(rows, task_id=task.task_id, id_field=ds.id_field)
    index_of = {str(row[ds.id_field]): i for i, row in enumerate(rows)}
    drawn = _drawn_rows(rows, ds, task.task_id, max_rows=max_rows, sample_per_stratum=sample_per_stratum, run_id=run_id)
    expanded: list[TaskDefinition] = []
    for row in drawn:
        row_id = str(row[ds.id_field])
        expanded.append(_expanded_row(task, row, row_id, index_of[row_id]))
    return expanded


def _drawn_rows(
    rows: list[dict[str, Any]],
    ds: Dataset,
    task_id: str,
    *,
    max_rows: int | None,
    sample_per_stratum: int | None,
    run_id: str | None,
) -> list[dict[str, Any]]:
    """The rows `expand_dataset` fans out: the ``--sample`` draw, else the stratified one, else all."""
    n_per_stratum = sample_per_stratum if sample_per_stratum is not None else ds.sample_per_stratum
    stratum_seed = ds.sample_seed
    if stratum_seed is None and run_id is not None:
        stratum_seed = derived_sample_seed(run_id, task_id)
    if max_rows is not None and max_rows < len(rows):
        return random.Random(_SMOKE_SAMPLE_SEED).sample(rows, max_rows)  # noqa: S311 — dataset coverage, not a security token
    if max_rows is None and n_per_stratum is not None:
        return _stratified_sample(rows, ds.stratify_field, n_per_stratum, stratum_seed)
    return rows


def _expanded_row(task: TaskDefinition, row: dict[str, Any], row_id: str, index: int) -> TaskDefinition:
    """The task filled in from the row ``row_id``, ``index`` being the row's place in the dataset.

    Raises:
        TaskResolutionError: a ``${row.<field>}`` cannot be filled, or the filled-in task does not validate.
    """
    data = task.model_dump(exclude_unset=True)
    try:
        if isinstance(data.get("initial_prompt"), str):
            data["initial_prompt"] = _substitute_row_in_str(data["initial_prompt"], row)
        if isinstance(data.get("success_criteria"), list):
            data["success_criteria"] = [_substitute_row_in_tree(c, row) for c in data["success_criteria"]]
        if isinstance(simulation := data.get("simulation"), dict) and isinstance(simulation.get("turns"), list):
            simulation["turns"] = [_substitute_row_in_str(turn, row) for turn in simulation["turns"]]
    except (KeyError, TypeError) as exc:
        raise _row_error(task, index, row_id, exc.args[0] if exc.args else exc) from exc
    data["suite_id"] = task.task_id
    data["row_id"] = row_id
    data["task_id"] = f"{task.task_id}/{row_id}"
    data["dataset"] = None
    try:
        return TaskDefinition(**data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        )
        raise _row_error(task, index, row_id, problems) from exc


def _row_error(task: TaskDefinition, index: int, row_id: str, detail: object) -> TaskResolutionError:
    """The refusal of one dataset row, naming its index in the dataset and its id."""
    return TaskResolutionError(
        f"Dataset row {index} (id {row_id!r}) for task {task.task_id!r}: {detail}", path="dataset"
    )

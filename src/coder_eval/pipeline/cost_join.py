"""Join the LiteLLM proxy's real per-call cost onto a run's turns, by one correlation header.

On the gateway backend the real ``usage.cost`` never reaches the host: a proxy-side callback
writes one JSONL record per call (`tools/litellm_proxy/cost_logger.py`), tagged with the one header the
agent was told to send (:mod:`coder_eval.kernel.cost_tag`). `apply_actual_cost` credits each
``(turn, attempt)`` entry with exactly its own calls. Pure over the frozen trajectory;
`pipeline/execute_records.py` is the caller.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from coder_eval.kernel.pricing import total_cost
from coder_eval.kernel.stored_line import fresh_input, json_object
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Cost, ReplicateKey, Usage, reports_tokens
from coder_eval.schema.records.extension import ModelSpend, ProviderCall, TurnEntry, with_extension
from coder_eval.schema.records.views import trajectory_extension


logger = logging.getLogger(__name__)


def load_cost_records(path: str | Path) -> list[dict[str, Any]]:
    """The proxy's JSONL cost log as rows; a missing file, a blank or a garbled line is skipped.

    A byte that is not UTF-8 is replaced, so its line parses or is skipped as garbled.

    Streamed line by line: the log is append-only and shared across runs, so it is never loaded
    as one string, and `apply_actual_cost` filters it to one execution.
    """
    found = Path(path)
    if not found.is_file():
        return []
    records: list[dict[str, Any]] = []
    with found.open(encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            loaded = json_object(raw.strip())
            if loaded is not None:
                records.append(loaded)
    return records


def apply_actual_cost(
    trajectory: Trajectory, *, run_id: str, key: ReplicateKey, nonce: str, records: Sequence[Mapping[str, Any]]
) -> tuple[Trajectory, Cost, int]:
    """The trajectory with each ``(turn, attempt)`` entry priced by its own proxy calls.

    Rows are filtered to this execution — ``run_id``, ``key`` and ``nonce`` all equal — and
    grouped by ``(turn, attempt)``. A group credits its entry only when every usable call has a
    cost; a call with no cost and no tokens is ignored, a call with tokens and no cost blocks the
    group, and both are logged. An uncredited entry is unchanged, so no spend is ever dropped; a
    group that matches no turn is logged and makes the second member incomplete, because its spend
    is not booked.
    Rows of this run and key under another nonce belong to another execution of it (a crashed
    first execution the resume replaced); when they are all there is, one warning says so. The
    second member is `total_cost` over the new entry costs, which the caller folds the execution
    record from; the third is how many entries were credited. A credited split keeps no model cost.
    ``final_metrics.total_cost_usd``, when the trajectory has ``final_metrics``, is the second member's ``usd``.

    Raises:
        ValueError: a matching row is malformed. Rows are validated before any entry is built,
            so a bad row leaves the whole trajectory on its static pricing.
    """
    extension = trajectory_extension(trajectory)
    if extension is None:
        return trajectory, Cost(), 0
    mine = _mine(records, run_id=run_id, key=key, nonce=nonce)
    if not mine:
        _warn_other_executions(records, run_id=run_id, key=key)
    groups = _grouped(mine)
    creditable = {slot: calls for slot, calls in groups.items() if calls is not None}
    entries: list[TurnEntry] = []
    credited = 0
    for entry in extension.turns:
        calls = creditable.get((entry.turn, entry.attempt))
        if calls is None:
            entries.append(entry)
            continue
        usd = sum(call.cost.usd for call in calls if call.cost.usd is not None)
        update: dict[str, object] = {"provider_calls": calls, "cost": Cost(usd=usd, source="proxy_actual")}
        if entry.by_model is not None:
            update["by_model"] = {model: ModelSpend(usage=spend.usage) for model, spend in entry.by_model.items()}
        entries.append(entry.model_copy(update=update))
        credited += 1
    orphans = sorted(set(groups) - {(entry.turn, entry.attempt) for entry in extension.turns})
    if orphans:
        logger.warning(
            "LiteLLM actual-cost: %d record group(s) %s matched no turn of run=%s key=%s; spend unbooked",
            len(orphans),
            orphans,
            run_id,
            key,
        )
    rolled = total_cost([entry.cost for entry in entries if entry.cost is not None])
    if orphans:
        rolled = rolled.model_copy(update={"complete": False})
    metrics = trajectory.final_metrics
    updated = trajectory.model_copy(
        update={
            "extra": with_extension(None, extension.model_copy(update={"turns": entries, "cost": rolled})),
            "final_metrics": None if metrics is None else metrics.model_copy(update={"total_cost_usd": rolled.usd}),
        }
    )
    return updated, rolled, credited


def _mine(
    records: Sequence[Mapping[str, Any]], *, run_id: str, key: ReplicateKey, nonce: str
) -> list[Mapping[str, Any]]:
    return [record for record in _of_key(records, run_id=run_id, key=key) if record.get("nonce") == nonce]


def _warn_other_executions(records: Sequence[Mapping[str, Any]], *, run_id: str, key: ReplicateKey) -> None:
    others = {record.get("nonce") for record in _of_key(records, run_id=run_id, key=key)}
    if others:
        logger.warning(
            "LiteLLM actual-cost: no record of this execution of run=%s key=%s; %d other nonce(s) %s skipped",
            run_id,
            key,
            len(others),
            sorted(str(nonce) for nonce in others),
        )


def _of_key(records: Sequence[Mapping[str, Any]], *, run_id: str, key: ReplicateKey) -> list[Mapping[str, Any]]:
    wanted = f"{key.variant_id}/{key.task_id}/{key.replicate}"
    return [record for record in records if record.get("run_id") == run_id and record.get("key") == wanted]


def _grouped(records: Sequence[Mapping[str, Any]]) -> dict[tuple[int, int], list[ProviderCall] | None]:
    """Each ``(turn, attempt)`` slot's usable calls, or ``None`` when the group cannot be credited.

    Raises:
        ValueError: a row's ``turn`` or ``attempt`` is not an integer, its ``cost`` is not a number, or a
            bucket is malformed.
    """
    by_slot: dict[tuple[int, int], list[ProviderCall]] = defaultdict(list)
    for record in records:
        by_slot[_slot(record)].append(_call(record))
    groups: dict[tuple[int, int], list[ProviderCall] | None] = {}
    for slot, calls in by_slot.items():
        usable = [call for call in calls if call.cost.usd is not None or reports_tokens(call.usage)]
        unpriced = [call.call_id for call in usable if call.cost.usd is None]
        if usable and not unpriced:
            groups[slot] = usable
            continue
        groups[slot] = None
        reason = (
            f"{len(unpriced)}/{len(usable)} call(s) report usage but no cost {unpriced}" if usable else "no usable call"
        )
        logger.warning(
            "LiteLLM actual-cost: turn %d attempt %d not fully priced (%s); the static estimate stays", *slot, reason
        )
    return groups


def _slot(record: Mapping[str, Any]) -> tuple[int, int]:
    turn, attempt = record.get("turn"), record.get("attempt")
    if isinstance(turn, bool) or isinstance(attempt, bool) or not isinstance(turn, int) or not isinstance(attempt, int):
        raise ValueError(f"cost record turn/attempt must be integers, got {turn!r}/{attempt!r}")
    return turn, attempt


def _call(record: Mapping[str, Any]) -> ProviderCall:
    """One row as a call; a ``cost`` of ``None`` is an unpriced call.

    ``input`` is the full prompt, the cache buckets included. A ``None`` cache bucket is one the
    provider does not have (the callback writes ``None`` when neither usage shape names it), so it
    takes nothing from the prompt count; cache buckets above the prompt count leave the fresh slice
    unmeasured (ADR 0008#fresh-input-never-clipped).

    Raises:
        ValueError: the ``cost`` is a bool or not a number, or a bucket is malformed (`_count`).
    """
    usd = record.get("cost")
    if usd is not None and (isinstance(usd, bool) or not isinstance(usd, int | float)):
        raise ValueError(f"cost record cost must be a number, got {usd!r}")
    read, write = _count(record.get("cache_read")), _count(record.get("cache_write"))
    return ProviderCall(
        call_id=_text(record.get("call_id")),
        cost=Cost(usd=usd, source="proxy_actual") if usd is not None else Cost(),
        usage=Usage(
            uncached_input=fresh_input(_count(record.get("input")), read or 0, write or 0),
            output=_count(record.get("output")),
            cache_creation=write,
            cache_read=read,
        ),
    )


def _count(value: Any) -> int | None:
    """A token bucket: ``None`` when the row did not carry it, a whole non-negative number otherwise.

    Raises:
        ValueError: the bucket is not a number, not finite, negative or fractional. The callback
            filters bools, NaN and Inf at its own boundary; a row that carries one anyway is
            malformed, and a malformed row leaves the whole trajectory on its static pricing.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"cost record token bucket must be a finite number or null, got {value!r}")
    if value < 0 or int(value) != value:
        raise ValueError(f"cost record token bucket must be a whole non-negative number, got {value!r}")
    return int(value)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None

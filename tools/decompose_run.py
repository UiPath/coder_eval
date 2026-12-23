"""Decompose recorded turns into the four wall-clock buckets, per harness.

Reads `task.json` files, groups their turns by `agent_type`, and prints the
mean generation / tool / startup / teardown against the mean turn duration,
plus the residual as a percentage of wall clock. A healthy harness reconciles
to well under 1%. The tool bucket is the UNION of the command intervals, never
their sum — tool calls overlap, and summing them books the overlap twice.

    uv run python -m tools.decompose_run runs/<run>/default/*/00/task.json

Pass `--max-residual-pct` to turn the report into a GATE: a non-zero exit when
any single turn's |residual| exceeds that share of its own wall clock. The gate
is TWO-SIDED: a bucket that claims less time than the turn holds is the defect
this file exists to find, and `abs(share)` covers both signs. The identity it
checks is Identity 2 of `coder_eval/kernel/timing.py`.

It is an independent sensor by design: it reads the `task.json` dicts, selects
the main-thread spans itself and computes its own union, then checks the stored
`tool_union_ms` against it. It needs live runs, not fixtures: `make test-smoke` runs it.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from coder_eval.kernel.timing import bounded_spans, union_ms


# A stored `tool_union_ms` and the union computed here should be the same
# number; JSON round-tripping is the only slack, so the tolerance is absolute
# and tiny.
_UNION_TOLERANCE_MS = 1e-6

type Turn = Mapping[str, Any]
type Buckets = tuple[float, float, float, float, float]
"""(wall_ms, generation_ms, tool_ms, startup_ms, teardown_ms) for one turn."""


class InvalidTurnError(ValueError):
    """A turn whose stamps cannot be read: one does not parse, or aware and naive stamps mix."""


def _stamp(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidTurnError(f"a stamp is {value!r}, not an ISO string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidTurnError(str(exc)) from exc


def _records(turn: Turn, name: str) -> list[Mapping[str, Any]]:
    """``turn[name]`` as a list of mappings; a missing or null list is empty."""
    value: object = turn.get(name) or []
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise InvalidTurnError(f"{name} is not a list of objects")
    return value


def _tool_use_ids(message: Mapping[str, Any]) -> list[str]:
    value: object = message.get("tool_use_ids") or []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidTurnError("tool_use_ids is not a list of strings")
    return value


def _main_thread_spans(turn: Turn) -> list[tuple[datetime, datetime]]:
    """The bounded spans of the commands that no sub-agent message claims."""
    sub_agent_tool_ids = {
        tool_id
        for message in _records(turn, "messages")
        if message.get("role") == "assistant" and message.get("parent_tool_use_id") is not None
        for tool_id in _tool_use_ids(message)
    }
    commands = _records(turn, "commands")
    return bounded_spans(
        (_stamp(command.get("execution_started_at")), _stamp(command.get("execution_completed_at")))
        for command in commands
        if command.get("tool_id") not in sub_agent_tool_ids
    )


def _tool_ms(turn: Turn) -> float:
    """Wall ms this turn's MAIN-THREAD tools occupied — the UNION, not the sum.

    Do not "simplify" it into reading `tool_union_ms`; `_union_breach` is how
    that field is verified, not how this is computed.
    """
    try:
        return union_ms(_main_thread_spans(turn))
    except TypeError as exc:
        raise InvalidTurnError(str(exc)) from exc


def _union_breach(turn: Turn) -> str | None:
    """The stored `tool_union_ms` disagrees with what we just computed, if so.

    Skips when the field is absent. A disagreement is its own named breach,
    distinct from a residual breach: the producer and an independent
    recomputation of one bucket do not agree about its value.
    """
    stored = turn.get("tool_union_ms")
    if not isinstance(stored, (int, float)):
        return None
    computed = _tool_ms(turn)
    if abs(stored - computed) <= _UNION_TOLERANCE_MS:
        return None
    return (
        f"tool_union_ms={stored:.6f}ms but this turn's main-thread command spans union to "
        + f"{computed:.6f}ms (off by {stored - computed:+.6f}ms)"
    )


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _turn_buckets(turn: Turn) -> Buckets | None:
    """The buckets of one turn; None when the turn was never timed at all.

    A bucket the harness could not measure counts as 0 toward the sums while
    the turn still contributes its wall clock, so an unmeasured bucket shows up
    as residual rather than silently vanishing.
    """
    duration_seconds = turn.get("duration_seconds")
    if not isinstance(duration_seconds, (int, float)):
        return None
    # MAIN THREAD ONLY. A sub-agent's generations are tagged with the spawning
    # Agent call's tool_use_id, and that call's own interval already spans the
    # sub-agent's entire run. Counting both books the sub-agent twice.
    generation_ms = sum(
        _number(message.get("generation_duration_ms"))
        for message in _records(turn, "messages")
        if message.get("role") == "assistant" and message.get("parent_tool_use_id") is None
    )
    return (
        duration_seconds * 1000.0,
        generation_ms,
        _tool_ms(turn),
        _number(turn.get("harness_startup_ms")),
        _number(turn.get("harness_teardown_ms")),
    )


def _residual_ms(buckets: Buckets) -> float:
    wall, gen, tool, up, down = buckets
    return wall - gen - tool - up - down


def _never_measured(turn: Turn) -> bool:
    """True when the harness recorded NO generation window for this turn.

    Both head and tail `None` means the turn had nothing measurable, so a 100%
    residual here is an artifact of the absence. One of the two set and the
    other `None` is NOT skipped: that IS a real unmeasured bucket, and
    `_turn_buckets` counts it as 0.0 so it surfaces as residual.
    """
    return turn.get("harness_startup_ms") is None and turn.get("harness_teardown_ms") is None


def _arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_json", nargs="+", type=Path, help="task.json files to decompose")
    parser.add_argument(
        "--max-residual-pct",
        type=float,
        default=None,
        help="fail (exit 1) if any gateable turn's |residual| exceeds this share of its own wall clock",
    )
    parser.add_argument(
        "--min-turn-ms",
        type=float,
        default=1000.0,
        help="turns shorter than this are excluded from the share columns and the gate (default 1000)",
    )
    parser.add_argument(
        "--include-crashed",
        action="store_true",
        help="keep crashed and never-measured turns instead of skipping them",
    )
    return parser.parse_args(argv)


@dataclass
class _Corpus:
    """The turns read, by harness, and every turn left out with the reason it was left out.

    Each row carries its path and turn index: a breach that cannot name the
    file it came from is a gate nobody can act on.
    """

    by_harness: dict[str, list[tuple[Path, int, Buckets]]] = field(default_factory=lambda: defaultdict(list))
    skipped_crashed: int = 0
    skipped_no_window: int = 0
    skipped_untimed: int = 0
    union_breaches: list[tuple[str, Path, int, str]] = field(default_factory=list)
    invalid: list[tuple[Path, int, str]] = field(default_factory=list)


def _read(paths: Sequence[Path], *, include_crashed: bool) -> _Corpus:
    corpus = _Corpus()
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"skipping {path}: {exc}", file=sys.stderr)
            continue
        harness = record.get("agent_type") or "unknown"
        for index, turn in enumerate(record.get("iterations") or []):
            _read_turn(corpus, harness, path, index, turn, include_crashed=include_crashed)
    return corpus


def _read_turn(corpus: _Corpus, harness: str, path: Path, index: int, turn: object, *, include_crashed: bool) -> None:
    if not isinstance(turn, Mapping):
        corpus.invalid.append((path, index, "the turn is not an object"))
        return
    # Filter on the TURN, never on the record's `final_status`: a SUCCESS record
    # can hold a crashed turn across a retry, and an `execute` corpus is all
    # NOT_GRADED. The two conditions are counted INDEPENDENTLY; a turn matching
    # both is counted under each.
    crashed = turn.get("crashed") is True
    no_window = _never_measured(turn)
    if not include_crashed and (crashed or no_window):
        corpus.skipped_crashed += int(crashed)
        corpus.skipped_no_window += int(no_window)
        return
    try:
        buckets = _turn_buckets(turn)
    except InvalidTurnError as exc:
        corpus.invalid.append((path, index, str(exc)))
        return
    if buckets is None:
        corpus.skipped_untimed += 1
        return
    breach = _union_breach(turn)
    if breach is not None:
        corpus.union_breaches.append((harness, path, index, breach))
    corpus.by_harness[harness].append((path, index, buckets))


@dataclass
class _Report:
    worst_share: float = 0.0
    worst_turn: float = 0.0
    skipped_short: int = 0
    gateable_total: int = 0
    breaches: list[tuple[str, float, float, float, Path, int]] = field(default_factory=list)


def _report_harness(
    report: _Report, harness: str, rows: list[tuple[Path, int, Buckets]], args: argparse.Namespace
) -> str:
    """One harness's row of the table; it adds its gateable turns and breaches to ``report``."""
    turns = [buckets for _, _, buckets in rows]
    n = len(turns)
    wall, gen, tool, up, down = (sum(col) / n for col in zip(*turns, strict=True))
    residual = wall - gen - tool - up - down
    share = (residual / wall * 100.0) if wall else 0.0
    # The MEAN residual can hide an outlier by cancellation, so report the
    # worst single turn beside it; that is the real bound.
    per_turn = max(abs(_residual_ms(buckets)) for buckets in turns)
    report.worst_share = max(report.worst_share, abs(share))
    report.worst_turn = max(report.worst_turn, per_turn)

    # Per-turn |residual| as a share of that turn's OWN wall clock. Short turns
    # are out of the share columns and out of the gate, but stay in the means.
    shares: list[tuple[float, Path, int, Buckets]] = []
    for path, index, buckets in rows:
        turn_wall = buckets[0]
        if turn_wall <= 0 or turn_wall < args.min_turn_ms:
            report.skipped_short += 1
            continue
        shares.append((abs(_residual_ms(buckets)) / turn_wall * 100.0, path, index, buckets))
    report.gateable_total += len(shares)
    if shares:
        med_col = f"{statistics.median(s for s, _, _, _ in shares):>6.3f}%"
        worst_col = f"{max(s for s, _, _, _ in shares):>8.3f}%"
    else:
        med_col = f"{'—':>7}"
        worst_col = f"{'—':>9}"
    if args.max_residual_pct is not None:
        report.breaches.extend(
            (harness, turn_share, _residual_ms(buckets), buckets[0], path, index)
            for turn_share, path, index, buckets in shares
            if turn_share > args.max_residual_pct
        )
    return (
        f"{harness:<14} {n:>3} {wall:>9.1f}ms {gen:>10.1f}ms {tool:>8.1f}ms "
        + f"{up:>8.1f}ms {down:>8.1f}ms {residual:>9.3f}ms {share:>6.2f}% {per_turn:>9.3f}ms "
        + f"{len(shares):>6} {med_col} {worst_col}"
    )


def _print_table(corpus: _Corpus, args: argparse.Namespace) -> _Report:
    header = (
        f"{'harness':<14} {'n':>3} {'wall':>10} {'generation':>11} {'tool':>9} "
        + f"{'startup':>9} {'teardown':>9} {'residual':>10} {'%':>7} {'worst turn':>11} "
        + f"{'gated':>6} {'med|%|':>7} {'worst|%|':>9}"
    )
    print(header)
    print("-" * len(header))
    report = _Report()
    for harness in sorted(corpus.by_harness):
        print(_report_harness(report, harness, corpus.by_harness[harness], args))
    print(f"\nworst mean |residual| = {report.worst_share:.2f}% of wall clock")
    print(f"worst single-turn |residual| = {report.worst_turn:.3f}ms")
    print(
        f"skipped: {corpus.skipped_crashed} crashed, {corpus.skipped_no_window} no-window "
        + f"(a turn can be both), {corpus.skipped_untimed} untimed, "
        + f"{report.skipped_short} short (< {args.min_turn_ms:.0f}ms)"
    )
    return report


def _print_problems(corpus: _Corpus) -> None:
    if corpus.invalid:
        print(f"\n{len(corpus.invalid)} turn(s) could not be read:", file=sys.stderr)
        for path, index, why in corpus.invalid:
            print(f"  {path} turn {index}: {why}", file=sys.stderr)
    if corpus.union_breaches:
        print(f"\nSTORED TOOL UNION disagrees on {len(corpus.union_breaches)} turn(s):", file=sys.stderr)
        for harness, path, index, detail in corpus.union_breaches:
            print(f"  {harness:<14} {path} turn {index}: {detail}", file=sys.stderr)


def _verdict(report: _Report, max_residual_pct: float | None) -> int:
    if not report.gateable_total:
        # A gate that passes because it measured nothing only passes when none was asked for.
        print("no gateable turns", file=sys.stderr)
        return 1 if max_residual_pct is not None else 0
    if max_residual_pct is None:
        return 0
    if not report.breaches:
        print(f"\ngate OK: every one of {report.gateable_total} gateable turns is within {max_residual_pct}%")
        return 0
    print(f"\ngate FAILED: {len(report.breaches)} turn(s) over {max_residual_pct}% of wall clock", file=sys.stderr)
    for harness, turn_share, residual_ms, turn_wall, path, index in sorted(report.breaches, key=lambda b: -b[1]):
        print(
            f"  {harness:<14} {turn_share:>8.3f}%  residual {residual_ms:>10.3f}ms  "
            + f"wall {turn_wall:>10.1f}ms  {path} turn {index}",
            file=sys.stderr,
        )
    return 1


def main(argv: Sequence[str]) -> int:
    args = _arguments(argv)
    corpus = _read(args.task_json, include_crashed=args.include_crashed)
    if not corpus.by_harness:
        _print_problems(corpus)
        print("no timed turns found", file=sys.stderr)
        return 1
    report = _print_table(corpus, args)
    _print_problems(corpus)
    # BEFORE the no-gateable-turns arm: neither is a residual question, so
    # neither depends on a turn being long enough to gate on.
    if corpus.union_breaches or corpus.invalid:
        return 1
    return _verdict(report, args.max_residual_pct)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""The live-verdict contract checks: how a verdict proves it is deterministic and monotonic.

`assert_contract_cases` and `assert_permutation_invariant` replay a case's prefixes against a
verdict; `contract_cases` is how R08 reads what an entry ships. The case data they read
(`ContractCase`, `LiveCase`, `ToolCallSpec`, `trajectory_of`) lives in `grading.live_cases`.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Protocol

from coder_eval.grading.live_cases import ContractCase, LiveCase, ToolCallSpec, trajectory_of
from coder_eval.kernel.ports import LiveVerdict, Verdict
from coder_eval.schema.records import views
from coder_eval.schema.records.atif import Trajectory


__all__ = [
    "PERMUTATION_SEED",
    "LiveEntry",
    "assert_contract_cases",
    "assert_permutation_invariant",
    "contract_cases",
]


class LiveEntry(Protocol):
    """What a criterion registry entry says about its live half: the verdict class and its cases."""

    @property
    def type_name(self) -> str: ...

    @property
    def live(self) -> Callable[[Any], LiveVerdict] | None: ...

    @property
    def cases(self) -> tuple[LiveCase, ...]: ...


def assert_contract_cases(verdict: LiveVerdict, cases: Sequence[ContractCase]) -> None:
    """A live criterion is deterministic and monotonic, and answers what the case expects.

    Deterministic: the same trajectory gives the same answer twice. Monotonic: once it says
    ``pass`` or ``fail`` it never returns to ``undecided`` or flips. Both are promises the
    protocol makes and no type can hold.

    Raises:
        AssertionError: a case's expectation, determinism or monotonicity fails, naming the case
            and the prefix index.
    """
    for case in cases:
        _walk(verdict, case.prefixes, case.expected, label=case.name)


def _walk(
    verdict: LiveVerdict, prefixes: Sequence[Trajectory], expected: Sequence[Verdict] | None, *, label: str
) -> None:
    settled: Verdict | None = None
    for index, trajectory in enumerate(prefixes):
        first = verdict.decide(trajectory)
        again = verdict.decide(trajectory)
        where = f"{label} prefix {index}"
        if first != again:
            raise AssertionError(f"{where}: asked twice, answered {first!r} then {again!r}; a verdict is a function")
        if expected is not None and first != expected[index]:
            raise AssertionError(f"{where}: expected {expected[index]!r}, answered {first!r}")
        if settled is not None and first != settled:
            raise AssertionError(
                f"{where}: answered {first!r} after settling on {settled!r}; a verdict never goes back"
            )
        if first != "undecided":
            settled = first


PERMUTATION_SEED = 7919
"""One seed, so every run replays the same shuffles: a flaky gate erodes trust faster than it finds bugs."""


def assert_permutation_invariant(
    verdict: LiveVerdict, case: ContractCase, *, shuffles: int = 5, seed: int = PERMUTATION_SEED
) -> None:
    """Determinism and monotonicity hold on seeded reorderings of the case's calls.

    The authored order is one trajectory; a verdict read off the LATEST call looks monotone on
    it and flips on a reordering. Each shuffle is renumbered — ``sequence`` reassigned in the new
    order — so a verdict that sorts by it is probed too. The expected verdicts are not asserted
    here: a reordering may legitimately change them. A case of one or two calls has few orders,
    so the seeded rounds repeat the authored one; the layer earns its keep on longer cases.

    Raises:
        AssertionError: a shuffle breaks determinism or monotonicity, naming the shuffle.
    """
    calls = _specs_of(case.prefixes[-1]) if case.prefixes else []
    rng = random.Random(seed)  # noqa: S311 — a seeded replay, not a secret
    for round_no in range(shuffles):
        shuffled = list(calls)
        rng.shuffle(shuffled)
        renumbered = [replace(spec, sequence=None) for spec in shuffled]
        prefixes = [trajectory_of(renumbered[:length]) for length in range(len(renumbered) + 1)]
        _walk(verdict, prefixes, None, label=f"{case.name} [shuffle {round_no + 1}/{shuffles}, seed {seed}]")


def _specs_of(trajectory: Trajectory) -> list[ToolCallSpec]:
    """The calls a synthetic trajectory holds, as the specs that would rebuild it."""
    return [
        ToolCallSpec(
            tool=call.tool_name,
            native_name=call.native_name,
            parameters=dict(call.parameters),
            status=call.result_status,
            turn=call.turn,
            attempt=call.attempt,
            thread_id=call.thread_id,
            result=call.result_summary,
        )
        for call in views.tool_calls(trajectory)
    ]


def contract_cases(entry: LiveEntry) -> tuple[LiveCase, ...]:
    """The cases a live entry ships, once they are complete enough to prove anything.

    Raises:
        AssertionError: the entry carries a verdict but no case, or some polarity an instance in
            the cases claims decidable is the terminal verdict of no case — that decision path
            would go unproven.
    """
    if entry.live is None:
        return ()
    cases = tuple(entry.cases)
    if not cases:
        raise AssertionError(f"{entry.type_name}: a live criterion ships contract cases, and this one ships none")
    claimed = {polarity for live_case in cases for polarity in live_case.criterion.live_decidable_polarities()}
    reached = {live_case.case.expected[-1] for live_case in cases if live_case.case.expected}
    for polarity in sorted(claimed - reached):
        raise AssertionError(
            f"{entry.type_name}: the cases claim polarity {polarity!r} is live-decidable, but no case reaches it"
        )
    return cases

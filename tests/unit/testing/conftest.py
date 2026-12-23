"""Shared shapes for the kit's own tests: a contract and a stub harness that replays a stream."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import ClassVar

from coder_eval.kernel.facts import Fact
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.harness_contract import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    UsageGranularity,
)
from coder_eval.schema.records.common import AttemptOutcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine


def contract(
    *,
    basis: TimingBasis = TimingBasis.TURN_CLOCK,
    granularity: UsageGranularity = UsageGranularity.STEP,
    empty_turn_exempt: bool = False,
) -> HarnessContract:
    return HarnessContract(
        system_prompt=Enforcement.ENFORCED,
        system_prompt_semantics="append",
        plugin_skills=Enforcement.ENFORCED,
        permission_mode=Enforcement.ENFORCED,
        permission_modes=frozenset({PermissionMode.PLAN}),
        allowed_tools=Enforcement.ENFORCED,
        disallowed_tools=Enforcement.ENFORCED,
        cooperative_stop=True,
        usage_granularity=granularity,
        timing_basis=basis,
        empty_turn_exempt=empty_turn_exempt,
    )


class Stub:
    """A `Replayable` that counts the lines it is handed and yields no fact.

    ``finish`` is what it gives once a turn is over; nothing by default.
    """

    kind: ClassVar[str] = "pi"
    contract: ClassVar[HarnessContract] = contract()

    def __init__(self, finish: Callable[[AttemptOutcome], Iterable[Fact]] | None = None) -> None:
        self.seen = 0
        self._finish = finish

    def prepare_decoding(self, requested: Requested) -> None:
        del requested

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        _ = line.line
        self.seen += 1
        return ()

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        return self._finish(outcome) if self._finish is not None else ()


class ExemptStub(Stub):
    """The same stub under a contract that exempts a turn with no fact from the empty-turn rule."""

    contract = contract(empty_turn_exempt=True)


def stub_of(kind: str, base: type[Stub] = ExemptStub) -> Stub:
    """``base`` under ``kind``, for a stream that ``kind`` recorded."""
    return type(f"{base.__name__}Of", (base,), {"kind": kind})()

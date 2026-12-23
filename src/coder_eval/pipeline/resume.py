"""What a run does with one plan entry, given what the store already holds (arch#resolution-plan).

Resume is not a mode: a fresh run is the case where every key is `Pending`. The store's
`status` is the only input, so a torn record reads as `Pending` and is executed again.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Literal, assert_never

from coder_eval.pipeline.options import GRADE_ONLY, RunPhase
from coder_eval.pipeline.store_status import Executed, Graded, Pending, StoreStatus


type Decision = Literal["execute", "grade", "skip"]


def decide(status: StoreStatus, phases: AbstractSet[RunPhase]) -> Decision:
    """``Pending`` executes when an agent runs; ``Executed`` grades when asked; ``Graded`` is done,
    except under `GRADE_ONLY` (`evaluate`), which grades it again."""
    match status:
        case Pending():
            return "execute" if "execute" in phases else "skip"
        case Executed():
            return "grade" if "grade" in phases else "skip"
        case Graded():
            return "grade" if phases == GRADE_ONLY else "skip"
        case _:
            assert_never(status)

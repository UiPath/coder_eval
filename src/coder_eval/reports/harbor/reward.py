"""Harbor's reward file for one graded replicate: write a measured verdict, or write nothing.

Harbor's verifier reads ``reward.json`` (a flat ``dict[str, float]``) and records a missing one
as an infrastructure failure, distinct from a measured zero. So an ungraded row, a crash, a
timeout or an unmeasured score writes no file: a ``{"reward": 0.0}`` would turn "never measured"
into "measured and scored zero".
"""

from __future__ import annotations

import json
from pathlib import Path

from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import Measured, Unmeasured
from coder_eval.schema.status import ReportBucket


_MEASURED_BUCKETS: frozenset[ReportBucket] = frozenset({"succeeded", "failed"})
_MASKED = "writing no reward file so Harbor's missing-reward path masks the trial instead of scoring it 0.0"


class RewardRefusedError(Exception):
    """The run carries no measured verdict; the caller writes nothing."""


def compute_reward(store: RunStore) -> dict[str, float]:
    """Harbor's reward for the single replicate of ``store``: its last grade's weighted score.

    Raises:
        RewardRefusedError: The run plans more than one replicate, or its replicate has no
            execution, a status outside SUCCESS and the failed bucket, or an unmeasured score.
        RunStoreError: the run holds no ``plan.json``.
        ValidationError: ``plan.json`` does not read as a plan, or a grade names a criterion type that is
            not installed.
    """
    plan = store.read_plan()
    if len(plan.tasks) != 1:
        raise RewardRefusedError(
            f"{store.run_dir} has {len(plan.tasks)} plan entries, not one (no status, no score); {_MASKED}"
        )
    replicate = store.load(plan.tasks[0].key)
    if replicate.execution is None:
        raise RewardRefusedError(f"{store.run_dir} holds no execution record (no status, no score); {_MASKED}")
    value = replicate.status
    score = replicate.last_grade.weighted_score if replicate.last_grade is not None else Unmeasured()
    if replicate.category in _MEASURED_BUCKETS:
        match score:
            case Measured(value=measured):
                return {"reward": measured}
            case Unmeasured():
                pass
    raise RewardRefusedError(
        f"{store.run_dir} carries no measured verdict (status {value.value}, score {score.kind}); {_MASKED}"
    )


def write_reward(store: RunStore, out: Path) -> dict[str, float]:
    """Write ``{"reward": …}`` to ``out`` and return it. A refusal raises before anything is written."""
    rewards = compute_reward(store)
    store.export_file(out, json.dumps(rewards, indent=2) + "\n")
    return rewards

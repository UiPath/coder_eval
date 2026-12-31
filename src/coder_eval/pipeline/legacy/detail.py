"""One old criterion result into its typed ``CriterionResult.detail``.

0.12.7 discriminates on ``result_kind`` with a fallback that inferred the class from
``criterion_type``; the current records discriminate the payload instead, so the family names live here.
"""

from __future__ import annotations

from typing import Any

from coder_eval.pipeline.legacy.compat_values import JUDGE_TYPES
from coder_eval.pipeline.legacy.execution import usage_of
from coder_eval.schema.records.common import Cost, Usage
from coder_eval.schema.records.grade import ClassificationDetail, CriterionDetail, JudgeDetail


CLASSIFICATION_TYPES: frozenset[str] = frozenset({"classification_match", "skill_triggered"})

_GATING_WEIGHT = 1.0
_INFORMATIONAL_WEIGHT = 0.0


def criterion_weight(item: dict[str, Any]) -> float:
    """The old result carried no weight, only whether it gated. ``gating`` IS ``weight > 0``."""
    return _GATING_WEIGHT if item.get("gating", True) else _INFORMATIONAL_WEIGHT


def criterion_detail(item: dict[str, Any]) -> CriterionDetail | None:
    """The per-family payload, or ``None`` for a criterion whose family carries none."""
    kind = item.get("result_kind")
    criterion_type = item.get("criterion_type", "")
    if kind == "judge" or (kind is None and criterion_type in JUDGE_TYPES):
        return _judge_detail(item)
    if kind == "classification" or (kind is None and criterion_type in CLASSIFICATION_TYPES):
        return _classification_detail(item)
    return None


def _judge_detail(item: dict[str, Any]) -> JudgeDetail:
    return JudgeDetail(findings=list(item.get("findings") or []), transcript_file=item.get("transcript_path"))


def criterion_spend(item: dict[str, Any]) -> tuple[Usage | None, Cost | None]:
    """What a check's own model calls used and cost; ``None`` each for a result that recorded none."""
    usage = item.get("token_usage") or {}
    price = usage.get("total_cost_usd")
    return usage_of(usage) if usage else None, Cost(usd=price, source="rate_card") if price is not None else None


def _classification_detail(item: dict[str, Any]) -> ClassificationDetail:
    return ClassificationDetail(
        observed_label=item.get("observed_label", ""), expected_label=item.get("expected_label", "")
    )

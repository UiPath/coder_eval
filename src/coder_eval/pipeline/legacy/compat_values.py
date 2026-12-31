"""The conversions both halves of the projection do, in one place.

The old record measures in seconds and serialises a ``datetime`` the way pydantic does; the
records measure in milliseconds. These functions, the old name of the model-turn cap and the old
token keys are the whole of the difference. The old criterion types with a judge payload,
the old ``environment_info`` version and package keys and the old route kinds are here too, so
`compat` and the migration reader share one list of each.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any

from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.records.common import FailureBoundary, Measured, Score, Usage
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.status import FinalStatus, report_bucket


MAX_TURNS_EXHAUSTED = "MAX_TURNS_EXHAUSTED"
"""The 0.12.7 CLI's status name for the model-turn cap."""

JUDGE_TYPES: frozenset[str] = frozenset({"llm_judge", "agent_judge"})
"""The old criterion types whose result carries a judge payload when it names no ``result_kind``."""

VERSION_KEYS = ("coder_eval", "git_commit", "skills_git_commit")
"""The old ``environment_info`` keys that are `Versions` fields of the same name."""

PACKAGE_KEYS = ("anthropic", "openai", "pydantic", "uv", "claude_code_cli", "cli_version")
"""The old ``environment_info`` keys that land in `Versions.packages`."""

OLD_USAGE_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "uncached_input": "uncached_input_tokens",
        "output": "output_tokens",
        "cache_creation": "cache_creation_input_tokens",
        "cache_read": "cache_read_input_tokens",
    }
)
"""Each billed `Usage` bucket under the old ``TokenUsage`` key, in `Usage` order. ``reasoning`` has none."""

LEGACY_ROUTE_KINDS: Mapping[ApiBackend, str] = MappingProxyType(
    {ApiBackend.DIRECT: "anthropic_direct", ApiBackend.BEDROCK: "aws_bedrock", ApiBackend.LITELLM: "litellm"}
)
"""The route kinds 0.12.7 recorded; the bridge writes them, and the reader reads them back."""

LEGACY_BACKENDS: Mapping[str, ApiBackend] = MappingProxyType(
    {name: backend for backend, name in LEGACY_ROUTE_KINDS.items()}
)
"""The backend of each 0.12.7 route kind: the inverse of :data:`LEGACY_ROUTE_KINDS`."""


def legacy_weighted_score(
    score: Score, status: FinalStatus, grade: Grade | None, boundary: FailureBoundary | None
) -> float | None:
    """A row's 0.12.7 ``weighted_score``, as 0.12.7 wrote it.

    A measured score gives its value. Else a migrated row gives ``None`` (the value of its old
    file), a row whose status is not graded gives ``None``, and every other row gives ``0.0``: a
    crash, a timeout, a budget stop, a build failure or a refusal, with a grade or with none. The
    record keeps Unmeasured; only the 0.12.7 views write the ``0.0``.

    A row is migrated when its last grade is. With no grade, a failure is migrated when it has no
    error ``boundary``, which only `migrate` leaves out (`ExecutionError.boundary`).
    """
    if isinstance(score, Measured):
        return score.value
    migrated = boundary is None if grade is None else grade.grader.trigger == "migrate"
    if migrated or report_bucket(status, boundary=None) == "ungraded":
        return None
    return 0.0


def stamp(value: datetime | None) -> str | None:
    """A record timestamp as the old JSON wrote it."""
    return value.isoformat() if value is not None else None


def usage_view(usage: Usage, price: float | None) -> dict[str, Any]:
    """The old ``TokenUsage`` dump: the three prompt buckets, their derived total, and cost.

    The buckets are ``int`` on the old model, so an unreported one reads back as ``0`` — which
    is what it was written as, not a measurement this function invents.
    """
    return {
        **{old: getattr(usage, bucket) or 0 for bucket, old in OLD_USAGE_KEYS.items()},
        "total_cost_usd": price,
        "input_tokens": usage.prompt_total() or 0,
    }

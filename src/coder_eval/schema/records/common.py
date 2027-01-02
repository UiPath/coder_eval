"""The two record bases and the small value types every record shares.

:class:`Record` is a file's root: frozen, ``extra="forbid"``, and carrying ``schema_version``
so a reader refuses an unknown major. :class:`Part` is everything nested inside one: the same
two guarantees, no version of its own.

:data:`Score` is the one way a record carries a measurement between 0 and 1. It is a tagged
union, not ``float | None``, so a reader must say what an absent number means (R03).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, model_validator

from coder_eval.schema.inputs.finite import FiniteFloat


SCHEMA_VERSION: Literal["1"] = "1"
"""The major version every record file in this package carries."""


class Part(BaseModel):
    """A value nested inside a record. Frozen, closed, and versioned by its owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Record(Part):
    """The root of one on-disk record file."""

    schema_version: Literal["1"] = Field(
        default=SCHEMA_VERSION, description="Record major version. A reader refuses anything else."
    )


class Measured(Part):
    """A score somebody computed."""

    kind: Literal["measured"] = "measured"
    value: FiniteFloat = Field(ge=0.0, le=1.0, description="The score, from 0.0 to 1.0.")


class Unmeasured(Part):
    """No score exists. Distinct from a score of ``0.0``, which is a measurement."""

    kind: Literal["unmeasured"] = "unmeasured"


Score = Annotated[Measured | Unmeasured, Field(discriminator="kind")]
"""A 0-1 measurement or the explicit absence of one. Match it; never coalesce it to zero."""

UNMEASURED_TEXT = "unmeasured"
"""What a console line prints for a value nobody measured; never ``0``."""


def naive_utc(value: datetime) -> datetime:
    """``value`` as the naive UTC stamp a record holds: an aware one converted, a naive one kept."""
    return value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)


def zulu(value: datetime) -> str:
    """A record stamp as JSON writes it: ISO 8601 with the ``Z`` a non-Python reader needs.

    ``value`` is naive UTC: the :data:`Stamp` validator guarantees it for a model field; a caller
    that writes a raw datetime passes it through `naive_utc` first.
    """
    return f"{value.isoformat()}Z"


Stamp = Annotated[datetime, AfterValidator(naive_utc), PlainSerializer(zulu, return_type=str, when_used="json")]
"""The one type of a record stamp: naive UTC in memory, ISO 8601 with a ``Z`` in JSON.

A naive input is taken as UTC and kept; an aware input is converted to UTC, then made naive.
``model_dump()`` in Python mode gives the naive ``datetime`` unchanged.
"""

MS_DECIMALS = 3
"""A written millisecond value keeps microseconds, the resolution of a stamp."""


def round_ms(value: float) -> float:
    """A millisecond duration as JSON writes it: to the microsecond."""
    return round(value, MS_DECIMALS)


def round_seconds(value: float) -> float:
    """A duration in seconds as JSON writes it: to the microsecond."""
    return round(value, MS_DECIMALS + 3)


Millis = Annotated[float, PlainSerializer(round_ms, return_type=float, when_used="json")]
"""A stored duration in milliseconds: exact in memory, rounded to the microsecond in JSON."""

Seconds = Annotated[float, PlainSerializer(round_seconds, return_type=float, when_used="json")]
"""A stored duration in seconds: exact in memory, rounded to the microsecond in JSON."""


def score_value(score: Score) -> float | None:
    """Unwrap a :data:`Score` for a consumer that needs the number or the absence of one."""
    return score.value if isinstance(score, Measured) else None


def as_score(value: float | None) -> Score:
    """Wrap a measurement that may be absent. ``None`` is the absence, never a zero."""
    return Unmeasured() if value is None else Measured(value=value)


def sum_costs(*components: float | None) -> float | None:
    """Add whichever components were priced; ``None`` when none were.

    The one way costs combine, so every surface adds them the same way. It never invents a
    zero: an unpriced component is skipped, which makes the result a floor, not a failure.
    """
    priced = [component for component in components if component is not None]
    return sum(priced) if priced else None


class Usage(Part):
    """The five token buckets, each ``None`` when the harness did not report it.

    The three prompt buckets are mutually exclusive and sum to the full prompt;
    ``reasoning`` is a subset of ``output``.
    """

    uncached_input: int | None = Field(default=None, ge=0, description="Fresh prompt tokens, billed at the input rate.")
    output: int | None = Field(default=None, ge=0, description="Completion tokens.")
    cache_creation: int | None = Field(default=None, ge=0, description="Prompt tokens written to the cache.")
    cache_read: int | None = Field(default=None, ge=0, description="Prompt tokens served from the cache.")
    reasoning: int | None = Field(default=None, ge=0, description="Extended-thinking tokens; a subset of output.")

    def billed(self) -> tuple[int | None, int | None, int | None, int | None]:
        """The four billed buckets, in `PRICED_BUCKETS` order."""
        return (self.uncached_input, self.output, self.cache_creation, self.cache_read)

    def prompt_total(self) -> int | None:
        """The whole prompt: the three prompt buckets added, ``None`` when none was measured."""
        return sum_int_measured((self.uncached_input, self.cache_creation, self.cache_read))

    def is_unreported(self) -> bool:
        """Whether the harness said nothing about any billed bucket. A measured zero is a report."""
        return all(bucket is None for bucket in self.billed())


USAGE_BUCKETS: tuple[str, ...] = tuple(Usage.model_fields)
"""All five buckets, in `Usage` order."""

BucketExpectation = Literal["reported", "absent"]
"""Whether a harness is expected to report a token bucket on every main-thread step, or none."""

PRICED_BUCKETS: tuple[str, ...] = tuple(name for name in USAGE_BUCKETS if name != "reasoning")
"""The four billed buckets; ``reasoning`` is a subset of ``output``."""


def sum_int_measured(values: Iterable[int | None]) -> int | None:
    """Sum what was counted. ``None`` when nothing was; ``0`` when a genuine zero was."""
    total: int | None = None
    for value in values:
        if value is not None:
            total = (total or 0) + value
    return total


def sum_measured(values: Iterable[float | None]) -> float | None:
    """Sum what was measured. ``None`` when nothing was; ``0.0`` when a genuine zero was.

    A non-finite value is not a measurement: one ``nan`` bucket would otherwise make the whole
    sum ``nan`` and write an invalid number into a record.
    """
    total: float | None = None
    for value in values:
        if value is not None and math.isfinite(value):
            total = (total or 0.0) + value
    return total


def reports_tokens(usage: Usage) -> bool:
    """Whether any billed bucket reports traffic.

    ``reasoning`` is excluded: it is a subset of ``output``, so a report that names only it is
    not a report of traffic anybody bills separately.
    """
    return any(usage.billed())


def sum_usage(*usages: Usage) -> Usage:
    """Add token buckets across reports. A bucket nobody measured stays ``None``.

    Per bucket, not per report: a harness that counts output and never mentions the cache must
    not have its cache buckets invented as zeros.
    """
    return Usage(**{bucket: sum_int_measured(getattr(usage, bucket) for usage in usages) for bucket in USAGE_BUCKETS})


class Reconciliation(Part):
    """Tokens the harness billed but never surfaced as a generation.

    Every bucket is an ``int``: a residual is computed from two totals, so ``0`` is the fact
    that nothing was left over, not a missing measurement.
    """

    uncached_input: int = Field(description="Residual uncached prompt tokens.")
    output: int = Field(description="Residual completion tokens.")
    cache_creation: int = Field(description="Residual cache-creation tokens.")
    cache_read: int = Field(description="Residual cache-read tokens.")
    note: str = Field(description="Why these tokens are unattributed.")


CostSource = Literal["native", "rate_card", "proxy_actual", "none"]
"""Where a price came from: the harness itself, the rate card, the proxy's own bill, or nowhere."""


class Cost(Part):
    """What something cost, where the number came from, and whether it is the whole bill."""

    usd: FiniteFloat | None = Field(
        default=None,
        ge=0.0,
        description="The price in USD, or None when nothing was priced.",
    )
    source: CostSource = Field(default="none", description="Where the price came from.")
    complete: bool = Field(default=True, description="False when the price is a floor: some spend is unpriced.")
    provider_call_id: str | None = Field(
        default=None, description="The upstream generation id a proxy_actual price was joined from."
    )

    @model_validator(mode="after")
    def _provenance_needs_a_number(self) -> Self:
        """A price says where it came from exactly when it has a number to attribute."""
        if (self.usd is None) != (self.source == "none"):
            raise ValueError(f"a cost of {self.usd!r} cannot carry source {self.source!r}")
        return self


class ReplicateKey(Part):
    """Which replicate a record belongs to. The store's key and the plan's key are this."""

    variant_id: str = Field(description="The experiment variant, or 'default'.")
    task_id: str = Field(description="The task id.")
    replicate: int = Field(ge=0, description="Zero-based replicate index within (variant, task).")

    @property
    def label(self) -> str:
        """``<variant>/<task>/<NN>``: how a message names this replicate."""
        return f"{self.variant_id}/{self.task_id}/{self.replicate:02d}"

    def __str__(self) -> str:
        return self.label


class Timing(Part):
    """The four wall-clock buckets of a turn, in milliseconds. ``None`` is unmeasured."""

    head_ms: Millis | None = Field(default=None, description="Turn start until the first generation window opens.")
    generation_ms: Millis | None = Field(default=None, description="Model generation, tool time removed.")
    tool_ms: Millis | None = Field(default=None, description="Union of the main-thread tool spans.")
    tail_ms: Millis | None = Field(default=None, description="Last generation window closing until the turn ends.")


MS_PER_SECOND = 1000.0
"""Milliseconds are the record unit. Seconds are the old record's, and every reader's."""


def seconds(milliseconds: float | None) -> float | None:
    """A record duration in the unit the old record used."""
    return None if milliseconds is None else milliseconds / MS_PER_SECOND


def ms(value: float | None) -> float | None:
    """A duration the old record measured in seconds, in the record unit."""
    return None if value is None else value * MS_PER_SECOND


class FailureBoundary(StrEnum):
    """Whose fault a failure was. Only provider, sandbox and framework are infrastructure."""

    PROVIDER = "provider"
    HARNESS = "harness"
    SANDBOX = "sandbox"
    TASK = "task"
    FRAMEWORK = "framework"
    AGENT = "agent"


INFRA_BOUNDARIES: frozenset[FailureBoundary] = frozenset(
    {FailureBoundary.PROVIDER, FailureBoundary.SANDBOX, FailureBoundary.FRAMEWORK}
)
"""The boundaries that are not about the agent or the task under test: their rows leave every rate."""


class ErrorCategory(StrEnum):
    """The persisted error taxonomy, a pinned cross-repo contract.

    These strings land in a record and are read by the evalboard, so adding, renaming or
    removing a member is a deliberate act that needs a label downstream.
    """

    AGENT_TIMEOUT = "agent_timeout"
    AGENT_API_ERROR = "agent_api_error"
    AGENT_RATE_LIMIT = "agent_rate_limit"
    AGENT_AUTH_ERROR = "agent_auth_error"
    AGENT_BILLING_ERROR = "agent_billing_error"
    AGENT_CRASH = "agent_crash"
    AGENT_INVALID_OUTPUT = "agent_invalid_output"
    AGENT_CONFIG_ERROR = "agent_config_error"
    AGENT_CONTEXT_LIMIT = "agent_context_limit"
    SANDBOX_SETUP_ERROR = "sandbox_setup_error"
    VENV_CREATION_ERROR = "venv_creation_error"
    PACKAGE_INSTALL_ERROR = "package_install_error"
    TEMPLATE_COPY_ERROR = "template_copy_error"
    GIT_CLONE_ERROR = "git_clone_error"
    CRITERION_CHECK_ERROR = "criterion_check_error"
    TASK_NOT_FOUND = "task_not_found"
    TASK_INVALID = "task_invalid"
    DISK_FULL = "disk_full"
    OUT_OF_MEMORY = "out_of_memory"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNKNOWN = "unknown"


AgentErrorCategory = Literal[
    ErrorCategory.AGENT_API_ERROR,
    ErrorCategory.AGENT_RATE_LIMIT,
    ErrorCategory.AGENT_AUTH_ERROR,
    ErrorCategory.AGENT_BILLING_ERROR,
    ErrorCategory.AGENT_INVALID_OUTPUT,
    ErrorCategory.AGENT_CRASH,
    ErrorCategory.AGENT_CONFIG_ERROR,
    ErrorCategory.AGENT_CONTEXT_LIMIT,
]
"""The categories a harness decoder maps a vendor error onto. Never matched from a string."""


class Outcome(StrEnum):
    """How the agent phase ended. An execution fact; grading cannot change it."""

    COMPLETED = "COMPLETED"
    TIMEOUT = "TIMEOUT"
    CRASHED = "CRASHED"
    BUILD_FAILED = "BUILD_FAILED"
    TOKEN_BUDGET = "TOKEN_BUDGET"  # noqa: S105 — a budget name, not a credential
    COST_BUDGET = "COST_BUDGET"
    TOOL_CALL_CAP = "TOOL_CALL_CAP"
    MODEL_TURN_CAP = "MODEL_TURN_CAP"
    STOPPED_EARLY = "STOPPED_EARLY"
    ENDED_BEFORE_FIRST_TURN = "ENDED_BEFORE_FIRST_TURN"
    """A dialog whose user simulator's opener carried its stop token: no agent turn ran, and nothing
    failed. Not graded."""
    REFUSED = "REFUSED"
    """The plan refused the entry's task file: nothing ran. An error on the task."""


BudgetOutcome = Literal[Outcome.TOKEN_BUDGET, Outcome.COST_BUDGET]
"""A stop that a crossed budget requested. It ends the attempt on any line."""

StopOutcome = Literal[Outcome.STOPPED_EARLY, Outcome.TOOL_CALL_CAP, Outcome.MODEL_TURN_CAP, BudgetOutcome]
"""What a stop the monitor requested makes of the attempt it ends."""

AttemptOutcome = Literal[Outcome.COMPLETED, Outcome.CRASHED, Outcome.TIMEOUT, StopOutcome]
"""How one attempt ended: every Outcome but the three that only a whole agent phase has."""

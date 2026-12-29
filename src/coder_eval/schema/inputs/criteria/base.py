"""What every success criterion carries, and what a live-observable one adds.

A criterion is data: it says WHAT to check, never how, and which grading material it reads. The
checkers are in `grading/`.
"""

# Each concrete criterion narrows the base ``type: str`` to its ``Literal[...]`` tag (the standard
# pydantic discriminated-union pattern), which pyright reads as a variable-invariance violation.
# pyright: reportIncompatibleVariableOverride=false

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import Field, model_validator

from coder_eval.schema.inputs.agent_config import BaseAgentConfig, parse_agent_config
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.finite import FiniteFloat


JUDGE_SECURITY_IGNORE_FLOOR: tuple[str, ...] = (".claude", ".mcp.json", "_reference")

ROW_PLACEHOLDER = "${row."
"""How a dataset row field starts in a task's text before the row is filled in."""


def default_judge_agent_config() -> BaseAgentConfig:
    """The judge's default agent config: read-only tools offered and pre-approved, and the security floor appended.

    The floor comes from :data:`JUDGE_SECURITY_IGNORE_FLOOR` rather than a second literal, so it
    cannot drift from the one the judge checker enforces. The harness registry must be loaded
    before a judge criterion is built without an explicit ``agent``. The list is the built-in set
    the judge is offered, beside its verdict tool.
    """
    developer_noise = [".git", "node_modules", "__pycache__", ".venv"]
    return parse_agent_config(
        type="claude-code",  # noqa: R07 reason: the agent judge is Claude Code by design docs/adr/0031-the-judges.md#agent-judge-runs-in-container
        model="claude-sonnet-4-6",
        permission_mode=PermissionMode.BYPASS_PERMISSIONS,
        allowed_tools=["Bash", "Read", "Glob", "Grep"],
        ignore_patterns=[*developer_noise, *JUDGE_SECURITY_IGNORE_FLOOR],
    )


class BaseSuccessCriterion(Input, ABC):
    """What every criterion declares: WHAT to check, never how — the checker is `grading`'s. In a
    list of the criterion types it stands for each type that a plugin registers, and such an entry
    also holds the fields of the plugin's model.

    ``extra='forbid'`` propagates to every concrete criterion, so a typo in a task YAML
    (``patten:`` for ``pattern:``) is an explicit ``Extra inputs are not permitted`` error.
    """

    # Discriminator; each concrete criterion narrows this to its Literal tag.
    type: str

    description: str = Field(description="Human-readable description of what this criterion checks")

    weight: FiniteFloat = Field(
        default=1.0,
        ge=0.0,
        description=(
            "Relative importance of this criterion in the weighted score (default: 1.0). Set to 0 to "
            "make the criterion purely INFORMATIONAL -- useful for side-effect checks (e.g. a setup "
            "command): it is excluded from the weighted score AND from the pass/fail gate, so scoring "
            "below its pass_threshold no longer flips the task to FAILURE. The result is still "
            "computed, stored, and rendered in reports. A weight=0 criterion may not set a stop_early "
            "block or suite_thresholds (arming a non-gating criterion for a pass/fail gate is "
            "incoherent)."
        ),
    )

    pass_threshold: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum score required to pass (default: 0.9 = 90%). A result the checker could not measure "
            "(an unreadable artifact, an unparseable score, no verdict) fails at any threshold, 0 included. "
            "pass_threshold: 0 does not make a criterion report-only: it stays gating, and its score stays in "
            "the weighted score. To record a result that does not count, set weight: 0."
        ),
    )

    suite_thresholds: dict[str, FiniteFloat] | None = Field(
        default=None,
        description=(
            "Across-row thresholds as {metric_name: minimum}. Only valid on tasks that declare a dataset:. "
            "The criterion passes at the suite level iff every listed metric meets its minimum. "
            "Metric names: see \"Suite Thresholds & Classification Metrics\" in the User Guide (e.g. 'mean', "
            "'completion_rate', 'accuracy', 'macro_f1', 'recall.positive')."
        ),
    )

    requires_agent: ClassVar[bool] = False
    """True if this criterion requires agent turn records to evaluate correctly."""

    supports_post_failure_evaluation: ClassVar[bool] = False
    """True for a deterministic artifact check that may still run after a terminal agent failure; its
    results are diagnostics. It says nothing about side effects (that is `CriterionEntry.read_only`).
    A caller asks `runs_after_failure()`, which a type overrides when its instance decides."""

    extra: ClassVar[str | None] = None
    """The `coder-eval` extra whose package registers this type; `None` for a built-in and for a package
    outside the extras, which a Harbor export cannot install."""

    @property
    def makes_paid_calls(self) -> bool:
        """Whether checking this criterion calls a paid model. A result with a usage or a cost needs it true."""
        return False

    def runs_after_failure(self) -> bool:
        """Whether this criterion runs as a diagnostic after an execution fact that outranks any verdict."""
        return self.supports_post_failure_evaluation

    @property
    def is_stop_armed(self) -> bool:
        """True when this criterion participates in the run's early-stop armed set.

        Always ``False`` on the base: only live-observable criteria
        (``LiveSuccessCriterion`` subclasses) carry stop triggers, so arming an
        unobservable criterion is unrepresentable rather than a validation
        error. The armed set drives both the runtime
        ``TurnMonitor`` and the armed gate (``grading.grade.select_gate``).
        """
        return False

    def end_of_dialog_only(self, reference_dir: Path | None) -> str | None:  # noqa: ARG002 — the base reads none
        """Why the check cannot run between the turns of a dialog, or ``None`` when it can.

        Between turns nothing stages ``$REFERENCE_DIR``, and the agent later reads what the check wrote.
        ``reference_dir`` is the task's host reference, ``None`` when it has none.
        """
        return None

    def host_files(self, reference_dir: Path | None) -> tuple[Path, ...]:  # noqa: ARG002 — the base reads none
        """The host files this criterion's check reads, resolved as the grader resolves them. `plan`
        guards each one as grading material (ADR 0014#build-context-template-material).
        ``reference_dir`` is as in `end_of_dialog_only`.
        """
        return ()

    def model_post_init(self, _context: Any, /) -> None:
        # Pin the tag into model_fields_set so it survives a
        # model_dump(exclude_unset=True) -> model_validate() round trip even for
        # directly-constructed criteria, where the tag comes from the Literal default.
        self.__pydantic_fields_set__.add("type")

    @model_validator(mode="after")
    def check_weight_zero_is_not_gating(self) -> Self:
        """Reject ``weight: 0`` combined with any gate-arming field.

        ``weight: 0`` makes a criterion informational — excluded from the score
        and from the pass/fail gate (see ``is_gating``). Both the early-stop
        triggers (``is_stop_armed``: arms the per-row early-stop gate) and
        ``suite_thresholds`` (arms the across-row suite gate, which drives the
        run's exit code) would let an "informational" criterion flip a run to
        failure — directly contradicting the field's contract. So both
        combinations are authoring errors, caught at load time rather than
        surfacing as a confusing exit code later.
        """
        if self.weight == 0.0:
            if self.is_stop_armed:
                raise ValueError(
                    f"criterion {self.type!r}: weight=0 makes the criterion informational (non-gating), "
                    + "so it cannot also set a stop_early block, which arms it for a pass/fail gate. "
                    + "Give it a non-zero weight, or drop the block."
                )
            if self.suite_thresholds is not None:
                raise ValueError(
                    f"criterion {self.type!r}: weight=0 makes the criterion informational (non-gating), "
                    + "so it cannot also set suite_thresholds (which arms it for a pass/fail gate). "
                    + "Give it a non-zero weight, or drop suite_thresholds."
                )
        return self

    @property
    def is_gating(self) -> bool:
        """True when this criterion participates in the task's pass/fail gate.

        Single source of truth for "does a low score here fail the task". A
        ``weight: 0`` criterion is informational: it is excluded from the
        weighted score (it contributes 0 to both numerator and denominator) and,
        by the same token, from the gate — so the two never disagree.
        """
        return self.weight > 0.0

    def token_fields(self, token: str) -> tuple[str, ...]:  # noqa: ARG002 — the base has no token field
        """The names of this criterion's fields whose value names ``token``, such as ``$REFERENCE_DIR``."""
        return ()


_STOP = "stop"
"""What ``StopEarlyPolicy.on_pass`` says when a live pass should end the run."""

LivePolarity = Literal["pass", "fail"]


class StopEarlyPolicy(Input):
    """Per-criterion early-stop policy — presence of the block IS the arming.

    Attaching ``stop_early:`` to a live-observable criterion arms it for the
    run's early-stop check — there is no run-level master switch; the block
    alone arms the check (``run_limits.stop_early: false`` is the
    run-level veto). Arming carries ONE implicit trigger — a definitive *effective* fail
    (a native live-fail, or the ``decide_within`` timeout expiring) may end the
    run under the weighted ceiling rule — plus the two knobs below. A trigger
    whose polarity the instance can never decide is inert by design, so one
    dataset-fanned YAML line (same block on every row) serves both positive
    rows (pass/timeout live) and distractor rows (fail live).
    """

    on_pass: Literal["stop", "continue"] = Field(
        default="continue",
        description=(
            "What a live PASS does. 'continue' (default): the verdict latches (the criterion is "
            "not re-checked) and the run proceeds untouched — use with decide_within for a "
            "fail-fast timeout that does not cut successful runs short. 'stop': end the run (a "
            "pass-stop) the moment this criterion live-passes — subject to the weighted floor "
            "rule: the stop fires only once the weighted share of the on_pass=stop subset that "
            "already passed meets run_limits.stop_early_gate_threshold (a still-undecided "
            "criterion counts as not passed). Inert on an instance that can "
            "never live-pass (e.g. a distractor row)."
        ),
    )

    decide_within: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Timeout in tool-call steps: still 'undecided' after this many steps latches an "
            "effective FAIL — fed through the same weighted ceiling fail-stop rule as a native "
            "live-fail, reported as reason 'decision_budget_exceeded'. Inert on an instance "
            "that can only ever live-fail (a distractor/guard, whose 'undecided' is its "
            "success state). None (default) = no timeout. The step count is CUMULATIVE across "
            "every retry attempt of the turn (the counters "
            "persist across retries) — including attempts that ultimately crashed or "
            "timed out before this criterion's own investigation even began. Size it with that "
            "headroom in mind."
        ),
    )


class LiveSuccessCriterion(BaseSuccessCriterion):
    """Base for criteria observable from a PARTIAL, mid-run trajectory (early-stop).

    ``live_decidable_polarities`` is a pure function of THIS instance's own
    fields — no sandbox, no checker instance needed (e.g.
    ``command_executed`` can decide this purely from whether ``max_count`` is
    set). That makes it genuinely computable on the data model rather than the
    checker, unlike the checker's ``live_verdict`` (``criteria/base.py``),
    which reads the actual trajectory and stays checker-side logic. Moving
    decidability here also gives early-stop-only config (the
    ``stop_early`` block) a home that doesn't pollute ``BaseSuccessCriterion``
    with a field meaningless for every non-observable criterion type.

    Only ``SkillTriggeredCriterion`` / ``CommandExecutedCriterion`` subclass
    this today; a criterion type is "live-observable" iff it is a
    ``LiveSuccessCriterion`` subclass — the single source of truth
    ``validate_early_stop`` / ``TurnMonitor`` consult (no separate
    checker-side flag to keep in sync).
    """

    stop_early: StopEarlyPolicy | None = Field(
        default=None,
        description=(
            "Opt-in early-stop policy block; its PRESENCE arms this criterion for the run's "
            "early-stop check — the block alone arms it, there is no run-level "
            "master switch (run_limits.stop_early: false is the run-level veto). An armed "
            "criterion's definitive effective FAIL — a native live-fail, or the decide_within "
            "timeout expiring — may end the run under the weighted ceiling rule (deferred "
            "while any pass-capable armed criterion is still undecided); set on_pass: stop to "
            "also end the run on a live PASS. An empty block (stop_early: {}) is the idiomatic "
            "distractor arming: fail-stop on misfire, nothing else. Triggers whose polarity "
            "this instance cannot decide are inert by design (dataset fan-out support). "
            "Unarmed criteria stay advisory on an early-stopped run. Only exists on "
            "live-observable criteria, so arming anything else is a schema error."
        ),
    )

    @property
    def is_stop_armed(self) -> bool:
        """True when the ``stop_early:`` block is present on this instance.

        Presence of the block IS the arming — the implicit fail trigger comes
        with it, ``on_pass`` / ``decide_within`` refine it. A trigger whose
        polarity this instance can never decide is inert by design (see
        ``StopEarlyPolicy``) — that is what lets one dataset-fanned YAML
        line serve both positive and distractor rows without per-row
        conditionals.
        """
        return self.stop_early is not None

    @property
    def can_pass_stop(self) -> bool:
        """True when a live pass of this instance can end the run: ``on_pass: stop`` and a pass it can decide."""
        return (
            self.stop_early is not None
            and self.stop_early.on_pass == _STOP
            and "pass" in self.live_decidable_polarities()
        )

    @property
    def can_fail_stop(self) -> bool:
        """True when this instance can end the run on a fail: a live fail, or a ``decide_within`` it can exceed."""
        if self.stop_early is None:
            return False
        polarities = self.live_decidable_polarities()
        return "fail" in polarities or (self.stop_early.decide_within is not None and "pass" in polarities)

    @model_validator(mode="after")
    def _validate_fail_stop_threshold(self) -> Self:
        """Reject a criterion that can fail-stop at ``pass_threshold: 0``; a ``${row.`` template waits for its fill.

        The refusal also fires when ``run_limits.stop_early: false`` disarms the run.
        """
        templated = any(isinstance(value, str) and ROW_PLACEHOLDER in value for value in self.__dict__.values())
        if self.can_fail_stop and self.pass_threshold == 0.0 and not templated:
            raise ValueError(
                f"criterion {self.type!r} is armed (stop_early) and can fail-stop, so it needs a pass_threshold "
                + "above 0: the armed gate counts a score of 0.0 as passed at pass_threshold: 0, so a fail-stop "
                + "reports SUCCESS. Set a pass_threshold above 0, or drop the stop_early block."
            )
        return self

    @abstractmethod
    def live_decidable_polarities(self) -> frozenset[LivePolarity]:
        """Which polarities THIS instance can decide mid-run, from its own fields alone.

        Must return a subset of the polarities the corresponding checker's
        ``live_verdict`` can ever emit for this criterion type. Used by
        ``TurnMonitor`` to decide which triggers of an armed criterion's
        ``stop_early`` block are live for this instance: ``on_pass: stop``
        needs ``"pass"``, the implicit fail trigger needs ``"fail"``, and
        ``decide_within`` needs ``"pass"`` (a fail-only instance's 'undecided'
        is its success state, so the timeout is inert there). A trigger whose
        polarity is missing from this set is inert by design, not an error —
        that is what lets one dataset-fanned YAML line serve both positive and
        distractor rows.
        """

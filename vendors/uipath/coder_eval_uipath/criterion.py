"""The ``uipath_eval`` criterion: run ``uv run uipath eval`` in the workspace and gate its metrics.

The command writes a JSON file the checker reads back: either the CLI's nested
``evaluationSetResults`` (averaged per evaluator, then a ``*`` macro average) or a flat metric
map. Each declared threshold is one share of the score; a missing or non-numeric metric fails
its share. A command the workspace cannot resolve (exit 127, or the CLI/module missing on
stderr) gets the install hint: the task's own dependencies must carry ``uipath``.
"""

from __future__ import annotations

import json
import math
import re
import shlex
import uuid
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field

from coder_eval.spi import (
    REFERENCE_DIR_VAR,
    BaseSuccessCriterion,
    CriterionEntry,
    CriterionResult,
    Evidence,
    FiniteFloat,
    command_detail,
    needs_staged_reference,
    result,
)


spi_version = 1
"""The SPI this package was written against — a literal, so a core that moves on refuses it."""

CLI_MISSING_PATTERN = re.compile(
    r"\buipath\b.*command not found|no module named ['\"]?uipath['\"]?(?:\s|$)", re.IGNORECASE
)
"""The two shell signals for a missing CLI: exit 127's text, and ``python -m uipath`` failing."""

CLI_MISSING_HINT = (
    " — the sandbox could not resolve the `uipath` CLI. "
    "Ensure the task's Python deps include `uipath` (the in-sandbox "
    "dependency is separate from the host's `coder-eval[uipath]` extra)."
)
COMMAND_NOT_FOUND = 127
TAIL_CHARS = 2000


class UiPathEvalCriterion(BaseSuccessCriterion):
    """Check evaluation results against UiPath agent performance.

    Threshold semantics: all thresholds are *minimum acceptable values* — a metric
    passes if ``metric_value >= threshold``. For metrics where lower is better
    (e.g. latency), negate or invert the metric on the evaluation side rather than
    here (e.g. use ``throughput = 1 / avg_time`` and threshold on that instead).
    """

    type: Literal["uipath_eval"] = "uipath_eval"  # pyright: ignore[reportIncompatibleVariableOverride] — the type narrows the open base type
    extra: ClassVar[str | None] = "uipath"
    agent_name: str = Field(description="Name of the UiPath agent to evaluate")
    eval_set: str = Field(
        description="Evaluation set: a file path relative to the task's reference, or a name passed as written"
    )
    thresholds: dict[str, FiniteFloat] = Field(
        description=(
            "Minimum acceptable value per metric (e.g., {'accuracy': 0.8, 'f1': 0.75}). "
            "A metric passes if its value >= the threshold."
        )
    )
    timeout: int = Field(
        default=300,
        ge=1,
        description="Maximum seconds for the uip evaluation command (default 300). sandbox.limits.timeout does "
        + "not bound it.",
    )

    def eval_set_file(self, reference_dir: Path | None) -> Path | None:
        """The eval set as a file inside ``reference_dir``, resolved; ``None`` for a remote set, a
        name that is not a file there, or a path that escapes the reference."""
        if reference_dir is None:
            return None
        root = reference_dir.resolve()
        candidate = (root / self.eval_set).resolve()
        return candidate if candidate.is_relative_to(root) and candidate.is_file() else None

    def end_of_dialog_only(self, reference_dir: Path | None) -> str | None:
        """A reason when ``eval_set`` is a reference file: the command names it through ``$REFERENCE_DIR``."""
        return needs_staged_reference("eval_set") if self.eval_set_file(reference_dir) is not None else None

    def host_files(self, reference_dir: Path | None) -> tuple[Path, ...]:
        found = self.eval_set_file(reference_dir)
        return () if found is None else (found,)


class UiPathEvalChecker:
    """``uipath_eval``: the evaluation command, its JSON, and the thresholds over the metrics."""

    async def check(self, criterion: UiPathEvalCriterion, ev: Evidence) -> CriterionResult:
        output = f"uipath_eval_output_{uuid.uuid4().hex[:8]}.json"
        command = (
            f"uv run uipath eval {shlex.quote(criterion.agent_name)} {eval_set_argument(criterion, ev)} "
            f"--no-report --output-file {shlex.quote(output)}"
        )
        outcome = await ev.workspace.run(command, timeout_seconds=criterion.timeout, env=ev.criterion_env)
        detail = command_detail(outcome, budget=TAIL_CHARS)
        if outcome.exit_code != 0:
            missing = outcome.exit_code == COMMAND_NOT_FOUND or bool(CLI_MISSING_PATTERN.search(outcome.stderr))
            hint = CLI_MISSING_HINT if missing else ""
            details = f"Command failed with exit code {outcome.exit_code}: {outcome.stderr}{hint}"
            return result(criterion, score=0.0, passed=False, details=details, detail=detail)
        try:
            parsed: Any = json.loads(await ev.workspace.read_text(output))
        except (FileNotFoundError, ValueError, RecursionError) as error:
            return result(
                criterion, score=0.0, passed=False, details=f"Failed to parse {output}: {error}", detail=detail
            )
        if not isinstance(parsed, dict):
            details = f"Expected JSON object in {output}, got {type(parsed).__name__}"
            return result(criterion, score=0.0, passed=False, details=details, detail=detail)
        score, details = score_thresholds(calculate_metrics(parsed), criterion.thresholds)
        return result(criterion, score=score, details=details, detail=detail)


def eval_set_argument(criterion: UiPathEvalCriterion, ev: Evidence) -> str:
    """The eval set as the command names it, quoted for the workspace shell.

    A file under the reference is named through ``$REFERENCE_DIR``, the staged copy the
    environment holds — under docker the host path does not exist — with the host copy deciding
    whether it is there; a name that is not a file there (a remote set, a path that escapes the
    reference) is passed as written.
    """
    found = criterion.eval_set_file(ev.reference_dir)
    if found is None or ev.reference_dir is None:
        return shlex.quote(criterion.eval_set)
    if REFERENCE_DIR_VAR in ev.criterion_env:
        return f'"${REFERENCE_DIR_VAR}"/{shlex.quote(found.relative_to(ev.reference_dir.resolve()).as_posix())}'
    return shlex.quote(str(found))


def score_thresholds(metrics: dict[str, Any], thresholds: dict[str, float]) -> tuple[float, str]:
    """The share of thresholds met, and which ones were not. No thresholds is a 1.0.

    A NaN or an infinite metric fails its share: ``json.loads`` admits both, and ``NaN < minimum``
    is false, so a malformed metric would otherwise count as met.
    """
    failed: list[str] = []
    for name, minimum in thresholds.items():
        if name not in metrics:
            failed.append(f"Missing metric: {name}")
            continue
        value = metrics[name]
        if not isinstance(value, int | float) or isinstance(value, bool):
            failed.append(f"{name}: Invalid type {type(value).__name__} (expected number)")
        elif not math.isfinite(value):
            failed.append(f"{name}: Non-finite value {value!r}")
        elif value < minimum:
            failed.append(f"{name}: {value} < {minimum}")
    score = 1.0 if not thresholds else (len(thresholds) - len(failed)) / len(thresholds)
    details = "All thresholds met." if not failed else f"Failed metrics: {', '.join(failed)}"
    return score, details


def calculate_metrics(results: dict[str, Any]) -> dict[str, Any]:
    """The metrics the output names: per evaluator from ``evaluationSetResults``, else the flat map."""
    evaluation_set_results = results.get("evaluationSetResults", [])
    if evaluation_set_results:
        return metrics_from_evaluations(evaluation_set_results)
    return dict(results)


def metrics_from_evaluations(evaluation_set_results: object) -> dict[str, float]:
    """Each evaluator's mean score, an exception, a non-number or a ``result`` that is not a mapping
    counting 0.0, and ``*`` the macro mean.

    A run that names no ``evaluatorId`` string, a run or an evaluation that is not a mapping, and
    an ``evaluationSetResults`` or ``evaluationRunResults`` that is not a list add no run. With no
    run there is no ``*``, so a ``*`` threshold fails as a missing metric.
    """
    scores: dict[str, list[float]] = {}
    evaluations = evaluation_set_results if isinstance(evaluation_set_results, list) else []
    for evaluation in evaluations:
        runs: object = evaluation.get("evaluationRunResults", []) if isinstance(evaluation, dict) else []
        for run_result in runs if isinstance(runs, list) else []:
            if not isinstance(run_result, dict):
                continue
            evaluator_id: object = run_result.get("evaluatorId")
            if not isinstance(evaluator_id, str) or not evaluator_id:
                continue
            outcome: object = run_result.get("result", {})
            reported: object = outcome.get("score") if isinstance(outcome, dict) else None
            number = reported if isinstance(reported, int | float) and not isinstance(reported, bool) else 0.0
            scores.setdefault(evaluator_id, []).append(float(number))
    metrics: dict[str, float] = {}
    for evaluator_id, found in scores.items():
        metrics[evaluator_id] = sum(found) / len(found) if found else 0.0
    means = [metrics[evaluator_id] for evaluator_id in scores]
    if means:
        metrics["*"] = sum(means) / len(means)
    return metrics


ENTRY = CriterionEntry(model=UiPathEvalCriterion, checker=UiPathEvalChecker())
"""What ``coder_eval.criteria`` registers: the model (which names the type) and its checker."""

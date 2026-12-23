"""``reference_comparison``: the agent's file against one file of the reference solution.

Every failure on the REFERENCE side is a task-definition error and escalates: the author named
the file, and a path that escapes the reference directory, will not read, or will not parse is
their mistake.
Every failure on the AGENT side is a scored zero: the task asked for a file and the agent did
not produce it. `read_reference_file` is the one reader of a reference, for plan and grade.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from typing import assert_never

from coder_eval.env.host import host_inside
from coder_eval.grading import scoring
from coder_eval.grading.checkers import CheckerMisuseError, Evidence, result, scored_zero
from coder_eval.grading.files import read_or_none
from coder_eval.schema.inputs.criteria import ReferenceComparisonCriterion
from coder_eval.schema.records.grade import CriterionResult


logger = logging.getLogger(__name__)


NO_REFERENCE_DIR = "No reference directory provided (task.reference not set)"
"""What the criterion says when the task declared no reference to compare against."""


class ReferenceComparison:
    """``reference_comparison``: AST or token similarity against the reference."""

    async def check(self, criterion: ReferenceComparisonCriterion, ev: Evidence) -> CriterionResult:
        if ev.reference_dir is None:
            return scored_zero(criterion, error=NO_REFERENCE_DIR)
        try:
            reference_code = read_reference_file(ev.reference_dir, criterion.reference_file)
        except ReferenceFileError as exc:
            raise CheckerMisuseError(str(exc)) from exc

        missing = f"Agent file not found: {criterion.agent_file}"
        agent_code, reason = await read_or_none(ev.workspace, criterion.agent_file, missing=missing)
        if agent_code is None:
            return scored_zero(criterion, error=reason if reason == missing else f"Failed to read agent file: {reason}")

        try:
            scored = await asyncio.to_thread(_similarity, criterion, agent_code, reference_code)
        except Exception as exc:  # noqa: BLE001 — a file that will not parse is the agent's, not the run's
            return scored_zero(criterion, error=f"Comparison failed: {exc}")

        heuristic = (
            f"Scored with difflib autojunk: {scored.elements} elements > {scoring.EXACT_SIMILARITY_LIMIT}\n"
            if scored.autojunk
            else ""
        )
        details = (
            f"Comparison method: {criterion.comparison_method}\n"
            + f"Similarity: {scored.value:.3f}\n"
            + heuristic
            + f"Threshold: {criterion.pass_threshold:.3f}"
        )
        return result(criterion, score=scored.value, details=details)


def _similarity(criterion: ReferenceComparisonCriterion, agent_code: str, reference_code: str) -> scoring.SequenceRatio:
    """The score the declared method produces. The Literal admits two, and each has a case.

    It runs in a worker thread: an exact sequence match of a long file takes seconds.
    """
    match criterion.comparison_method:
        case "ast":
            return scoring.score_ast_similarity(agent_code, reference_code)
        case "token":
            return scoring.score_token_similarity(agent_code, reference_code)
        case _:
            assert_never(criterion.comparison_method)


class ReferenceFileError(ValueError):
    """A ``reference_comparison.reference_file`` that will not serve as a reference; the message says why."""


def read_reference_file(reference_dir: Path, reference_file: str) -> str:
    """The text of ``reference_file`` inside ``reference_dir``: confined, read, non-empty and Python.

    Plan and grade both read a reference through it. The path is confined after symlinks resolve.

    Raises:
        ReferenceFileError: the file escapes the reference directory, is a pipe or a device, will
            not read, is empty, or does not parse as Python.
    """
    path = (reference_dir / reference_file).resolve()
    if not host_inside(path, reference_dir):
        raise ReferenceFileError(
            f"reference_comparison.reference_file escapes the reference directory: {reference_file}"
        )
    if path.exists() and not (path.is_file() or path.is_dir()):
        raise ReferenceFileError(f"reference_comparison.reference_file is not a regular file: {reference_file}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReferenceFileError(
            f"reference_comparison.reference_file {reference_file!r} could not be read from the "
            + f"task's reference directory: {exc}"
        ) from exc
    if not text:
        raise ReferenceFileError(f"reference_comparison.reference_file is empty: {reference_file}")
    try:
        ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        raise ReferenceFileError(
            f"reference_comparison.reference_file {reference_file!r} is not valid Python: {exc}"
        ) from exc
    return text

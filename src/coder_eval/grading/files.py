"""The criteria that read one file of the workspace as text, as 0.12.7 scored them.

`file_exists`, `file_contains`, `file_matches_regex` and `file_check`. Each is one checker object;
the family (and `json_check`) shares :func:`read_or_none`, the glob-resolution note a details
string carries when a pattern resolved to exactly one file (:func:`with_resolved`), and the
``Score: x.xx`` details form (:func:`scored_details`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from coder_eval.env.paths import is_glob
from coder_eval.grading.checkers import Evidence, result, scored_zero
from coder_eval.kernel.errors import cut_head
from coder_eval.kernel.ports import Workspace
from coder_eval.schema.inputs.criteria import (
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
)
from coder_eval.schema.records.grade import CriterionResult


async def read_or_none(workspace: Workspace, path: str, *, missing: str) -> tuple[str | None, str]:
    """The file's text, or ``None`` and the reason there is none.

    A pattern matching several files, or a file that cannot be read (a directory behind a link,
    no permission), comes back as a reason rather than an exception: an agent can plant either,
    so it is a scored failure and never an escalation.
    """
    try:
        return await workspace.read_text(path), ""
    except FileNotFoundError:
        return None, missing
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"{path}: {exc.strerror or type(exc).__name__}"


async def resolved_label(workspace: Workspace, path: str) -> str | None:
    """The workspace path a glob resolved to, or ``None`` when the path was literal.

    0.12.7's ``Sandbox.resolved_path_label``: a details string names what was graded
    exactly when that differs from what the task asked for. A literal path short-circuits,
    because `Workspace.label` walks the tree and a literal can only ever resolve to itself —
    under docker that walk is an extra ``docker exec`` per criterion.
    """
    if not is_glob(path):
        return None
    label = await workspace.label(path)
    return label if label != path else None


def missing_file(path: str) -> str:
    return f"File '{path}' does not exist"


class FileExists:
    """``file_exists``: 1.0 when anything is at the path, a directory included."""

    async def check(self, criterion: FileExistsCriterion, ev: Evidence) -> CriterionResult:
        exists = await ev.workspace.exists(criterion.path)
        details = f"File '{criterion.path}' {'exists' if exists else 'does not exist'}"
        resolved = await resolved_label(ev.workspace, criterion.path)
        return result(criterion, score=1.0 if exists else 0.0, details=with_resolved(details, resolved))


class FileContains:
    """``file_contains``: the fraction of required strings present and forbidden ones absent."""

    async def check(self, criterion: FileContainsCriterion, ev: Evidence) -> CriterionResult:
        content, reason = await read_or_none(ev.workspace, criterion.path, missing=missing_file(criterion.path))
        if content is None:
            return scored_zero(criterion, error=reason)

        scores, parts = _include_exclude_scores(content, criterion.includes, criterion.excludes or [], show_empty=True)
        score = sum(scores) / len(scores) if scores else 1.0
        resolved = await resolved_label(ev.workspace, criterion.path)
        return result(criterion, score=score, details=scored_details(resolved, parts, score))


class FileMatchesRegex:
    """``file_matches_regex``: binary on one pattern, in either polarity."""

    async def check(self, criterion: FileMatchesRegexCriterion, ev: Evidence) -> CriterionResult:
        content, reason = await read_or_none(ev.workspace, criterion.path, missing=missing_file(criterion.path))
        if content is None:
            return scored_zero(criterion, error=reason)

        score, match = _pattern_score(criterion.pattern, criterion.flags, criterion.must_match, content)
        if criterion.must_match:
            if match:
                details = f"Pattern '{criterion.pattern}' found in file (matched: '{cut_head(match.group(), 100)}')"
            else:
                details = f"Pattern '{criterion.pattern}' not found in file"
        elif match is None:
            details = f"Pattern '{criterion.pattern}' correctly absent from file"
        else:
            matched_text = cut_head(match.group(), 100)
            details = f"Pattern '{criterion.pattern}' found but should not be present (matched: '{matched_text}')"
        resolved = await resolved_label(ev.workspace, criterion.path)
        return result(criterion, score=score, details=with_resolved(details, resolved))


class FileCheck:
    """``file_check``: existence, then the mean of whichever sub-check categories are active."""

    async def check(self, criterion: FileCheckCriterion, ev: Evidence) -> CriterionResult:
        if not await ev.workspace.exists(criterion.path):
            return scored_zero(criterion, error=missing_file(criterion.path))

        resolved = await resolved_label(ev.workspace, criterion.path)
        if not criterion.includes and not criterion.excludes and not criterion.patterns:
            return result(criterion, score=1.0, details=with_resolved(f"File '{criterion.path}' exists", resolved))

        content, reason = await read_or_none(ev.workspace, criterion.path, missing=missing_file(criterion.path))
        if content is None:
            return scored_zero(criterion, error=reason)

        scores, parts = _include_exclude_scores(content, criterion.includes, criterion.excludes, show_empty=False)
        if criterion.patterns:
            pattern_scores = [_pattern_score(p.pattern, p.flags, p.must_match, content)[0] for p in criterion.patterns]
            matched = sum(1 for score in pattern_scores if score == 1.0)
            scores.append(sum(pattern_scores) / len(pattern_scores))
            parts.append(f"Patterns: {matched}/{len(pattern_scores)} matched")
        score = sum(scores) / len(scores)
        return result(criterion, score=score, details=scored_details(resolved, parts, score))


def with_resolved(details: str, resolved: str | None) -> str:
    """``details`` with the file a glob resolved to appended, when it did."""
    return f"{details} (resolved: {resolved})" if resolved else details


def scored_details(resolved: str | None, parts: Sequence[str], score: float) -> str:
    """The ``Resolved: …; <parts>; Score: x.xx`` details a scored multi-part check writes."""
    head = [f"Resolved: {resolved}"] if resolved else []
    return "; ".join([*head, *parts, f"Score: {score:.2f}"])


def _include_exclude_scores(
    content: str, includes: Sequence[str], excludes: Sequence[str], *, show_empty: bool
) -> tuple[list[float], list[str]]:
    """One score and one details part per non-empty list; ``show_empty`` writes ``Includes: 0/0 found`` too."""
    scores: list[float] = []
    parts: list[str] = []
    if includes or show_empty:
        found = sum(1 for text in includes if text in content)
        parts.append(f"Includes: {found}/{len(includes)} found")
        if includes:
            scores.append(found / len(includes))
    if excludes:
        present = sum(1 for text in excludes if text in content)
        scores.append(1.0 - (present / len(excludes)))
        parts.append(f"Excludes: {len(excludes) - present}/{len(excludes)} absent")
    return scores, parts


def _pattern_score(pattern: str, flags: int, must_match: bool, content: str) -> tuple[float, re.Match[str] | None]:
    """1.0 when the pattern's search agrees with ``must_match``, else 0.0, and the match."""
    match = re.compile(pattern, flags).search(content)
    return (1.0 if (match is not None) == must_match else 0.0), match

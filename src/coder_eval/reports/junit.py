"""`junit.xml`: one testcase per row, grouped by variant, plus the skipped tasks and the suite gates.

A CI ingester reads it, so the count attributes are always derived from the emitted children.
Every string that enters the tree passes the XML 1.0 character filter, and `ElementTree` escapes
markup; this module only builds a tree, it never parses XML.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from coder_eval.grading.judge_context import truncate
from coder_eval.grading.suite import GateVerdict, gate_verdict
from coder_eval.pipeline.run_layout import GRADE_LOG
from coder_eval.reports.row_facts import criterion_mark
from coder_eval.reports.templating import UNGRADED_SCORE_TEXT, gate_text
from coder_eval.schema.records.common import Outcome, ReplicateKey, score_value
from coder_eval.schema.records.grade import CriterionResult, Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan, SkippedTask
from coder_eval.schema.records.suite import SuiteVerdict


_ILLEGAL_XML = re.compile("[^\\x09\\x0A\\x0D\\x20-\\uD7FF\\uE000-\\uFFFD\\U00010000-\\U0010FFFF]")
_BODY_LIMIT = 10_000
"""A failure body's cap, in characters: an agent's detail dump can be huge."""


def render_junit(index: RunIndex, plan: Plan, grades: Mapping[ReplicateKey, Grade]) -> str:
    """The JUnit document of one run. ``grades`` holds each graded row's last grade."""
    root = ET.Element("testsuites", {"name": xml_safe(index.run_id)})
    grouped: dict[str, list[RowSummary]] = {}
    for row in index.rows:
        grouped.setdefault(row.key.variant_id, []).append(row)
    every_case: list[ET.Element] = []
    for variant, rows in grouped.items():
        suite = ET.SubElement(root, "testsuite", {"name": xml_safe(variant)})
        cases = [_task_case(row, grades.get(row.key)) for row in rows]
        suite.extend(cases)
        _set_counts(suite, cases)
        every_case.extend(cases)
    for extra in (_skipped_suite(plan.skipped), _gate_suite(index)):
        if extra is not None:
            root.append(extra)
            every_case.extend(extra.findall("testcase"))
    root.set(
        "time",
        _time_attr(sum(d for row in index.rows if (d := row.duration) is not None and _finite(d))),
    )
    _set_counts(root, every_case)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")


def xml_safe(text: str) -> str:
    """``text`` without the characters XML 1.0 forbids; `ElementTree` escapes ``<>&`` itself."""
    return _ILLEGAL_XML.sub("", text)


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value >= 0


def _time_attr(value: float | None) -> str:
    """A JUnit ``time``: three places, ``0.000`` for an unmeasured or non-finite duration."""
    return f"{value:.3f}" if _finite(value) and value is not None else "0.000"


def _set_counts(element: ET.Element, cases: Sequence[ET.Element]) -> None:
    """The counts, derived from the children: nothing tracked separately can drift."""
    element.set("tests", str(len(cases)))
    for attribute, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
        element.set(attribute, str(sum(1 for case in cases if case.find(tag) is not None)))


def _task_case(row: RowSummary, grade: Grade | None) -> ET.Element:
    name = f"{row.task_id}[{row.key.replicate:02d}]"
    classname = (Path(row.task_path).stem if row.task_path else "") or row.key.variant_id
    case = ET.Element(
        "testcase", {"name": xml_safe(name), "classname": xml_safe(classname), "time": _time_attr(row.duration)}
    )
    properties = [
        ("model_used", row.model_used),
        ("weighted_score", score_value(row.weighted_score)),
        ("total_cost_usd", row.total_cost_usd),
        ("total_tokens", row.total_tokens),
        ("visible_turns", row.visible_turns),
    ]
    present = [(key, value) for key, value in properties if value is not None]
    if present:
        element = ET.SubElement(case, "properties")
        for key, value in present:
            ET.SubElement(element, "property", {"name": key, "value": xml_safe(str(value))})
    match row.category:
        case "succeeded":
            return case
        case "ungraded":
            ET.SubElement(case, "skipped", {"message": _ungraded_reason(row)})
            return case
        case "failed" | "error" | "infra_error":
            tag = "failure" if row.category == "failed" else "error"
            message = row.status.value
            if row.category == "infra_error":
                message = f"infra ({row.error_boundary}): {message}"
            child = ET.SubElement(case, tag, {"message": message})
            child.text = _body(row, grade)
            return case


def _body(row: RowSummary, grade: Grade | None) -> str:
    """The criteria lines of the last grade, then its diagnostics; the status and the row's error text when
    there is none."""
    lines = criterion_lines(grade.criteria) if grade is not None and grade.criteria else []
    if not lines:
        score = score_value(row.weighted_score)
        score_text = f"{score:.2f}" if score is not None else UNGRADED_SCORE_TEXT
        lines = [f"status={row.status.value} weighted_score={score_text}"]
        if row.error_message is not None:
            lines.append(row.error_message)
    if grade is not None and grade.diagnostics:
        lines += [
            "",
            "Post-failure artifact evidence (diagnostic only; does not affect status or weighted score):",
            *criterion_lines(grade.diagnostics, diagnostic=True),
        ]
    return xml_safe(truncate("\n".join(lines), _BODY_LIMIT))


def criterion_lines(results: Sequence[CriterionResult], *, diagnostic: bool = False) -> list[str]:
    """One line per criterion; unavailable evidence is never shown as a failed check."""
    lines: list[str] = []
    for result in results:
        detail = result.details or result.error
        measured = score_value(result.score)
        score = f"{measured:.2f}" if measured is not None else UNGRADED_SCORE_TEXT
        match mark := criterion_mark(result, diagnostic=diagnostic):
            case "NOT EVALUATED":
                lines.append(f"[NOT EVALUATED] {result.type}: {result.description}")
            case "DIAGNOSTIC PASS" | "DIAGNOSTIC FAIL":
                lines.append(f"[{mark}] {result.type}: score {score} — {result.description}")
            case "INFO":
                lines.append(f"[INFO] {result.type}: score {score} — {result.description}")
                continue
            case "PASS":
                lines.append(f"[PASS] {result.type}: {result.description}")
                continue
            case "FAIL" if measured is not None and measured < result.pass_threshold:
                threshold = f"{result.pass_threshold:.2f}"
                lines.append(f"[FAIL] {result.type}: score {score} < threshold {threshold} — {result.description}")
            case "FAIL":
                lines.append(f"[FAIL] {result.type}: score {score} — {result.description}")
        if detail:
            lines.append(detail)
    return lines


def skipped_name(path: str) -> str:
    """A skipped task's case name: its path, ``/``-separated and without the suffix, on every OS."""
    return str(PurePosixPath(path.replace("\\", "/")).with_suffix(""))


def _skipped_suite(skipped: Sequence[SkippedTask]) -> ET.Element | None:
    if not skipped:
        return None
    suite = ET.Element("testsuite", {"name": "skipped"})
    cases: list[ET.Element] = []
    for entry in skipped:
        case = ET.SubElement(suite, "testcase", {"name": xml_safe(skipped_name(entry.path)), "classname": "skipped"})
        ET.SubElement(case, "skipped", {"message": xml_safe(entry.reason)})
        cases.append(case)
    _set_counts(suite, cases)
    return suite


def _gate_suite(index: RunIndex) -> ET.Element | None:
    """One case per gated suite (`gate_verdict`): it fails with ``suite gate <gate_text>`` when the
    gate failed or was not evaluated, with the verdict's ``not_evaluated_reason``."""
    gates: list[tuple[str, SuiteVerdict, GateVerdict]] = [
        (name, tally.suite, gate)
        for name, tally in index.tallies.by_variant_suite.items()
        if tally.suite is not None and (gate := gate_verdict(tally)) is not None
    ]
    if not gates:
        return None
    suite = ET.Element("testsuite", {"name": "suite-gates"})
    cases: list[ET.Element] = []
    for name, verdict, gate in gates:
        case = ET.SubElement(suite, "testcase", {"name": xml_safe(name), "classname": "suite-gates"})
        cases.append(case)
        if gate == "passed":
            continue
        lines: list[str] = []
        for aggregate in verdict.criterion_aggregates:
            for check in aggregate.threshold_checks:
                if check.passed:
                    continue
                if check.actual_value is None:
                    lines.append(f"{check.metric}: metric not emitted (min {check.min_value})")
                else:
                    lines.append(f"{check.metric}: {check.actual_value} < {check.min_value}")
            if aggregate.error:
                lines.append(f"{aggregate.criterion_type}: {aggregate.error}")
        failure = ET.SubElement(
            case, "failure", {"message": f"suite gate {gate_text(gate, verdict.not_evaluated_reason)}"}
        )
        failure.text = xml_safe(truncate("\n".join(lines), _BODY_LIMIT))
    _set_counts(suite, cases)
    return suite


def _ungraded_reason(row: RowSummary) -> str:
    """Why an ungraded row has no verdict: a dialog that gave the agent no turn, or no grade recorded."""
    if row.outcome is Outcome.ENDED_BEFORE_FIRST_TURN:
        return "not graded: the dialog ended before the agent's first turn"
    return f"not graded: no grade phase (coder-eval execute), or the grade escalated (see {GRADE_LOG})"

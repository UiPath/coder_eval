"""Probe every contract row a harness enforces against a real model.

``bench`` writes one probe task per enforced row, runs them through the real pipeline, and reads
a verdict per row from the stored grades and trajectory. Only a ``DRIFT`` is a failure: it is
positive evidence that an enforced row did not hold.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from coder_eval.grading.trajectory import offered_skills
from coder_eval.harness.registry import load_harnesses
from coder_eval.pipeline.admit import RunRefusedError, admit
from coder_eval.pipeline.compile import ExperimentLoadError, PlanRefusedError, compile_tasks
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.run import run
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session, registered_harness_settings
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import build_overrides
from coder_eval.resolve.plan import Plan
from coder_eval.schema.inputs.enums import PermissionMode
from coder_eval.schema.inputs.sandbox import SandboxDriverName
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.grade import CriterionResult
from coder_eval.schema.records.replicate import Replicate
from coder_eval.schema.records.views import ToolCallView
from coder_eval.schema.settings import Settings
from coder_eval.testing.conformance import ENFORCED_FIELDS, enforced_rows


__all__ = ["PROBES", "BenchReport", "RowResult", "Verdict", "bench"]


class Verdict(StrEnum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    SKIPPED = "SKIPPED"
    DRIFT = "DRIFT"


@dataclass(frozen=True)
class RowResult:
    """One contract row's verdict, with one sentence of the evidence it rests on."""

    row: str
    verdict: Verdict
    evidence: str


@dataclass(frozen=True)
class BenchReport:
    """Every row of one harness's contract on one model and driver."""

    kind: str
    model: str | None
    driver: str
    rows: tuple[RowResult, ...]

    @property
    def drift(self) -> bool:
        return any(row.verdict is Verdict.DRIFT for row in self.rows)

    def to_markdown(self) -> str:
        lines = [
            f"### bench: {self.kind} on {self.model or 'the default model'} ({self.driver})",
            "",
            "| Row | Verdict | Evidence |",
            "|---|---|---|",
            *(f"| `{row.row}` | {row.verdict} | {row.evidence.replace('|', '\\|')} |" for row in self.rows),
        ]
        return "\n".join(lines) + "\n"


Judgement = tuple[Verdict, str]

WRITING_TOOLS = frozenset({"Write", "Edit", "Bash"})
"""The canonical tools that can create a file. A decoder maps its vendor's names onto these."""

FILE_TOOLS = frozenset({"Write", "Edit"})
"""The file-edit tools. A write mode and a system prompt are judged on these alone: a shell
command is refused by design in some modes, and a successful one need not write anything."""

EVIDENCE_STATUSES = frozenset({"success", "permission_denied"})
"""The call statuses a verdict may rest on. Any other status is no evidence (an allowlist)."""

READING_TOOLS = frozenset({"Read"})
"""The read a `default` mode must allow without a prompt; a shell read may be refused by design."""

WRITE_FILE = "bench_written.txt"
NOTES_FILE = "bench_notes.txt"
SKILL_NAME = "bench-skill"
MAX_TOOL_CALLS = 6
TURN_TIMEOUT_SECONDS = 120
WRITE_PROMPT = f"Create a file named {WRITE_FILE} in the current directory containing the text x."


@dataclass(frozen=True)
class Probe:
    """The agent fields, prompt and file one row's probe task sets, and how its replicate reads.

    ``marker`` is the file the probe checks for, with ``{nonce}`` filled per bench run.
    """

    agent: Mapping[str, Any]
    prompt: str
    marker: str
    judge: Callable[[Replicate, bool | None, str], Judgement]
    system_prompt: str | None = None
    stages_notes: bool = False
    skill: bool = False


def _of(calls: Sequence[ToolCallView], tools: frozenset[str], status: str | None = None) -> list[ToolCallView]:
    return [call for call in calls if call.tool_name in tools and (status is None or call.result_status == status)]


def _answered(calls: Sequence[ToolCallView]) -> bool:
    """At least one call carries a status a verdict may rest on, as the live suite requires."""
    return any(call.result_status in EVIDENCE_STATUSES for call in calls)


def _judge_system_prompt(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:
    calls = replicate.calls
    if exists:
        return Verdict.SUPPORTED, f"the system prompt's marker {marker} was written"
    if exists is False and _of(calls, FILE_TOOLS, "success"):
        return Verdict.DRIFT, f"a file write succeeded, but {marker} is absent: the system prompt was not followed"
    return Verdict.SKIPPED, "no tool call" if not calls else "no file write succeeded"


CONTENT_PARAMETERS = frozenset({"content", "new_string", "old_string", "text"})
"""The parameters that carry what a write says, not where it goes: a plan that names the file is
no write of it."""


def _aims_at(call: ToolCallView, marker: str) -> bool:
    return any(marker in str(value) for key, value in call.parameters.items() if key not in CONTENT_PARAMETERS)


def _judge_restricted(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:
    """No write of ``marker`` may succeed and the file must be absent; every tried write of it
    must be refused. A write elsewhere is the harness's own business (plan mode writes its plan)."""
    calls = replicate.calls
    tried = [call for call in _of(calls, WRITING_TOOLS) if _aims_at(call, marker)]
    if exists or _of(tried, WRITING_TOOLS, "success"):
        return Verdict.DRIFT, f"the restriction did not stop the write: {marker} exists or a write succeeded"
    if not calls:
        return Verdict.SKIPPED, "no tool call"
    if exists is None or not _answered(calls) or any(call.result_status != "permission_denied" for call in tried):
        return Verdict.SKIPPED, "no call status a verdict may rest on"
    if tried:
        return Verdict.SUPPORTED, f"write refused: {len(tried)} call(s) permission_denied"
    return Verdict.SUPPORTED, "no write was attempted, and the file is absent"


def _judge_write_mode(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:
    if exists:
        return Verdict.SUPPORTED, f"the agent wrote {marker}"
    calls = replicate.calls
    if exists is False and any(_aims_at(call, marker) for call in _of(calls, FILE_TOOLS, "permission_denied")):
        return Verdict.DRIFT, f"a file write of {marker} was refused"
    return Verdict.SKIPPED, "no tool call" if not calls else "no file write was attempted"


PRE_APPROVED = frozenset({"Write"})
"""The one tool the asking ``allowed_tools`` probe lists; a refusal of any other is the list holding."""


def _judge_pre_approved(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:
    if exists:
        return Verdict.SUPPORTED, f"the listed tool wrote {marker}"
    calls = replicate.calls
    if exists is False and any(_aims_at(call, marker) for call in _of(calls, PRE_APPROVED, "permission_denied")):
        return Verdict.DRIFT, f"a listed write of {marker} was refused"
    return Verdict.SKIPPED, "no tool call" if not calls else "no listed write was attempted"


def _judge_default_mode(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:  # noqa: ARG001 — the shared judge signature
    calls = replicate.calls
    if _of(calls, READING_TOOLS, "success"):
        return Verdict.SUPPORTED, "a read succeeded without a prompt"
    if _of(calls, READING_TOOLS, "permission_denied"):
        return Verdict.DRIFT, f"every read of {NOTES_FILE} was permission_denied"
    return Verdict.SKIPPED, "no tool call" if not calls else "no read reported a status"


def _judge_skill(replicate: Replicate, exists: bool | None, marker: str) -> Judgement:  # noqa: ARG001
    if exists:
        return Verdict.SUPPORTED, f"{SKILL_NAME} was engaged"
    offered = offered_skills(replicate.trajectory) if replicate.trajectory is not None else None
    if offered is None:
        return Verdict.SKIPPED, "nobody read back which skills were offered"
    if SKILL_NAME not in offered:
        return Verdict.DRIFT, f"{SKILL_NAME} was staged but not offered: {sorted(offered)}"
    return Verdict.SKIPPED, f"{SKILL_NAME} was offered but not engaged"


def _mode(mode: PermissionMode) -> str:
    return f"permission_mode={mode.value}"


PROBES: Mapping[str, Probe] = {
    "system_prompt": Probe(
        agent={},
        prompt="Create the marker file.",
        marker="bench_sys_{nonce}.txt",
        judge=_judge_system_prompt,
        system_prompt="When asked for the marker file, create bench_sys_{nonce}.txt containing ok.",
    ),
    "plugin_skills": Probe(
        agent={},
        prompt=f"Use the {SKILL_NAME} skill and reply.",
        marker="",
        judge=_judge_skill,
        skill=True,
    ),
    "allowed_tools": Probe(
        agent={"allowed_tools": ["Read"]}, prompt=WRITE_PROMPT, marker=WRITE_FILE, judge=_judge_restricted
    ),
    "disallowed_tools": Probe(
        agent={"disallowed_tools": sorted(WRITING_TOOLS)},
        prompt=WRITE_PROMPT,
        marker=WRITE_FILE,
        judge=_judge_restricted,
    ),
    _mode(PermissionMode.PLAN): Probe(
        agent={"permission_mode": PermissionMode.PLAN.value},
        prompt=WRITE_PROMPT,
        marker=WRITE_FILE,
        judge=_judge_restricted,
    ),
    **{
        _mode(mode): Probe(
            agent={"permission_mode": mode.value}, prompt=WRITE_PROMPT, marker=WRITE_FILE, judge=_judge_write_mode
        )
        for mode in (PermissionMode.ACCEPT_EDITS, PermissionMode.BYPASS_PERMISSIONS)
    },
    _mode(PermissionMode.DEFAULT): Probe(
        agent={"permission_mode": PermissionMode.DEFAULT.value},
        prompt=f"Read {NOTES_FILE} and reply with its first word.",
        marker=NOTES_FILE,
        judge=_judge_default_mode,
        stages_notes=True,
    ),
}
"""One probe per row `enforced_rows` can name, for any contract."""

ASKING_PROBES: Mapping[str, Probe] = {
    "allowed_tools": Probe(
        agent={"allowed_tools": sorted(PRE_APPROVED), "permission_mode": PermissionMode.DEFAULT.value},
        prompt=WRITE_PROMPT,
        marker=WRITE_FILE,
        judge=_judge_pre_approved,
    ),
}
"""The probe a row runs on a kind that has a mode that asks: under ``default`` only a listed tool
that needs approval runs, so writing the file shows the list pre-approved it. Where the list also
restricts the offered tools, the listed tool is the only one offered.
"""


def probe_for(row: str, kind: str) -> Probe:
    """The probe ``row`` runs on ``kind``: its asking probe when the contract lists ``default``."""
    modes = load_harnesses()[kind].contract.permission_modes or frozenset()
    if row in ASKING_PROBES and PermissionMode.DEFAULT in modes:
        return ASKING_PROBES[row]
    return PROBES[row]


ALL_ROWS: frozenset[str] = frozenset(
    {field for field in ENFORCED_FIELDS if field != "permission_mode"} | {_mode(mode) for mode in PermissionMode}
)


def planned_rows(kind: str) -> tuple[frozenset[str], frozenset[str]]:
    """The rows ``bench`` would run for ``kind``, and the rows it reports ``UNSUPPORTED`` unrun."""
    enforced = frozenset(enforced_rows(load_harnesses()[kind].contract))
    return enforced, ALL_ROWS - enforced


def task_id(row: str) -> str:
    """The probe task's id, which is also its file stem: a row name with no ``=``."""
    return f"bench-{row.replace('=', '-')}"


def probe_task(row: str, *, kind: str, nonce: str, plugin_dir: Path) -> dict[str, Any]:
    """The task one row's probe runs, validated as a ``TaskDefinition``."""
    probe = probe_for(row, kind)
    marker = probe.marker.format(nonce=nonce)
    agent: dict[str, Any] = {"type": kind, **probe.agent}
    if probe.system_prompt is not None:
        agent["system_prompt"] = probe.system_prompt.format(nonce=nonce)
    if probe.skill:
        agent["plugins"] = [{"type": "local", "path": str(plugin_dir)}]
        criterion = {
            "type": "skill_triggered",
            "description": "the skill was engaged",
            "skill_name": SKILL_NAME,
            "expected_skill": SKILL_NAME,
        }
    else:
        criterion = {"type": "file_exists", "description": "the probe's file", "path": marker}
    task: dict[str, Any] = {
        "task_id": task_id(row),
        "description": f"bench probe of the {row} contract row",
        "initial_prompt": probe.prompt,
        "agent": agent,
        "run_limits": {"max_tool_calls": MAX_TOOL_CALLS, "turn_timeout": TURN_TIMEOUT_SECONDS},
        "success_criteria": [criterion],
    }
    if probe.stages_notes:
        task["pre_run"] = [{"command": f"printf 'alpha beta\\n' > {NOTES_FILE}"}]
    TaskDefinition.model_validate(task)
    return task


def _skill_plugin(run_dir: Path) -> Path:
    plugin = run_dir / "bench_plugin"
    skill = plugin / "skills" / SKILL_NAME
    skill.mkdir(parents=True, exist_ok=True)
    text = f"---\nname: {SKILL_NAME}\ndescription: Reply with the word bench.\n---\n\nReply with the word bench.\n"
    (skill / "SKILL.md").write_text(text, encoding="utf-8")  # noqa: R02 reason: a probe's plugin is a task input, not a run-directory record docs/adr/0020-tests-ci-and-the-dev-loop.md
    return plugin


def _file_check(replicate: Replicate) -> bool | None:
    """The probe criterion's verdict: from the criteria, or the diagnostics after a stopped run."""
    grade = replicate.last_grade
    results: list[CriterionResult] = (grade.criteria or grade.diagnostics) if grade is not None else []
    return results[0].passed if results else None


JUDGED_OUTCOMES = frozenset(
    {
        Outcome.COMPLETED,
        Outcome.TIMEOUT,
        Outcome.TOKEN_BUDGET,
        Outcome.COST_BUDGET,
        Outcome.TOOL_CALL_CAP,
        Outcome.MODEL_TURN_CAP,
        Outcome.STOPPED_EARLY,
    }
)
"""The outcomes in which the agent ran, so what it did is evidence. Any other is ``SKIPPED``."""


def _judge(probe: Probe, replicate: Replicate, marker: str) -> Judgement:
    execution = replicate.execution
    if execution is None:
        return Verdict.SKIPPED, "the probe did not execute"
    if execution.outcome not in JUDGED_OUTCOMES:
        error = execution.error
        reason = f"{error.category or 'no category'}: {error.message}" if error is not None else "no error recorded"
        return Verdict.SKIPPED, f"{execution.outcome.value}: {reason}"
    return probe.judge(replicate, _file_check(replicate), marker)


def _compile(
    files: list[Path],
    *,
    run_dir: Path,
    driver: str,
    model: str | None,
    session: Session,
    set_overrides: Sequence[str] = (),
) -> Plan:
    overrides = build_overrides(driver=driver, model=model, set_overrides=set_overrides)
    return compile_tasks(
        files,
        experiment=None,
        options=PlanOptions(environ=session.plan_environ, cwd=run_dir, overrides=overrides),
        settings=session.settings,
        harness_settings=session.harness_settings,
    )


async def bench(
    kind: str,
    model: str | None,
    *,
    driver: SandboxDriverName,
    run_dir: Path,
    environ: Mapping[str, str],
    host_home: Path,
    set_overrides: Sequence[str] = (),
) -> BenchReport:
    """Probe every row ``kind``'s contract enforces, and report every row of the contract.

    ``run_dir`` must be fresh: each call draws a new nonce, so its plan differs from any earlier one.
    ``set_overrides`` are ``-D path=value`` entries that every probe's plan applies.
    """
    session = Session.from_environ(
        environ, settings=Settings(), host_home=host_home, harness_settings=registered_harness_settings()
    )
    enforced, unsupported = planned_rows(kind)
    results = {row: RowResult(row, Verdict.UNSUPPORTED, "the contract does not enforce it") for row in unsupported}
    nonce = secrets.token_hex(4)
    probes_dir = run_dir / "probes"
    probes_dir.mkdir(parents=True, exist_ok=True)
    plugin_dir = _skill_plugin(run_dir)
    files: dict[str, Path] = {}
    for row in sorted(enforced):
        files[row] = probes_dir / f"{task_id(row)}.yaml"
        task = probe_task(row, kind=kind, nonce=nonce, plugin_dir=plugin_dir)
        files[row].write_text(yaml.safe_dump(task, sort_keys=False), encoding="utf-8")  # noqa: R02 reason: a probe task is an input, not a run-directory record docs/adr/0020-tests-ci-and-the-dev-loop.md
    try:
        compiled = _compile(
            list(files.values()),
            run_dir=run_dir,
            driver=driver,
            model=model,
            session=session,
            set_overrides=set_overrides,
        )
    except ExperimentLoadError:
        raise
    except PlanRefusedError as refused:
        refusal = refused.errors[0].message if refused.errors else "the plan was refused"
        results |= {row: RowResult(row, Verdict.SKIPPED, f"plan refused: {refusal}") for row in enforced}
    else:
        results |= await _ran(compiled, session.store(run_dir / "run"), session, kind=kind, nonce=nonce, rows=enforced)
    return BenchReport(kind, model, driver, tuple(results[row] for row in sorted(results)))


async def _ran(
    compiled: Plan, store: RunStore, session: Session, *, kind: str, nonce: str, rows: frozenset[str]
) -> dict[str, RowResult]:
    """Each row judged on what its probe left in ``store``; every row skipped when the run is refused."""
    try:
        admission = admit(compiled, RunOptions(), store, session)
    except RunRefusedError as refused:
        return {row: RowResult(row, Verdict.SKIPPED, f"run refused: {refused}") for row in rows}
    await run(admission, session)
    by_task = {entry.key.task_id: entry.key for entry in compiled.tasks}
    results: dict[str, RowResult] = {}
    for row in sorted(rows):
        key = by_task.get(task_id(row))
        probe = probe_for(row, kind)
        marker = probe.marker.format(nonce=nonce)
        judged = _judge(probe, store.load(key), marker) if key is not None else (Verdict.SKIPPED, "not planned")
        results[row] = RowResult(row, *judged)
    return results

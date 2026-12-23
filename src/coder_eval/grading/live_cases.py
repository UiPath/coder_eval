"""Live-verdict contract cases: the data type, the synthetic trajectory, and the cases shipped.

A `ContractCase` walks a growing trajectory and names the verdict at every prefix; a `LiveCase`
pairs it with the criterion it is about. `trajectory_of` builds the one synthetic shape a
criterion test and a case share. Of each shipped criterion, the polarities an instance claims
decidable are each the terminal verdict of some case, or R08 names the gap.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from coder_eval.kernel.ports import Verdict
from coder_eval.kernel.timing import at_ms
from coder_eval.schema.inputs.criteria import CommandExecutedCriterion, CommandMatchOn, SkillTriggeredCriterion
from coder_eval.schema.inputs.criteria.base import LiveSuccessCriterion
from coder_eval.schema.records.atif import (
    AtifAgent,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
    Trajectory,
)
from coder_eval.schema.records.common import Outcome
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    HarnessRef,
    ObservationExtension,
    ObservationStatus,
    ToolCallExtension,
    TrajectoryExtension,
    TurnEntry,
    with_extension,
)


@dataclass(frozen=True, slots=True)
class ContractCase:
    """One live criterion's expected answers over a growing trajectory."""

    name: str
    prefixes: tuple[Trajectory, ...]
    expected: tuple[Verdict, ...]

    def __post_init__(self) -> None:
        if len(self.prefixes) != len(self.expected):
            raise ValueError(
                f"contract case {self.name!r} has {len(self.prefixes)} prefix(es) and "
                + f"{len(self.expected)} expected verdict(s); each prefix needs exactly one"
            )


SYNTHETIC_EPOCH = datetime(2026, 1, 1, 0, 0, 0)  # noqa: DTZ001 — every recorded stamp is naive UTC
"""Where a synthetic trajectory's stamps start. Naive UTC, like every stamp the kernel writes."""


@dataclass(frozen=True, slots=True)
class ToolCallSpec:
    """One tool call a synthetic trajectory should hold.

    Enough to drive a criterion or a live verdict and nothing more: what was called, with what
    arguments, how it ended, and which thread issued it. ``status=None`` is a call with no
    recorded observation, as a migrated 0.12 record holds.
    """

    tool: str = "Bash"
    parameters: Mapping[str, object] = field(default_factory=dict)
    status: ObservationStatus | None = "success"
    sequence: int | None = None
    turn: int = 1
    attempt: int = 1
    thread_id: str | None = None
    result: str | None = "ok"
    native_name: str | None = None
    """The harness's own name, when a decoder maps it to the canonical ``tool``; ``None`` is ``tool``."""


def trajectory_of(calls: Sequence[ToolCallSpec]) -> Trajectory:
    """A trajectory holding exactly ``calls``, one agent step each, in order.

    What a criterion test and a live-verdict contract case build their fixtures from, so both
    read one shape. Each call gets its own step, which is what lets a sub-agent's thread and the
    main thread's calls sit in one trajectory. With no calls at all the trajectory still holds one
    agent step: a run that issued nothing still ran, and ATIF refuses an empty step list.
    """
    steps = [_synthetic_step(index, spec) for index, spec in enumerate(calls, start=1)] or [
        Step(step_id=1, source="agent", message="", extra=with_extension(None, AgentStepExtension(turn=1)))
    ]
    turns = sorted({(spec.turn, spec.attempt) for spec in calls}) or [(1, 1)]
    return Trajectory(
        agent=AtifAgent(name="synthetic", version="1"),
        steps=steps,
        extra=with_extension(
            None,
            TrajectoryExtension(
                harness=HarnessRef(kind="none"),
                turns=[TurnEntry(turn=turn, attempt=attempt, outcome=Outcome.COMPLETED) for turn, attempt in turns],
            ),
        ),
    )


def _synthetic_step(index: int, spec: ToolCallSpec) -> Step:
    call_id = f"toolu_{index:03d}"
    observation = (
        Observation(
            results=[
                ObservationResult(
                    source_call_id=call_id,
                    content=spec.result,
                    extra=with_extension(None, ObservationExtension(status=spec.status)),
                )
            ]
        )
        if spec.status is not None
        else None
    )
    return Step(
        step_id=index,
        source="agent",
        message="",
        tool_calls=[
            ToolCall(
                tool_call_id=call_id,
                function_name=spec.tool,
                arguments=dict(spec.parameters),
                extra=with_extension(
                    None,
                    ToolCallExtension(
                        canonical_name=spec.tool,
                        native_name=spec.native_name or spec.tool,
                        sequence=spec.sequence if spec.sequence is not None else index - 1,
                        issued_at=at_ms(SYNTHETIC_EPOCH, index),
                    ),
                ),
            )
        ],
        observation=observation,
        extra=with_extension(None, AgentStepExtension(turn=spec.turn, attempt=spec.attempt, thread_id=spec.thread_id)),
    )


@dataclass(frozen=True, slots=True)
class LiveCase:
    """One contract case together with the criterion instance it is about.

    A criterion type ships its cases on its `CriterionEntry`, and rule R08 needs both halves:
    the instance to build the verdict from, and the case to replay against it.
    """

    criterion: LiveSuccessCriterion
    case: ContractCase


def bash(command: str, status: ObservationStatus | None = "success") -> ToolCallSpec:
    return ToolCallSpec(tool="Bash", parameters={"command": command}, status=status)


def skill(name: str, status: ObservationStatus | None = "success") -> ToolCallSpec:
    return ToolCallSpec(tool="Skill", parameters={"skill": name}, status=status)


def prefixes(calls: Sequence[ToolCallSpec], expected: Sequence[Verdict], *, name: str) -> ContractCase:
    """One case over every prefix of ``calls``, the empty one first; ``expected`` has one entry each."""
    return ContractCase(
        name=name,
        prefixes=tuple(trajectory_of(list(calls[:length])) for length in range(len(calls) + 1)),
        expected=tuple(expected),
    )


def skill_criterion(*, skill_name: str, expected_skill: str) -> SkillTriggeredCriterion:
    return SkillTriggeredCriterion(
        description=f"skill_triggered[{skill_name}]", skill_name=skill_name, expected_skill=expected_skill
    )


def command_criterion(
    *,
    pattern: str | None = "curl",
    min_count: int = 1,
    max_count: int | None = None,
    require_success: bool = False,
    tool_name: str | list[str] | None = "Bash",
    match_on: CommandMatchOn = "command_text",
) -> CommandExecutedCriterion:
    return CommandExecutedCriterion(
        description=f"command_executed[{pattern}]",
        tool_name=tool_name,
        command_pattern=pattern,
        min_count=min_count,
        max_count=max_count,
        require_success=require_success,
        match_on=match_on,
    )


POSITIVE = skill_criterion(skill_name="target-skill", expected_skill="target-skill")

type Row = tuple[LiveSuccessCriterion, Sequence[ToolCallSpec], Sequence[Verdict], str]
"""One case: the criterion, its calls, one expected verdict per prefix (the empty one first), the name."""


def cases_of(rows: Sequence[Row]) -> tuple[LiveCase, ...]:
    return tuple(LiveCase(criterion, prefixes(calls, expected, name=name)) for criterion, calls, expected, name in rows)


SKILL_TRIGGERED_CASES = cases_of(
    [
        (
            POSITIVE,
            [bash("ls -la"), skill("target-skill"), bash("echo done")],
            ["undecided", "undecided", "pass", "pass"],
            "positive row: expected skill engages via the Skill tool",
        ),
        (
            POSITIVE,
            [skill("other-skill"), skill("target-skill"), skill("third-skill")],
            ["undecided", "undecided", "pass", "pass"],
            "positive row: a distractor engages FIRST, expected skill still passes",
        ),
        (
            POSITIVE,
            [bash("ls .agents/skills"), bash("cat .agents/skills/target-skill/SKILL.md")],
            ["undecided", "undecided", "pass"],
            "positive row: non-Claude engagement by reading the skill off disk",
        ),
        (
            POSITIVE,
            [bash("ls -la"), bash("cat README.md")],
            ["undecided", "undecided", "undecided"],
            "positive row: expected skill never engages -> never decides",
        ),
        (
            skill_criterion(skill_name="beta", expected_skill="beta"),
            [bash("ls skills/alpha/"), bash("ls skills/beta/"), bash("echo done")],
            ["undecided", "undecided", "pass", "pass"],
            "positive row: foreign skill path read FIRST via shell, expected read later still passes",
        ),
        (
            skill_criterion(skill_name="other-skill", expected_skill="target-skill"),
            [bash("ls -la"), skill("other-skill"), skill("target-skill")],
            ["undecided", "undecided", "fail", "fail"],
            "distractor row: a wrong skill engaging is a decidable miss",
        ),
        (
            POSITIVE,
            [skill("target-skill", status="permission_denied"), skill("target-skill")],
            ["undecided", "undecided", "pass"],
            "positive row: a refused Skill call does not engage; the later success does",
        ),
        (
            POSITIVE,
            [
                bash("cat .agents/skills/target-skill/SKILL.md", status="permission_denied"),
                bash("cat .agents/skills/target-skill/SKILL.md", status=None),
            ],
            ["undecided", "undecided", "pass"],
            "positive row: a refused read does not engage; a read with no observation does",
        ),
        (
            POSITIVE,
            [skill("target-skill", status="error")],
            ["undecided", "pass"],
            "positive row: a Skill call that failed engages",
        ),
        (
            POSITIVE,
            [skill("target-skill", status="unknown")],
            ["undecided", "pass"],
            "positive row: a Skill call the run closed as unknown engages",
        ),
    ]
)

COMMAND_EXECUTED_CASES = cases_of(
    [
        (
            command_criterion(min_count=2),
            [bash("echo hello"), bash("curl https://example.com"), bash("curl https://example.org"), bash("echo bye")],
            ["undecided", "undecided", "undecided", "pass", "pass"],
            "no upper bound + positive floor: passes when the count reaches min_count",
        ),
        (
            command_criterion(min_count=1),
            [bash("curl https://a"), bash("curl https://b"), bash("curl https://c")],
            ["undecided", "pass", "pass", "pass"],
            "no upper bound: the pass holds as the count grows past min_count",
        ),
        (
            command_criterion(pattern="rm -rf", min_count=0, max_count=0),
            [bash("ls -la"), bash("rm -rf /tmp/scratch"), bash("echo done")],
            ["undecided", "undecided", "fail", "fail"],
            "must-NOT-run form (min 0 / max 0): the first forbidden match fails",
        ),
        (
            command_criterion(min_count=1, max_count=1),
            [bash("curl https://example.com"), bash("curl https://example.org")],
            ["undecided", "undecided", "fail"],
            "upper bound exceeded: fails only once the count passes max_count",
        ),
        (
            command_criterion(min_count=1, max_count=3),
            [bash("curl https://example.com"), bash("echo done")],
            ["undecided", "undecided", "undecided"],
            "bounded range: a pass is not final until end-of-run, so never decides live",
        ),
        (
            command_criterion(pattern="echo ping", min_count=1, max_count=2),
            [bash("echo ping"), bash("echo ping"), bash("echo ping")],
            ["undecided", "undecided", "undecided", "fail"],
            "bounded window then overrun: undecided through [min, max], fail past max",
        ),
        (
            command_criterion(min_count=0, max_count=None),
            [bash("curl https://example.com"), bash("curl https://example.org")],
            ["undecided", "undecided", "undecided"],
            "no bounds at all (min 0 / max None): neither polarity is decidable",
        ),
        (
            command_criterion(min_count=1, require_success=True),
            [bash("curl https://example.com", status="error"), bash("echo done")],
            ["undecided", "undecided", "undecided"],
            "require_success: a crashed match never counts toward the live pass",
        ),
        (
            command_criterion(min_count=1, require_success=True),
            [bash("curl https://example.com", status="error"), bash("curl https://example.org"), bash("echo done")],
            ["undecided", "undecided", "pass", "pass"],
            "require_success: the pass latches only on the successful match",
        ),
        (
            command_criterion(min_count=1, require_success=True),
            [bash("curl https://example.com"), bash("curl https://example.org", status=None)],
            ["undecided", "pass", "pass"],
            "a call with no observation is not successful; the earlier pass holds",
        ),
        (
            command_criterion(min_count=1, tool_name=None),
            [
                ToolCallSpec(tool="Write", parameters={"file_path": "fetch.sh", "content": "curl https://example.com"}),
                ToolCallSpec(tool="TodoWrite", parameters={"todos": [{"content": "curl https://example.com"}]}),
                bash("curl https://example.com"),
            ],
            ["undecided", "undecided", "undecided", "pass"],
            "tool_name unset: a Write body or a TodoWrite item naming the command never counts; the Bash call does",
        ),
        (
            command_criterion(pattern="rm -rf", min_count=0, max_count=0, tool_name=None),
            [
                ToolCallSpec(tool="Write", parameters={"file_path": "clean.sh", "content": "rm -rf /tmp/scratch"}),
                bash("echo done"),
                bash("rm -rf /tmp/scratch"),
            ],
            ["undecided", "undecided", "undecided", "fail"],
            "tool_name unset must-NOT-run guard: a Write body does not trip it; running the command fails",
        ),
        (
            command_criterion(pattern=r"example\.com/docs", min_count=2, tool_name=["Bash", "WebFetch"]),
            [
                ToolCallSpec(
                    tool="Write", parameters={"file_path": "notes.md", "content": "see https://example.com/docs"}
                ),
                ToolCallSpec(tool="WebFetch", parameters={"url": "https://example.com/docs", "prompt": "read"}),
                bash("curl https://example.com/docs"),
            ],
            ["undecided", "undecided", "undecided", "pass"],
            "tool_name [Bash, WebFetch]: the Write body never counts; the WebFetch URL and the curl in Bash each count",
        ),
        (
            command_criterion(pattern=r"^uip flow debug\b", min_count=0, max_count=0, match_on="simple_commands"),
            [bash("echo 'uip flow debug'"), bash("cd p && uip flow debug f")],
            ["undecided", "undecided", "fail"],
            "simple_commands must-NOT-run guard: an echo string does not trip it; running the command fails",
        ),
        (
            command_criterion(pattern=r"^uip flow debug\b", match_on="simple_commands"),
            [bash("ls"), bash("timeout 60 uip flow debug f")],
            ["undecided", "undecided", "pass"],
            "simple_commands: an anchored pattern passes on a command behind a timeout wrapper",
        ),
    ]
)

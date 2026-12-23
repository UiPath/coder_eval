"""The four criteria that read what the agent did, not what it left behind.

`command_executed`, `commands_efficiency`, `cli_called` and `skill_triggered`. The call counts
read `views.tool_calls`, every thread, which is what 0.12.7's ``turn.commands`` held: a
sub-agent's calls counted. The live verdicts (`grading/live.py`) share these matchers, so a live
decision and the final score cannot disagree about which calls matched.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

from coder_eval.env.recorder import parse_entries, unreadable_reason
from coder_eval.grading.checkers import CheckerMisuseError, Evidence, result, scored_zero
from coder_eval.grading.classification import NO, YES, expected_label_of
from coder_eval.grading.shell_commands import NOT_POSIX, command_flag_index, looks_like_shell, simple_command_texts
from coder_eval.kernel.errors import cut_head
from coder_eval.schema.inputs.argv_match import argv_matches
from coder_eval.schema.inputs.criteria import (
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandsEfficiencyCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult
from coder_eval.schema.records.views import (
    ToolCallView,
    compute_commands_efficiency,
    tool_calls,
    trajectory_extension,
)


logger = logging.getLogger(__name__)


MAX_PATTERN_SEARCH_LEN = 2000
"""Bounds each regex search on a long command; every window is at most this long and
normalisation runs per window, so `shlex` needs no separate guard."""

WINDOW_OVERLAP = 256
"""Overlap between the pieces of one logical line longer than the bound, so a match up to this
long is never split across two pieces."""

_LOGICAL_LINE_END = re.compile(r"(?<!\\)(?:\\\\)*\n")
"""Where one logical shell line ends: a newline after an even run of backslashes (zero included)."""

SKILL_PATH_RE = re.compile(r"(?=skills[\\/]+([A-Za-z0-9][A-Za-z0-9_-]*)[\\/]+)")
"""Both separator styles, because telemetry records the command as the agent emitted it; the
lookahead admits an overlapping ``skills/skills/<name>/``."""


@lru_cache(maxsize=1024)
def normalize_shell(cmd_text: str) -> str | None:
    """The quote-resolved, wrapper-stripped form of a shell command, or ``None``.

    Unwraps a ``bash``/``sh``/``zsh -c`` wrapper and resolves quoting with `shlex`, so a pattern
    matches argv semantics however the agent quoted an argument. ``None`` when the text will not
    parse (an odd quote count); the caller then keeps only the raw text.

    Not purely additive: the same haystacks feed ``exclude_pattern`` and the ``max_count`` gate,
    so a command that counted on the raw text alone can stop counting.
    """
    try:
        tokens = shlex.split(cmd_text, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    if looks_like_shell(tokens[0]) and (k := command_flag_index(tokens)) is not None and k < len(tokens) - 1:
        rest = tokens[k + 1 :]
        if len(rest) == 1:
            try:
                tokens = shlex.split(rest[0], posix=True)
            except ValueError:
                return None
        else:
            tokens = rest
    return " ".join(tokens)


def search_windows(cmd_text: str) -> list[str]:
    """The slices of ``cmd_text`` a pattern is searched in, each at most the ReDoS bound.

    The first window is the leading ``MAX_PATTERN_SEARCH_LEN`` characters. The rest of the
    command is packed into windows that start and end on logical-line boundaries (a
    backslash-continued line stays whole), so a command on a line after a long heredoc is still
    seen. One logical line longer than the bound is cut into bound-sized pieces that overlap by
    ``WINDOW_OVERLAP``. The work is linear in the command length.
    """
    return [cmd_text[start:end] for start, end in search_bounds(cmd_text)]


def search_bounds(cmd_text: str) -> list[tuple[int, int]]:
    """The ``(start, end)`` of each window of `search_windows`.

    For ``pattern.search(cmd_text, start, end)``: it scans no more than the window, and ``^``
    matches only at the start of ``cmd_text``, never at a window that starts inside it; ``$``
    still matches at the end of every window.
    """
    cap = MAX_PATTERN_SEARCH_LEN
    if len(cmd_text) <= cap:
        return [(0, len(cmd_text))]
    bounds: list[tuple[int, int]] = []
    start = end = 0
    for line_end in [m.end() for m in _LOGICAL_LINE_END.finditer(cmd_text)] + [len(cmd_text)]:
        if line_end - start > cap:
            if end > start:
                bounds.append((start, end))
                start = end
            while line_end - start > cap:
                bounds.append((start, start + cap))
                start += cap - WINDOW_OVERLAP
        end = line_end
    if end > start:
        bounds.append((start, end))
    return [(0, cap)] + [(s, e) for s, e in bounds if s > 0]


def match_haystacks(cmd_text: str, *, is_shell: bool) -> list[str]:
    """The strings a pattern may match for one call.

    A shell command gives every search window of `search_windows` and each window's normalised
    form when it parses and differs; normalising per window keeps every haystack within the ReDoS
    bound. Any other call gives only its leading ``MAX_PATTERN_SEARCH_LEN`` characters: its
    parameters are JSON, and a later window of a Write or Edit body is file content, not something
    the agent ran. ``is_shell`` is the caller's decision, not re-derived here.
    """
    if not is_shell:
        return [cmd_text[:MAX_PATTERN_SEARCH_LEN]]
    haystacks: list[str] = []
    for window in search_windows(cmd_text):
        haystacks.append(window)
        normalized = normalize_shell(window)
        if normalized is not None and normalized != window:
            haystacks.append(normalized)
    return haystacks


def is_shell_call(call: ToolCallView) -> bool:
    """Whether the call is a shell call: a ``Bash`` call, or any call with a ``command`` parameter."""
    return call.tool_name == "Bash" or "command" in call.parameters


def search_text(call: ToolCallView, *, tool_named: bool) -> tuple[str, bool] | None:
    """The text a pattern searches in one call and whether it is a shell command string, or ``None``.

    A shell call is searched on its ``command``: a string with the shell windows and
    normalisation, an argv list as its JSON (it never reaches `shlex`), a missing or empty one
    not at all. Another call is searched on its JSON parameters only when the criterion names
    its tool (``tool_named``): a Write body or a TodoWrite item can name a command that never
    ran. ``None`` never matches a ``command_pattern`` and is never excluded.
    """
    raw = call.parameters.get("command")
    if is_shell_call(call):
        if not raw:
            return None
        if isinstance(raw, str):
            return raw, True
        return json.dumps(raw), False
    if tool_named:
        return json.dumps(call.parameters), False
    return None


def _simple_commands_of(call: ToolCallView) -> tuple[str, ...] | str | None:
    """The simple commands of a shell call (`simple_command_texts`), or ``None`` for a call with none to split.

    An argv list of strings is re-quoted with `shlex.join` and split like a string. A call from a
    PowerShell tool is not POSIX shell, whatever its text: its native or its canonical name says so
    (a decoder can map a PowerShell tool to ``Bash``).
    """
    if not is_shell_call(call):
        return None
    command = call.parameters.get("command")
    if isinstance(command, list) and command and all(isinstance(word, str) for word in command):
        command = shlex.join(command)
    if not isinstance(command, str) or not command:
        return None
    if any("powershell" in name.lower() for name in (call.native_name, call.tool_name)):
        return NOT_POSIX
    return simple_command_texts(command)


def _matching_units(
    units: Sequence[str], pattern: re.Pattern[str] | None, exclude: re.Pattern[str] | None
) -> list[str]:
    """The simple commands that both patterns accept, each searched within its `search_bounds`."""
    matched: list[str] = []
    for unit in units:
        bounds = search_bounds(unit)
        if pattern is not None and not any(pattern.search(unit, start, end) for start, end in bounds):
            continue
        if exclude is not None and any(exclude.search(unit, start, end) for start, end in bounds):
            continue
        matched.append(unit)
    return matched


@dataclass(frozen=True, slots=True)
class Matches:
    """What `matching_commands` found."""

    labels: list[str]
    """One per match, for the details string: a call, or with ``match_on: simple_commands`` a simple command."""
    unsearched: list[ToolCallView]
    """The calls a ``command_pattern`` missed because `search_text` gave them no text."""
    raw_fallbacks: dict[str, int]
    """Reason to the number of shell calls that ``match_on: simple_commands`` matched on their raw text."""


def matching_commands(
    criterion: CommandExecutedCriterion,
    calls: Sequence[ToolCallView],
    pattern: re.Pattern[str] | None,
    exclude: re.Pattern[str] | None,
) -> Matches:
    """The matches of this criterion, the unsearched calls and the raw-text fallbacks.

    With ``match_on: simple_commands`` each simple command of a shell call is matched on its own,
    and each one that matches counts; a call that does not split takes the ``command_text`` path.
    Shared by the checker and the live verdict, so a call can never count for one and not the other.
    """
    matched: list[str] = []
    unsearched: list[ToolCallView] = []
    raw_fallbacks: dict[str, int] = {}
    named = [criterion.tool_name] if isinstance(criterion.tool_name, str) else criterion.tool_name
    for call in calls:
        if named is not None and call.tool_name not in named:
            continue
        if criterion.require_success and call.result_status != "success":
            continue
        units = _simple_commands_of(call) if criterion.match_on == "simple_commands" else None
        if isinstance(units, tuple):
            matched.extend(_matching_units(units, pattern, exclude))
            continue
        if isinstance(units, str):
            raw_fallbacks[units] = raw_fallbacks.get(units, 0) + 1
        searched = search_text(call, tool_named=named is not None)
        haystacks = [] if searched is None else match_haystacks(searched[0], is_shell=searched[1])
        if pattern is not None and not any(pattern.search(hay) for hay in haystacks):
            if searched is None:
                unsearched.append(call)
            continue
        if exclude is not None and any(exclude.search(hay) for hay in haystacks):
            continue
        if searched is not None and searched[1]:
            matched.append(searched[0])
        else:
            matched.append(f"{call.tool_name}({cut_head(json.dumps(call.parameters), 80)})")
    return Matches(matched, unsearched, raw_fallbacks)


def compile_pattern(raw: str | None) -> re.Pattern[str] | None:
    """One pattern compiled with ``re.DOTALL``, or ``None`` when there is none.

    ``DOTALL`` because agents write multi-line bash with backslash continuations, and a pattern
    that must span them is the common case. The criterion model refused a pattern that does not
    compile, so this never raises.
    """
    return None if raw is None else re.compile(raw, re.DOTALL)


def compiled_patterns(criterion: CommandExecutedCriterion) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    """``command_pattern`` and ``exclude_pattern``, compiled; the checker and the live verdict share it."""
    return compile_pattern(criterion.command_pattern), compile_pattern(criterion.exclude_pattern)


class CommandExecuted:
    """``command_executed``: how many of the agent's calls matched, against the declared bounds."""

    async def check(self, criterion: CommandExecutedCriterion, ev: Evidence) -> CriterionResult:
        trajectory = ev.require_trajectory()
        matches = matching_commands(criterion, tool_calls(trajectory), *compiled_patterns(criterion))
        count = len(matches.labels)
        if criterion.max_count is None:
            score = 1.0 if criterion.min_count == 0 else min(1.0, count / criterion.min_count)
            range_text = f"{count}/{criterion.min_count} required"
        else:
            score = 1.0 if criterion.min_count <= count <= criterion.max_count else 0.0
            range_text = f"{count} matches (allowed range {criterion.min_count}..{criterion.max_count})"

        details = f"Matched {range_text} commands (filters: {_filter_text(criterion)})"
        details += _unsearched_note(criterion, matches.unsearched, count)
        details += _raw_fallback_note(matches.raw_fallbacks)
        if matches.labels:
            details += f"\nExamples: {[cut_head(example, 120) for example in matches.labels[:3]]}"
        return result(criterion, score=score, details=details)


def _filter_text(criterion: CommandExecutedCriterion) -> str:
    filters: list[str] = []
    if isinstance(criterion.tool_name, str):
        filters.append(f"tool_name={criterion.tool_name}")
    elif criterion.tool_name is not None:
        filters.append(f"tool_name=[{', '.join(criterion.tool_name)}]")
    if criterion.command_pattern is not None:
        filters.append(f"pattern=/{criterion.command_pattern}/")
    if criterion.require_success:
        filters.append("require_success=True")
    if criterion.exclude_pattern is not None:
        filters.append(f"exclude=/{criterion.exclude_pattern}/")
    if criterion.match_on == "simple_commands":
        filters.append("match_on=simple_commands")
    return ", ".join(filters) if filters else "none"


def _unsearched_note(criterion: CommandExecutedCriterion, unsearched: Sequence[ToolCallView], count: int) -> str:
    """Why the calls a ``command_pattern`` could not search did not count, or ``""`` when the count is met.

    The hint to set ``tool_name`` is given only when naming a tool makes one of them searchable.
    """
    if not unsearched or count >= criterion.min_count:
        return ""
    hint = (
        " Set tool_name to search the params of another tool."
        if any(not is_shell_call(call) for call in unsearched)
        else ""
    )
    return f"\n{len(unsearched)} call(s) without a command were not searched.{hint}"


def _raw_fallback_note(raw_fallbacks: dict[str, int]) -> str:
    """Which shell calls ``match_on: simple_commands`` matched on their raw text, and why, or ``""``."""
    if not raw_fallbacks:
        return ""
    reasons = ", ".join(f"{n} {reason}" for reason, n in sorted(raw_fallbacks.items()))
    return f"\nmatch_on=simple_commands: {sum(raw_fallbacks.values())} call(s) matched on raw text ({reasons})."


class CommandsEfficiency:
    """``commands_efficiency``: the expected budget over what the agent actually spent."""

    async def check(self, criterion: CommandsEfficiencyCriterion, ev: Evidence) -> CriterionResult:
        trajectory = ev.require_trajectory()
        actual = len(tool_calls(trajectory))
        if actual == 0:
            return result(criterion, score=0.0, details="No commands recorded (agent may not have run)")
        score = compute_commands_efficiency(actual, criterion.expected_commands)
        over = actual - criterion.expected_commands
        budget = " (at or under budget)" if over <= 0 else f" (over budget by {over} commands)"
        details = f"Commands: {actual}, expected: {criterion.expected_commands}, efficiency: {score:.3f}{budget}"
        return result(criterion, score=score, details=details)


RECORDER_LINES = "the run's recorder lines"
"""How the details name the log 0.12.7 addressed by path."""


class CliCalled:
    """``cli_called``: how many recorded invocations matched, over the run's recorder lines.

    Three refuse-to-score paths: a shim that could not import its
    matcher, one whose rules raised, and a record nobody can read. A recorder log that the runner
    could not read and no later read recovered refuses the same way. Each is a gating 0.0
    and none raises: every one is reachable by the agent, and ERROR would be a better outcome for a
    failing agent than FAILED. The two that read files — a missing log and its ``.error`` sidecar —
    collapse into "the run had no stream": the criterion fails and its score stays unmeasured, so a
    ``max_count: 0`` guard does not pass with nothing to read. A guard met with zero matches says
    "guard unproven" in its details: a typo in a facet also matches nothing.
    """

    async def check(self, criterion: CliCalledCriterion, ev: Evidence) -> CriterionResult:
        lines = ev.require_recorder_lines()

        usable, unusable = parse_entries(lines)
        mine = [record for _, record in usable if criterion.tool is None or record.get("tool") == criterion.tool]

        refusal = _untrustworthy(mine, unusable, unreadable=unreadable_reason(lines))
        if refusal is not None:
            return scored_zero(criterion, error=refusal)

        matches = [record for argv, record in usable if _record_matches(criterion, argv, record)]
        count = len(matches)
        within_lower = count >= criterion.min_count
        within_upper = criterion.max_count is None or count <= criterion.max_count
        return result(
            criterion,
            score=1.0 if within_lower and within_upper else 0.0,
            details=_cli_details(criterion, count, usable, within_lower=within_lower, within_upper=within_upper),
        )


def _untrustworthy(mine: Sequence[dict[str, object]], unusable: int, *, unreadable: str | None) -> str | None:
    """Why this log cannot be scored at all, or ``None`` when it can.

    ``unreadable`` is the reason of the runner's last marker for a read that failed and that no
    later read recovered.
    """
    broken = [record for record in mine if record.get("sidecar_error") is not None]
    if broken:
        return (
            f"Recorder could not import its matcher module on {len(broken)} invocation(s), so no "
            + "response rule was tried and the agent saw the entry defaults throughout. "
            + f"First: {broken[0].get('sidecar_error')!r}"
        )
    faults = [record for record in mine if record.get("rule_error") is not None]
    if faults:
        return (
            f"Recorder could not evaluate its response rules on {len(faults)} invocation(s), so the "
            + "agent saw fallback output the task did not describe. The log cannot be trusted. "
            + f"First: {faults[0].get('rule_error')!r}"
        )
    if unreadable is not None:
        return (
            f"The recorder log could not be read after an attempt ({unreadable}), so that attempt's calls are missing"
        )
    if unusable:
        logger.warning(
            "cli_called: %d unusable recorder record(s) (unparseable, not an object, or argv not a string list)",
            unusable,
        )
        return (
            f"{RECORDER_LINES.capitalize()} have {unusable} unusable record(s): a line that is "
            + "not JSON, not an object, or whose 'argv' is not a list of strings. The verdict "
            + "cannot be trusted, so the criterion fails rather than scoring an incomplete log."
        )
    return None


def _record_matches(criterion: CliCalledCriterion, argv: list[str], record: dict[str, object]) -> bool:
    """Whether one record satisfies every configured facet.

    ``tool`` is a property of the record, not of the arguments, so it is checked here rather than
    inside `argv_matches`.
    """
    if criterion.tool is not None and record.get("tool") != criterion.tool:
        return False
    return argv_matches(criterion.match_spec, argv)


def _cli_details(
    criterion: CliCalledCriterion,
    count: int,
    usable: Sequence[tuple[list[str], dict[str, object]]],
    *,
    within_lower: bool,
    within_upper: bool,
) -> str:
    bound = f"min_count={criterion.min_count}"
    if criterion.max_count is not None:
        bound += f", max_count={criterion.max_count}"
    wanted = ", ".join(_cli_facets(criterion))
    if count == 0 and criterion.max_count == 0:
        return (
            f"0 invocation(s) matched ({wanted}); guard unproven: a typo in verb, positional or flags "
            + "would also match nothing"
        )
    if within_lower and within_upper:
        return f"{count} invocation(s) matched ({wanted}); satisfies {bound}"
    if not within_lower:
        sample = "; ".join(cut_head(shlex.join(argv), 120) for argv, _ in usable[:3])
        more = f" (+{len(usable) - 3} more)" if len(usable) > 3 else ""
        recorded = f" Recorded: {sample}{more}" if sample else ""
        return (
            f"{count} invocation(s) matched ({wanted}); needs {bound}. "
            + f"{len(usable)} invocation(s) recorded in {RECORDER_LINES}.{recorded}"
        )
    return f"{count} invocation(s) matched ({wanted}) but {bound} forbids it"


def _cli_facets(criterion: CliCalledCriterion) -> list[str]:
    """What the criterion asked for, as the details name it.

    The verb comes from ``verb_spellings``, not ``verb``: a ``verb_any_of`` criterion would
    otherwise print no verb at all and hide the constraint that failed.
    """
    facets: list[str] = []
    if criterion.tool is not None:
        facets.append(f"tool={criterion.tool!r}")
    if spellings := criterion.verb_spellings:
        facets.append(f"verb={' | '.join(' '.join(tokens) for tokens in spellings)!r}")
    if criterion.positional is not None:
        facets.append(f"positional={criterion.positional!r}")
    if criterion.flags:
        facets.append(f"flags={sorted(criterion.flags)}")
    return facets


def engaged_skill_names(call: ToolCallView) -> set[str]:
    """Every skill one call engaged, whichever agent issued it.

    Claude Code engages a skill through an explicit ``Skill`` tool call; an agent without that
    tool engages one by reading its files, which puts ``skills/<name>/`` in a parameter. The full
    set rather than a yes/no, so a caller can see a competing engagement. A call engages unless its
    result is ``permission_denied``: a refused call was blocked by the permission check, so it read
    no skill file (ADR 0013#skill-engagement-unless-refused). The result status decides, not what
    the call did: a shell command that reads ``SKILL.md`` and then exits non-zero (``error``)
    engages. A call with no observation, or one that the run closed as ``unknown``, engages. A
    call that is open when its attempt ends is closed only then (`kernel/close.py::sweep_orphans`), so it
    engages at grading and in the live rounds of a later attempt, never in those of its own attempt.
    """
    if call.result_status == "permission_denied":
        return set()
    names: set[str] = set()
    if call.tool_name == "Skill":
        skill = call.parameters.get("skill") or ""
        if isinstance(skill, str) and skill:
            names.add(skill.split(":")[-1])
    for value in call.parameters.values():
        if isinstance(value, str):
            names.update(SKILL_PATH_RE.findall(value))
    return names


def all_engaged(trajectory: Trajectory) -> set[str]:
    """Every skill engaged anywhere in the trajectory.

    Any-engagement, not first-engagement: a row that reads the wrong ``SKILL.md`` before the
    right one is still credited for the right one, and a distractor engaged anywhere still counts
    against its own criterion.
    """
    names: set[str] = set()
    for call in tool_calls(trajectory):
        names.update(engaged_skill_names(call))
    return names


def offered_skills(trajectory: Trajectory) -> tuple[str, ...] | None:
    """What the run offered the agent: what the harness listed, else what the plan asked for.

    ``[]`` is an answer — the harness listed nothing — and gates; ``None`` means nobody read it
    back, which gates nothing. A listed ``<plugin>:<skill>`` name is the skill's own name, as the
    ``Skill`` call's namespace is stripped for engagement.
    """
    extension = trajectory_extension(trajectory)
    if extension is None:
        return None
    if extension.applied.skills_listed is not None:
        return tuple(name.split(":")[-1] for name in extension.applied.skills_listed)
    offered = extension.requested.skills_offered
    return tuple(offered) if offered is not None else None


class SkillTriggered:
    """``skill_triggered``: a binary classifier over whether the target skill was engaged."""

    async def check(self, criterion: SkillTriggeredCriterion, ev: Evidence) -> CriterionResult:
        trajectory = ev.require_trajectory()
        offered = offered_skills(trajectory)
        if offered is not None and criterion.skill_name not in offered:
            raise CheckerMisuseError(
                f"skill_triggered names skill {criterion.skill_name!r} but agent.plugins offered only "
                + f"{sorted(offered)}: the positive control cannot run. Check the plugin path (both "
                + "`<root>/skills/<name>/SKILL.md` and `<root>/<name>/SKILL.md` are accepted)."
            )

        observed = YES if criterion.skill_name in all_engaged(trajectory) else NO
        expected = expected_label_of(criterion)
        return result(
            criterion,
            score=1.0 if observed == expected else 0.0,
            details=f"observed={observed!r}, expected={expected!r} (skill_name={criterion.skill_name!r})",
            detail=ClassificationDetail(observed_label=observed, expected_label=expected),
        )

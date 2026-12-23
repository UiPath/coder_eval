"""The four trajectory criteria.

`cli_called` is `test_cli_called.py`'s. Each case builds its trajectory with
`coder_eval.grading.live_cases.trajectory_of`; the `min_count`/`max_count` arithmetic and every
``details`` string are those of 0.12.7.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, get_args

import pytest

from coder_eval.grading.checkers import NO_TRAJECTORY, AnyChecker, CheckerMisuseError, Evidence, check_one, unrunnable
from coder_eval.grading.live import CommandExecutedVerdict
from coder_eval.grading.live_cases import ToolCallSpec, trajectory_of
from coder_eval.grading.trajectory import MAX_PATTERN_SEARCH_LEN as CAP
from coder_eval.grading.trajectory import (
    WINDOW_OVERLAP,
    CommandExecuted,
    CommandsEfficiency,
    SkillTriggered,
    engaged_skill_names,
    match_haystacks,
    normalize_shell,
    search_windows,
)
from coder_eval.kernel.ports import Verdict
from coder_eval.schema.inputs.criteria import (
    BaseSuccessCriterion,
    CommandExecutedCriterion,
    CommandMatchOn,
    CommandsEfficiencyCriterion,
    SkillTriggeredCriterion,
)
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Unmeasured
from coder_eval.schema.records.extension import Applied, ObservationStatus, Requested
from coder_eval.schema.records.grade import ClassificationDetail, CriterionResult
from coder_eval.schema.records.views import tool_calls
from tests.corpus import REPO, changelog_0200
from tests.factories import score_of


def bash(command: object, *, status: ObservationStatus | None = "success", **overrides: Any) -> ToolCallSpec:
    return ToolCallSpec(tool="Bash", parameters={"command": command}, status=status, **overrides)


async def graded(
    checker: AnyChecker, criterion: BaseSuccessCriterion, trajectory: Trajectory | None
) -> CriterionResult:
    """One check through `check_one`, which turns a missing trajectory into its unrunnable result."""
    ev = Evidence(workspace=None, trajectory=trajectory)  # type: ignore[arg-type]  # these checkers read no workspace
    return await check_one(criterion, ev, checkers={criterion.type: checker})


async def run(criterion: CommandExecutedCriterion, calls: Sequence[ToolCallSpec] | None) -> CriterionResult:
    return await graded(CommandExecuted(), criterion, trajectory_of(calls) if calls is not None else None)


def _skill(name: str) -> ToolCallSpec:
    return ToolCallSpec(tool="Skill", parameters={"skill": name})


class TestCommandExecuted:
    async def test_match_found(self) -> None:
        criterion = CommandExecutedCriterion(
            description="Agent used curl to fetch weather",
            tool_name="Bash",
            command_pattern=r"curl.*wttr\.in",
            min_count=1,
            require_success=True,
        )
        result = await run(criterion, [bash("curl https://wttr.in/London")])
        assert score_of(result) == 1.0
        assert result.error is None

    async def test_no_match(self) -> None:
        criterion = CommandExecutedCriterion(
            description="Agent used curl", tool_name="Bash", command_pattern=r"curl", min_count=1
        )
        result = await run(criterion, [bash("ls -la")])
        assert score_of(result) == 0.0
        assert result.error is None

    async def test_no_trajectory_fails_with_an_unmeasured_score(self) -> None:
        """R04: nothing was observed, so nothing was measured; the guard still fails."""
        criterion = CommandExecutedCriterion(description="Agent used curl", command_pattern=r"curl", min_count=1)
        result = await run(criterion, None)
        assert (result.score, result.passed, result.status) == (Unmeasured(), False, "error")
        assert result.error == NO_TRAJECTORY

    async def test_empty_commands(self) -> None:
        """No short-circuit branch: zero matches scores by the same ``min_count`` maths."""
        criterion = CommandExecutedCriterion(description="Agent used any command", min_count=1)
        result = await run(criterion, [])
        assert score_of(result) == 0.0
        assert "0/1 required" in (result.details or "")

    async def test_tool_name_filter(self) -> None:
        calls = [
            ToolCallSpec(tool="Read", parameters={"file_path": "main.py"}),
            bash("python main.py"),
            ToolCallSpec(tool="Read", parameters={"file_path": "test.py"}),
        ]
        criterion = CommandExecutedCriterion(description="Agent used Read tool", tool_name="Read", min_count=2)
        result = await run(criterion, calls)
        assert score_of(result) == 1.0
        assert "2/2" in (result.details or "")

    async def test_require_success(self) -> None:
        calls = [
            bash("curl https://api.example.com", status="error"),
            bash("curl https://api.example.com"),
        ]
        criterion = CommandExecutedCriterion(
            description="Agent successfully used curl",
            tool_name="Bash",
            command_pattern=r"curl",
            min_count=2,
            require_success=True,
        )
        assert score_of(await run(criterion, calls)) == 0.5

    async def test_an_armed_criterion_counts_only_successes_by_default(self) -> None:
        calls = [bash("curl https://api.example.com", status="error"), bash("curl https://api.example.com")]
        criterion = CommandExecutedCriterion(
            description="armed",
            tool_name="Bash",
            command_pattern=r"curl",
            min_count=2,
            stop_early={"on_pass": "stop"},  # type: ignore[arg-type]
        )
        assert score_of(await run(criterion, calls)) == 0.5

    async def test_an_unobserved_call_counts_as_issued_but_not_as_successful(self) -> None:
        """A parallel call whose observation has not folded yet has ``result_status=None``."""
        calls = [bash("curl https://api.example.com", status=None)]  # type: ignore[arg-type]
        counted = CommandExecutedCriterion(description="issued", tool_name="Bash", command_pattern="curl", min_count=1)
        successful = CommandExecutedCriterion(
            description="succeeded",
            tool_name="Bash",
            command_pattern="curl",
            min_count=1,
            require_success=True,
        )
        assert score_of(await run(counted, calls)) == 1.0
        assert score_of(await run(successful, calls)) == 0.0

    async def test_partial_score(self) -> None:
        calls = [bash("git add ."), bash("git commit -m 'test'")]
        criterion = CommandExecutedCriterion(
            description="Agent used git commands", tool_name="Bash", command_pattern=r"git", min_count=3
        )
        assert score_of(await run(criterion, calls)) == pytest.approx(2.0 / 3.0, abs=0.01)

    async def test_match_multiline_command(self) -> None:
        """``.`` spans newlines so a backslash-continued command still matches."""
        command = (
            'uip is resources execute create "salesforce" "Contact" \\\n'
            '  --connection-id "abc-123" \\\n'
            '  --body \'{"LastName": "Smith"}\' \\\n'
            "  --output json"
        )
        criterion = CommandExecutedCriterion(
            description="Agent ran execute create with --body",
            tool_name="Bash",
            command_pattern=r"uip\s+is\s+resources\s+execute\s+create.*--body",
            min_count=1,
        )
        result = await run(criterion, [bash(command)])
        assert score_of(result) == 1.0
        assert result.error is None

    async def test_exclude_pattern_multiline(self) -> None:
        calls = [bash("uip foo \\\n  --help"), bash("uip foo \\\n  --bar")]
        criterion = CommandExecutedCriterion(
            description="Agent ran uip foo (not --help)",
            tool_name="Bash",
            command_pattern=r"uip\s+foo",
            exclude_pattern=r"foo.*--help",
            min_count=1,
        )
        result = await run(criterion, calls)
        assert score_of(result) == 1.0
        assert "1/1" in (result.details or "")

    async def test_no_filters(self) -> None:
        calls = [
            ToolCallSpec(tool="Read", parameters={"file_path": "a.py"}),
            bash("ls"),
            ToolCallSpec(tool="Write", parameters={"file_path": "b.py"}),
        ]
        criterion = CommandExecutedCriterion(description="Agent executed any commands", min_count=3)
        assert score_of(await run(criterion, calls)) == 1.0

    async def test_exclude_pattern_filters_help(self) -> None:
        calls = [
            bash("uip maestro flow process get --help 2>&1"),
            bash("uip maestro flow process get --process-key pk1 --feed-id fid1"),
        ]
        criterion = CommandExecutedCriterion(
            description="Agent ran uip maestro flow process get (not just --help)",
            tool_name="Bash",
            command_pattern=r"uip\s+maestro\s+flow\s+process\s+get",
            exclude_pattern=r"--help",
            min_count=1,
        )
        result = await run(criterion, calls)
        assert score_of(result) == 1.0
        assert "1/1" in (result.details or "")

    async def test_exclude_pattern_all_excluded(self) -> None:
        calls = [
            bash("uip maestro flow process get --help"),
            bash("uip maestro flow process get --help 2>&1"),
        ]
        criterion = CommandExecutedCriterion(
            description="Agent ran uip maestro flow process get (not just --help)",
            tool_name="Bash",
            command_pattern=r"uip\s+maestro\s+flow\s+process\s+get",
            exclude_pattern=r"--help",
            min_count=1,
        )
        assert score_of(await run(criterion, calls)) == 0.0

    async def test_exclude_pattern_no_positive_matches(self) -> None:
        criterion = CommandExecutedCriterion(
            description="Agent used curl",
            tool_name="Bash",
            command_pattern=r"curl",
            exclude_pattern=r"--help",
            min_count=1,
        )
        assert score_of(await run(criterion, [bash("ls -la")])) == 0.0

    async def test_exclude_pattern_non_bash_tool(self) -> None:
        calls = [
            ToolCallSpec(tool="Write", parameters={"file_path": "output.json", "content": '{"key": "value"}'}),
            ToolCallSpec(tool="Write", parameters={"file_path": "ignore.json", "content": '{"key": "value"}'}),
        ]
        criterion = CommandExecutedCriterion(
            description="Agent wrote a json file but not ignore.json",
            tool_name="Write",
            command_pattern=r"\.json",
            exclude_pattern=r"ignore\.json",
            min_count=1,
        )
        assert score_of(await run(criterion, calls)) == 1.0

    async def test_non_bash_tool(self) -> None:
        calls = [ToolCallSpec(tool="Write", parameters={"file_path": "output.json", "content": "{}"})]
        criterion = CommandExecutedCriterion(
            description="Agent wrote output.json",
            tool_name="Write",
            command_pattern=r"output\.json",
            min_count=1,
        )
        assert score_of(await run(criterion, calls)) == 1.0

    async def test_non_str_command_does_not_crash_criterion(self) -> None:
        """A Codex rollout can carry ``command`` as an argv LIST; `shlex` must never see it."""
        calls = [bash(["bash", "-lc", "ls"]), bash("echo hi")]
        criterion = CommandExecutedCriterion(description="ran bash", tool_name="Bash", min_count=1)
        result = await run(criterion, calls)
        assert result.error is None
        assert score_of(result) == 1.0
        assert "2/1" in (result.details or "")

    async def test_non_str_command_still_matches_sibling_by_pattern(self) -> None:
        calls = [bash(["bash", "-lc", "ls"]), bash("uip run foo")]
        criterion = CommandExecutedCriterion(
            description="ran uip", tool_name="Bash", command_pattern=r"uip\s+run", min_count=1
        )
        result = await run(criterion, calls)
        assert result.error is None
        assert score_of(result) == 1.0

    async def test_commands_from_every_attempt_are_counted(self) -> None:
        """A crash preserves what it ran; the retry continues in the same workspace."""
        calls = [
            bash("curl http://a", attempt=1),
            bash("curl http://b", attempt=1),
            bash("curl http://c", attempt=1),
            bash("curl http://d", attempt=2),
            bash("curl http://e", attempt=2),
        ]
        criterion = CommandExecutedCriterion(
            description="curled at least four times", tool_name="Bash", command_pattern="curl", min_count=4
        )
        assert score_of(await run(criterion, calls)) == 1.0

    async def test_negative_assertion_passes_when_no_match(self) -> None:
        criterion = CommandExecutedCriterion(
            description="must NOT call the retired endpoint",
            tool_name="Bash",
            command_pattern=r"uip\s+or\s+users\s+list",
            min_count=0,
            max_count=0,
        )
        assert score_of(await run(criterion, [bash("uip is resources list")])) == 1.0

    async def test_negative_assertion_fails_when_pattern_matched(self) -> None:
        criterion = CommandExecutedCriterion(
            description="must NOT call the retired endpoint",
            tool_name="Bash",
            command_pattern=r"uip\s+or\s+users\s+list",
            min_count=0,
            max_count=0,
        )
        result = await run(criterion, [bash("uip or users list")])
        assert score_of(result) == 0.0
        assert "allowed range 0..0" in (result.details or "")

    async def test_bounded_range_pass_inside(self) -> None:
        calls = [bash("curl http://api.example.com") for _ in range(4)]
        criterion = CommandExecutedCriterion(
            description="retried the right number of times",
            tool_name="Bash",
            command_pattern=r"curl",
            min_count=3,
            max_count=5,
        )
        assert score_of(await run(criterion, calls)) == 1.0

    async def test_bounded_range_fails_when_over_cap(self) -> None:
        calls = [bash("curl http://api.example.com") for _ in range(6)]
        criterion = CommandExecutedCriterion(
            description="retried the right number of times",
            tool_name="Bash",
            command_pattern=r"curl",
            min_count=3,
            max_count=5,
        )
        assert score_of(await run(criterion, calls)) == 0.0

    async def test_min_count_zero_no_max_is_trivially_satisfied(self) -> None:
        criterion = CommandExecutedCriterion(description="anything at all", min_count=0)
        assert score_of(await run(criterion, [])) == 1.0

    async def test_the_details_show_up_to_three_examples(self) -> None:
        calls = [bash(f"curl http://{letter}") for letter in "abcd"]
        criterion = CommandExecutedCriterion(
            description="curled", tool_name="Bash", command_pattern="curl", min_count=1
        )
        details = (await run(criterion, calls)).details or ""
        assert "curl http://a" in details
        assert "curl http://d" not in details

    async def test_a_sub_agents_calls_count(self) -> None:
        """A sub-agent's calls count too."""
        calls = [bash("curl http://a"), bash("curl http://b", thread_id="sub-1")]
        criterion = CommandExecutedCriterion(
            description="curled once", tool_name="Bash", command_pattern="curl", min_count=1, max_count=1
        )
        assert score_of(await run(criterion, calls)) == 0.0


class TestNormalizeShell:
    """`normalize_shell`: the wrapper unwrapped and the quotes resolved."""

    def test_unwraps_bash_lc_and_resolves_single_quotes(self) -> None:
        raw = (
            '/bin/bash -lc "uip is resources run list uipath-salesforce-slack '
            "'curated_channels?types=public_channel,private_channel' --output json\""
        )
        assert normalize_shell(raw) == (
            "uip is resources run list uipath-salesforce-slack "
            "curated_channels?types=public_channel,private_channel --output json"
        )

    def test_unwraps_escaped_double_quotes(self) -> None:
        raw = '/bin/bash -lc "uip is resources run list \\"slack\\" \\"curated_channels\\""'
        assert normalize_shell(raw) == "uip is resources run list slack curated_channels"

    def test_bare_command_is_just_requoted(self) -> None:
        assert normalize_shell("uip is resources run list slack 'curated_channels'") == (
            "uip is resources run list slack curated_channels"
        )

    def test_shell_operators_survive_as_tokens(self) -> None:
        raw = "uip maestro flow validate X.flow --output json && uip maestro flow format X.flow"
        assert normalize_shell(raw) == raw

    def test_unbalanced_quotes_return_none(self) -> None:
        assert normalize_shell("echo 'unterminated") is None

    def test_argv_joined_payload_is_not_collapsed_to_first_word(self) -> None:
        """Codex rollout recovery joins argv WITHOUT re-quoting; every token after ``-lc`` stays."""
        raw = "bash -lc uip is resources run list slack curated_channels --output json"
        assert normalize_shell(raw) == "uip is resources run list slack curated_channels --output json"

    def test_argv_joined_short_command(self) -> None:
        assert normalize_shell("bash -c echo hi there") == "echo hi there"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                '/bin/zsh -lc "uip is resources run list slack curated_channels"',
                "uip is resources run list slack curated_channels",
            ),
            ('zsh -lc "echo hi"', "echo hi"),
            ('sh -c "echo hi"', "echo hi"),
            ('dash -c "echo hi"', "echo hi"),
            ('ksh -c "echo hi"', "echo hi"),
            ('bash -ic "echo hi"', "echo hi"),
            ('/usr/bin/bash -lic "echo hi"', "echo hi"),
            ("bash -l -c 'echo hi'", "echo hi"),
        ],
    )
    def test_every_wrapper_form_is_unwrapped(self, raw: str, expected: str) -> None:
        """One case per shell and flag shape the agents emit, so the predicate cannot rot."""
        assert normalize_shell(raw) == expected

    def test_non_shell_arg0_is_not_unwrapped(self) -> None:
        """``git -c <config>`` has a real ``-c`` flag, and ``git`` is not a shell."""
        assert normalize_shell("git -c user.name=x status") == "git -c user.name=x status"

    def test_empty_and_whitespace_input_return_none(self) -> None:
        assert normalize_shell("") is None
        assert normalize_shell("   ") is None

    def test_inner_unbalanced_quotes_return_none(self) -> None:
        assert normalize_shell('bash -lc "echo \'unterminated"') is None

    def test_non_wrapper_positional_returns_verbatim(self) -> None:
        """``bash script.sh -c foo`` runs the file; the later ``-c`` is the script's argument."""
        assert normalize_shell("bash script.sh -c foo") == "bash script.sh -c foo"

    def test_shell_with_flags_but_no_command_flag_is_verbatim(self) -> None:
        assert normalize_shell("bash --norc -i") == "bash --norc -i"

    def test_it_is_memoized(self) -> None:
        """The live-verdict path re-scans the trajectory; a command normalises once."""
        normalize_shell.cache_clear()
        raw = "bash -lc 'echo hello world'"
        assert normalize_shell(raw) == normalize_shell(raw) == "echo hello world"
        assert normalize_shell.cache_info().hits >= 1


class TestShellQuotingNormalization:
    """A pattern matches however the agent quoted the command."""

    PAGE_1 = (
        '/bin/bash -lc "uip is resources run list uipath-salesforce-slack '
        "'curated_channels?types=public_channel,private_channel' --connection-id abc --output json\""
    )
    PAGE_2 = (
        '/bin/bash -lc "uip is resources run list uipath-salesforce-slack '
        "'curated_channels?types=public_channel,private_channel' "
        "--query 'nextPage=eyJwYWdlIjoyfQ' --output json\""
    )
    YAML_PATTERN = r'uip\s+is\s+resources\s+run\s+list\s+\\?"?uipath-salesforce-slack\\?"?\s+\\?"?curated_channels'
    """The task YAML's own pattern: it allows a backslash and a double quote, never a single one."""

    async def test_single_quoted_calls_are_counted_by_the_original_pattern(self) -> None:
        criterion = CommandExecutedCriterion(
            description="paginated curated_channels list ran >1x",
            tool_name="Bash",
            command_pattern=self.YAML_PATTERN,
            min_count=2,
        )
        result = await run(criterion, [bash(self.PAGE_1), bash(self.PAGE_2)])
        assert score_of(result) == 1.0
        assert "2/2" in (result.details or "")

    async def test_escaped_double_quote_form_still_matches(self) -> None:
        raw = (
            '/bin/bash -lc "uip is resources run list \\"uipath-salesforce-slack\\" '
            '\\"curated_channels?types=x\\" --output json"'
        )
        criterion = CommandExecutedCriterion(
            description="curated_channels list ran",
            tool_name="Bash",
            command_pattern=self.YAML_PATTERN,
            min_count=1,
        )
        assert score_of(await run(criterion, [bash(raw)])) == 1.0

    async def test_shell_operator_pattern_still_matches(self) -> None:
        command = "/bin/bash -lc 'uip maestro flow validate X.flow --output json && uip maestro flow format X.flow'"
        criterion = CommandExecutedCriterion(
            description="validate then format",
            tool_name="Bash",
            command_pattern=r"uip\s+maestro\s+flow\s+validate.*&&.*uip\s+maestro\s+flow\s+format",
            min_count=1,
        )
        assert score_of(await run(criterion, [bash(command)])) == 1.0

    async def test_unbalanced_quotes_fall_back_to_raw_without_crashing(self) -> None:
        criterion = CommandExecutedCriterion(
            description="echo ran", tool_name="Bash", command_pattern=r"echo\s+", min_count=1
        )
        assert score_of(await run(criterion, [bash("echo 'unterminated")])) == 1.0

    async def test_argv_joined_command_matches_a_whole_command_pattern(self) -> None:
        command = "bash -lc uip is resources run list uipath-salesforce-slack curated_channels --output json"
        criterion = CommandExecutedCriterion(
            description="listed curated_channels",
            tool_name="Bash",
            command_pattern=r"uip\s+is\s+resources\s+run\s+list\s+\S+\s+curated_channels",
            min_count=1,
        )
        assert score_of(await run(criterion, [bash(command)])) == 1.0

    async def test_argv_joined_is_not_collapsed_into_a_false_anchored_match(self) -> None:
        """Collapsing the payload to its first word would make ``^git$`` match ``git push …``."""
        criterion = CommandExecutedCriterion(
            description="must NOT run bare `git`",
            tool_name="Bash",
            command_pattern=r"^git$",
            min_count=0,
            max_count=0,
        )
        assert score_of(await run(criterion, [bash("bash -lc git push --force origin main")])) == 1.0

    async def test_a_bash_call_without_a_command_is_never_excluded(self) -> None:
        """A ``Bash`` call with no ``command`` has no text, so no exclusion can drop it."""
        calls = [ToolCallSpec(tool="Bash", parameters={"description": "run the pytest suite"})]
        criterion = CommandExecutedCriterion(
            description="counts the bash record",
            tool_name="Bash",
            exclude_pattern=r"description:\s+run",
            min_count=1,
        )
        assert score_of(await run(criterion, calls)) == 1.0

    def test_a_long_single_line_is_searched_in_bounded_windows(self) -> None:
        """A match past the bound on one long line is found, and no haystack exceeds the bound."""
        command = "bash -lc " + ("word " * 600) + "TARGET"
        haystacks = match_haystacks(command, is_shell=True)
        assert all(len(hay) <= CAP for hay in haystacks)
        assert any("TARGET" in hay for hay in haystacks)

    async def test_a_negative_assertion_is_not_dodged_by_quoting(self) -> None:
        criterion = CommandExecutedCriterion(
            description="must NOT use retired `uip or users list`",
            tool_name="Bash",
            command_pattern=r"uip\s+or\s+users\s+list",
            min_count=0,
            max_count=0,
        )
        assert score_of(await run(criterion, [bash("/bin/bash -lc \"'uip' or users list\"")])) == 0.0


def _heredoc_then(tail: str, body_lines: int = 60) -> str:
    body = "\n".join(f"    line_{i} = {'x' * 60}" for i in range(body_lines))
    return f"cat > build.py <<'EOF'\n{body}\nEOF\n{tail}"


class TestSearchWindows:
    """The pattern search covers the whole command, one bounded window at a time."""

    def test_a_short_command_is_a_single_window(self) -> None:
        assert search_windows("uip agent validate .") == ["uip agent validate ."]

    def test_windows_at_the_bound(self) -> None:
        assert search_windows("") == [""]
        assert search_windows("a" * CAP) == ["a" * CAP]
        assert search_windows("a" * (CAP + 1)) == ["a" * CAP, "a" * (WINDOW_OVERLAP + 1)]

    def test_every_window_is_bounded_and_the_first_keeps_the_leading_slice(self) -> None:
        command = _heredoc_then("cd .. && uip agent validate .", body_lines=300)
        windows = search_windows(command)
        assert len(command) > 4 * CAP
        assert windows[0] == command[:CAP]
        assert all(len(window) <= CAP for window in windows)
        assert windows[-1].endswith("cd .. && uip agent validate .")

    def test_later_windows_start_on_a_line(self) -> None:
        command = _heredoc_then("uip agent refresh .")
        for window in search_windows(command)[1:]:
            assert command[command.index(window) - 1] == "\n"

    def test_a_backslash_continuation_stays_in_one_window(self) -> None:
        pad = "x" * (CAP - 40)
        command = f"echo {pad}\ngh pr create \\\n  --title t \\\n  --body b"
        assert any("gh pr create \\\n  --title t \\\n  --body b" in window for window in search_windows(command))

    @pytest.mark.parametrize(
        ("backslashes", "ends_the_line"), [(0, True), (1, False), (2, True), (3, False)], ids=["0", "1", "2", "3"]
    )
    def test_only_an_odd_backslash_run_continues_a_line(self, backslashes: int, ends_the_line: bool) -> None:
        next_line = "b" * 50
        command = "a" * (CAP - 10) + "\\" * backslashes + "\n" + next_line
        assert (search_windows(command)[-1] == next_line) is ends_the_line

    def test_long_line_pieces_overlap(self) -> None:
        line = "a" * (3 * CAP)
        windows = search_windows(line)
        assert windows[1].startswith(line[CAP - WINDOW_OVERLAP : CAP])
        marker = "b" * WINDOW_OVERLAP
        split = line[: CAP - 100] + marker + line[CAP:]
        assert any(marker in window for window in search_windows(split))

    @pytest.mark.parametrize(
        "command",
        [
            _heredoc_then("cd .. && uip agent validate .", body_lines=300),
            "".join(f"{i:06d}" for i in range(2000)),
        ],
        ids=["heredoc", "long-line"],
    )
    def test_the_windows_cover_every_character(self, command: str) -> None:
        covered: set[int] = set()
        start = -1
        for window in search_windows(command):
            start = command.find(window, start + 1)
            assert start >= 0
            covered.update(range(start, start + len(window)))
        assert covered == set(range(len(command)))

    async def test_a_call_that_matches_in_two_windows_counts_once(self) -> None:
        command = "uip agent validate . && " + _heredoc_then("uip agent validate .")
        assert sum("uip agent validate" in window for window in search_windows(command)) == 2
        criterion = CommandExecutedCriterion(
            description="validates the agent once",
            tool_name="Bash",
            command_pattern=r"uip\s+agent\s+validate",
            min_count=1,
            max_count=1,
        )
        assert score_of(await run(criterion, [bash(command)])) == 1.0

    async def test_a_command_after_a_long_heredoc_satisfies_min_count(self) -> None:
        command = _heredoc_then("cd .. && uip agent refresh MyAgent && uip agent validate MyAgent --output json")
        assert command.index("uip agent validate") > CAP
        criterion = CommandExecutedCriterion(
            description="validates the agent",
            tool_name="Bash",
            command_pattern=r"uip\s+agent\s+validate",
            min_count=1,
        )
        assert score_of(await run(criterion, [bash(command)])) == 1.0

    async def test_a_forbidden_command_after_a_long_heredoc_trips_max_count(self) -> None:
        criterion = CommandExecutedCriterion(
            description="must NOT use retired `uip or users list`",
            tool_name="Bash",
            command_pattern=r"uip\s+or\s+users\s+list",
            min_count=0,
            max_count=0,
        )
        assert score_of(await run(criterion, [bash(_heredoc_then("uip or users list"))])) == 0.0

    async def test_non_shell_tool_body_past_the_bound_is_not_searched(self) -> None:
        """A later window of a Write body is file content, not something the agent ran."""
        content = "y" * (2 * CAP) + "\nDo not run `uip or users list`, it is retired.\n"
        write = ToolCallSpec(tool="Write", parameters={"file_path": "/work/NOTES.md", "content": content})
        criterion = CommandExecutedCriterion(
            description="must NOT use retired `uip or users list`",
            tool_name="Write",
            command_pattern=r"uip\s+or\s+users\s+list",
            min_count=0,
            max_count=0,
        )
        assert score_of(await run(criterion, [write])) == 1.0

    def test_a_non_shell_call_has_one_haystack(self) -> None:
        assert match_haystacks("x" * 5000, is_shell=False) == ["x" * CAP]

    async def test_an_exclusion_after_a_long_heredoc_drops_the_command(self) -> None:
        criterion = CommandExecutedCriterion(
            description="real validate, not a dry run",
            tool_name="Bash",
            command_pattern=r"uip\s+agent\s+validate",
            exclude_pattern=r"--dry-run",
            min_count=1,
        )
        assert score_of(await run(criterion, [bash(_heredoc_then("uip agent validate . --dry-run"))])) == 0.0


DEPLOY = r"uip\s+solution\s+deploy"
DEPLOY_COMMAND = "uip solution deploy --name billing"
DEPLOY_FILTERS = r"pattern=/uip\s+solution\s+deploy/, require_success=True"
SHELL_TOOLS = ["Bash", "shell", "ExecutePowershellCommand"]


def deployed(
    *,
    tool_name: str | list[str] | None = None,
    command_pattern: str | None = DEPLOY,
    exclude_pattern: str | None = None,
    min_count: int = 1,
    max_count: int | None = None,
    require_success: bool = True,
) -> CommandExecutedCriterion:
    return CommandExecutedCriterion(
        description="deployed the solution",
        tool_name=tool_name,
        command_pattern=command_pattern,
        exclude_pattern=exclude_pattern,
        min_count=min_count,
        max_count=max_count,
        require_success=require_success,
    )


def call(tool: str, parameters: Mapping[str, object]) -> ToolCallSpec:
    return ToolCallSpec(tool=tool, parameters=dict(parameters))


MENTIONS = {
    "write": call("Write", {"file_path": "NOTES.md", "content": "Next: uip solution deploy"}),
    "grep": call("Grep", {"pattern": "uip solution deploy", "path": "."}),
    "todo": call("TodoWrite", {"todos": [{"content": "Run uip solution deploy", "status": "pending"}]}),
    "other-param": call("ExecutePowershellCommand", {"command": "echo ok", "description": "Run uip solution deploy"}),
    "bash-without-command": call("Bash", {"description": "Run uip solution deploy"}),
}
"""Calls that name `uip solution deploy` without running it."""

MAESTRO_TODO = call("TodoWrite", {"todos": [{"content": "Run uip maestro flow validate", "status": "pending"}]})
SHELL_CALL = {"command": "uip solution deploy", "description": "dry-run first"}

SEARCH_CASES = [
    *[pytest.param(deployed(), [spec], 0.0, "undecided", id=f"mention-{name}") for name, spec in MENTIONS.items()],
    *[
        pytest.param(
            deployed(min_count=0, max_count=0, require_success=False), [spec], 1.0, "undecided", id=f"guard-{name}"
        )
        for name, spec in MENTIONS.items()
    ],
    pytest.param(deployed(), [bash(DEPLOY_COMMAND)], 1.0, "pass", id="bash"),
    pytest.param(deployed(), [bash(["bash", "-lc", DEPLOY_COMMAND])], 1.0, "pass", id="bash-argv-list"),
    pytest.param(
        deployed(), [call("ExecutePowershellCommand", {"command": DEPLOY_COMMAND})], 1.0, "pass", id="unaliased"
    ),
    pytest.param(deployed(), [call("shell", {"command": DEPLOY_COMMAND})], 1.0, "pass", id="shell"),
    pytest.param(
        deployed(), [call("shell", {"command": ["bash", "-lc", DEPLOY_COMMAND]})], 1.0, "pass", id="shell-argv-list"
    ),
    pytest.param(deployed(tool_name="Write"), [MENTIONS["write"]], 1.0, "pass", id="named-write"),
    pytest.param(deployed(command_pattern=r"uip\s+maestro"), [MAESTRO_TODO], 0.0, "undecided", id="todo-unnamed"),
    pytest.param(
        deployed(tool_name="TodoWrite", command_pattern=r"uip\s+maestro"), [MAESTRO_TODO], 1.0, "pass", id="todo-named"
    ),
    *[
        pytest.param(
            deployed(command_pattern=pattern, exclude_pattern=exclude, require_success=False),
            [call("shell", SHELL_CALL)],
            score,
            verdict,
            id=f"exclude-{where}-{label}",
        )
        for pattern, label in [(None, "exclude-only"), (r"uip", "with-pattern")]
        for exclude, where, score, verdict in [
            ("dry-run", "another-param", 1.0, "pass"),
            (r"solution\s+deploy", "the-command", 0.0, "undecided"),
        ]
    ],
    *[
        pytest.param(
            deployed(tool_name=tool if named else None, command_pattern=r"^npm test"),
            [call(tool, {"description": "run tests", "command": "npm test"})],
            1.0,
            "pass",
            id=f"anchored-{tool}-{'named' if named else 'null'}",
        )
        for tool in ["exec_tool", "shell", "ExecutePowershellCommand"]
        for named in [False, True]
    ],
    *[
        pytest.param(
            deployed(tool_name=tool_name), [call(tool, params)], 0.0, "undecided", id=f"{tool}-{label}-{tool_name}"
        )
        for tool, label, params in [
            ("Bash", "missing", {"description": "Run uip solution deploy"}),
            ("Bash", "empty", {"command": "", "description": "Run uip solution deploy"}),
            ("shell", "empty", {"command": "", "description": "Run uip solution deploy"}),
        ]
        for tool_name in [None, tool]
    ],
    *[
        pytest.param(deployed(), [call(tool, {"command": command})], 1.0, "pass", id=f"{tool}-{label}")
        for tool in SHELL_TOOLS
        for command, label in [
            ("bash -lc \"uip 'solution' deploy\"", "quoted"),
            ("echo build\n" * 300 + "uip solution deploy", "after-the-bound"),
        ]
    ],
    pytest.param(deployed(tool_name=["Bash", "Write"]), [MENTIONS["write"]], 1.0, "pass", id="list-named-write"),
    pytest.param(deployed(tool_name=["Bash", "Write"]), [bash(DEPLOY_COMMAND)], 1.0, "pass", id="list-bash"),
    pytest.param(deployed(tool_name=["Bash", "Write"]), [MENTIONS["grep"]], 0.0, "undecided", id="list-unnamed-grep"),
    pytest.param(
        deployed(tool_name=["Bash", "Write"], min_count=0, max_count=0, require_success=False),
        [MENTIONS["todo"]],
        1.0,
        "undecided",
        id="list-guard-unnamed-todo",
    ),
    pytest.param(
        deployed(tool_name=["Bash", "Write"], min_count=0, max_count=0, require_success=False),
        [MENTIONS["write"]],
        0.0,
        "fail",
        id="list-guard-named-write",
    ),
    pytest.param(
        deployed(tool_name=["Bash", "Write"]),
        [MENTIONS["bash-without-command"]],
        0.0,
        "undecided",
        id="list-bash-without-command",
    ),
    pytest.param(
        deployed(tool_name="TodoWrite"), [MENTIONS["write"]], 0.0, "undecided", id="string-names-one-tool-exactly"
    ),
]
"""One row per call shape: the criterion, the calls, the checker's score and the live verdict."""


class TestTheCallShapeChoosesTheText:
    """A shell call is searched on its command; another call only when ``tool_name`` names it."""

    @pytest.mark.parametrize(("criterion", "calls", "score", "verdict"), SEARCH_CASES)
    async def test_the_checker_and_the_live_verdict_agree(
        self, criterion: CommandExecutedCriterion, calls: list[ToolCallSpec], score: float, verdict: Verdict
    ) -> None:
        assert score_of(await run(criterion, calls)) == score
        assert CommandExecutedVerdict(criterion).decide(trajectory_of(calls)) == verdict

    @pytest.mark.parametrize(
        "spec",
        [
            bash("uip solution deploy"),
            call("shell", SHELL_CALL),
            call("shell", {"command": ["bash", "-lc", "uip solution deploy"]}),
            MENTIONS["write"],
            MENTIONS["bash-without-command"],
        ],
    )
    async def test_naming_the_tool_never_drops_a_match(self, spec: ToolCallSpec) -> None:
        unnamed = score_of(await run(deployed(), [spec]))
        assert score_of(await run(deployed(tool_name=spec.tool), [spec])) >= unnamed


class TestTheDetailsNameTheUnsearchedCalls:
    """The whole ``details`` string: the count, the note and the examples."""

    async def test_an_unnamed_tool_is_counted_with_the_hint(self) -> None:
        result = await run(deployed(), [MENTIONS["write"]])
        assert result.details == (
            f"Matched 0/1 required commands (filters: {DEPLOY_FILTERS})\n"
            + "1 call(s) without a command were not searched. Set tool_name to search the params of another tool."
        )

    async def test_a_list_names_each_tool_in_the_filters(self) -> None:
        result = await run(deployed(tool_name=["Bash", "WebFetch"]), [bash("uip solution deploy")])
        assert result.details == (
            f"Matched 1/1 required commands (filters: tool_name=[Bash, WebFetch], {DEPLOY_FILTERS})\n"
            + "Examples: ['uip solution deploy']"
        )

    async def test_a_named_bash_call_without_a_command_has_no_hint(self) -> None:
        result = await run(deployed(tool_name="Bash"), [MENTIONS["bash-without-command"]])
        assert result.details == (
            f"Matched 0/1 required commands (filters: tool_name=Bash, {DEPLOY_FILTERS})\n"
            + "1 call(s) without a command were not searched."
        )

    async def test_no_hint_when_naming_the_tool_cannot_help(self) -> None:
        result = await run(deployed(), [MENTIONS["bash-without-command"]])
        assert result.details == (
            f"Matched 0/1 required commands (filters: {DEPLOY_FILTERS})\n1 call(s) without a command were not searched."
        )

    async def test_the_note_comes_before_the_examples(self) -> None:
        result = await run(deployed(min_count=2), [MENTIONS["write"], MENTIONS["grep"], bash("uip solution deploy")])
        assert result.details == (
            f"Matched 1/2 required commands (filters: {DEPLOY_FILTERS})\n"
            + "2 call(s) without a command were not searched. Set tool_name to search the params of another tool.\n"
            + "Examples: ['uip solution deploy']"
        )

    async def test_a_failed_call_is_filtered_before_it_could_be_unsearched(self) -> None:
        failed_write = ToolCallSpec(tool="Write", parameters={"file_path": "NOTES.md", "content": "x"}, status="error")
        result = await run(deployed(), [failed_write])
        assert result.details == f"Matched 0/1 required commands (filters: {DEPLOY_FILTERS})"

    async def test_a_passing_criterion_has_no_note(self) -> None:
        result = await run(deployed(), [MENTIONS["write"], bash("uip solution deploy")])
        assert result.details == (
            f"Matched 1/1 required commands (filters: {DEPLOY_FILTERS})\nExamples: ['uip solution deploy']"
        )

    async def test_a_met_guard_has_no_note(self) -> None:
        guard = deployed(min_count=0, max_count=0, require_success=False)
        result = await run(guard, [MENTIONS["write"]])
        assert result.details == (
            r"Matched 0 matches (allowed range 0..0) commands (filters: pattern=/uip\s+solution\s+deploy/)"
        )

    async def test_without_a_pattern_a_call_with_no_text_is_counted_and_never_excluded(self) -> None:
        criterion = deployed(command_pattern=None, exclude_pattern="deploy", min_count=2, require_success=False)
        result = await run(criterion, [MENTIONS["write"]])
        assert result.details == (
            "Matched 1/2 required commands (filters: exclude=/deploy/)\n"
            + """Examples: ['Write({"file_path": "NOTES.md", "content": "Next: uip solution deploy"})']"""
        )

    async def test_a_shell_call_under_another_name_is_labelled_by_its_command(self) -> None:
        result = await run(deployed(), [call("shell", {"description": "x" * 100, "command": DEPLOY_COMMAND})])
        assert result.details == (
            f"Matched 1/1 required commands (filters: {DEPLOY_FILTERS})\nExamples: ['{DEPLOY_COMMAND}']"
        )

    async def test_an_argv_list_is_labelled_by_its_call(self) -> None:
        result = await run(deployed(), [call("shell", {"command": ["bash", "-lc", "uip solution deploy"]})])
        assert result.details == (
            f"Matched 1/1 required commands (filters: {DEPLOY_FILTERS})\n"
            + """Examples: ['shell({"command": ["bash", "-lc", "uip solution deploy"]})']"""
        )


FLOW_DEBUG_MENTION = r"uip\s+flow\s+debug"
FLOW_DEBUG_RUN = r"^(\S*/)?uip (maestro )?flow debug\b"


def flow_debug(
    pattern: str, *, match_on: CommandMatchOn = "simple_commands", **bounds: Any
) -> CommandExecutedCriterion:
    return CommandExecutedCriterion(description="flow debug", command_pattern=pattern, match_on=match_on, **bounds)


GUARD = {"min_count": 0, "max_count": 0}


class TestMatchOnSimpleCommands:
    """Each simple command a shell call runs is matched (ADR 0013#match-on-simple-commands)."""

    @pytest.mark.parametrize(
        "command",
        [
            'echo "next step: uip flow debug"',
            "# then uip flow debug",
            "cat > notes.md <<'EOF'\nNext: uip flow debug f.json\nEOF",
            "cat > notes.md <<'EOF'\n" + "filler line\n" * 200 + "uip flow debug f.json\nEOF",
            "cat > NOTES.md <<'EOF'\n## Steps\n1. uip flow debug f.json\nEOF",
        ],
        ids=["echo", "comment", "heredoc", "long-heredoc", "notes-heredoc"],
    )
    async def test_a_mention_trips_a_text_guard_and_not_a_simple_command_guard(self, command: str) -> None:
        text_guard = flow_debug(FLOW_DEBUG_MENTION, match_on="command_text", **GUARD)
        simple_guard = flow_debug(FLOW_DEBUG_RUN, **GUARD)
        assert score_of(await run(text_guard, [bash(command)])) == 0.0
        assert CommandExecutedVerdict(text_guard).decide(trajectory_of([bash(command)])) == "fail"
        assert score_of(await run(simple_guard, [bash(command)])) == 1.0
        assert CommandExecutedVerdict(simple_guard).decide(trajectory_of([bash(command)])) == "undecided"

    @pytest.mark.parametrize(
        "command",
        [
            "# then uip flow debug",
            "cat > notes.md <<'EOF'\nNext: uip flow debug f.json\nEOF",
            "cat > notes.md <<'EOF'\n" + "filler line\n" * 200 + "uip flow debug f.json\nEOF",
        ],
        ids=["comment", "heredoc", "long-heredoc"],
    )
    async def test_a_comment_or_a_heredoc_body_is_no_command_for_an_unanchored_pattern(self, command: str) -> None:
        assert score_of(await run(flow_debug(FLOW_DEBUG_MENTION, **GUARD), [bash(command)])) == 1.0

    @pytest.mark.parametrize(
        "command",
        [
            "cd proj && uip flow debug f.json",
            "timeout 60 uip flow debug f.json",
            "uip flow validate a; uip flow debug a",
        ],
        ids=["after-cd", "after-timeout", "after-semicolon"],
    )
    async def test_an_anchored_pattern_finds_a_run_that_command_text_misses(self, command: str) -> None:
        assert score_of(await run(flow_debug(FLOW_DEBUG_RUN, match_on="command_text"), [bash(command)])) == 0.0
        result = await run(flow_debug(FLOW_DEBUG_RUN), [bash(command)])
        assert score_of(result) == 1.0
        assert "Matched 1/1 required commands" in (result.details or "")

    async def test_the_details_name_the_mode_and_each_simple_command(self) -> None:
        result = await run(
            flow_debug(FLOW_DEBUG_RUN, **GUARD), [bash("cd proj && timeout 60 uip maestro flow debug f")]
        )
        assert result.details == (
            "Matched 1 matches (allowed range 0..0) commands "
            + rf"(filters: pattern=/{FLOW_DEBUG_RUN}/, match_on=simple_commands)"
            + "\nExamples: ['uip maestro flow debug f']"
        )

    async def test_powershell_and_unsplittable_text_fall_back_and_the_details_say_why(self) -> None:
        calls = [
            bash("pwsh -Command 'uip flow debug x'"),
            bash("uip flow debug y", native_name="ExecutePowershellCommand"),
            bash("echo 'oops; uip flow debug z"),
        ]
        result = await run(flow_debug("uip flow debug", min_count=3), calls)
        assert score_of(result) == 1.0
        assert (result.details or "").endswith(
            "\nmatch_on=simple_commands: 3 call(s) matched on raw text "
            + "(2 not POSIX shell, 1 not splittable into simple commands).\n"
            + "Examples: [\"pwsh -Command 'uip flow debug x'\", 'uip flow debug y', \"echo 'oops; uip flow debug z\"]"
        )

    @pytest.mark.parametrize(
        "powershell_call",
        [
            bash("uip flow debug y", native_name="ExecutePowershellCommand"),
            call("ExecutePowershellCommand", {"command": "uip flow debug y"}),
        ],
        ids=["canonicalised-to-bash", "unmapped"],
    )
    async def test_a_powershell_tool_falls_back_by_its_native_or_canonical_name(
        self, powershell_call: ToolCallSpec
    ) -> None:
        result = await run(flow_debug(FLOW_DEBUG_RUN), [powershell_call])
        assert "1 call(s) matched on raw text (1 not POSIX shell)" in (result.details or "")

    @staticmethod
    def _long_pr_body_mentioning(mention: str) -> str:
        body = "## Summary\n" + "Some prose about the change.\n" * 67 + mention + "\n" + "more prose.\n" * 30
        return f'gh pr create --title "x" --body "{body}"'

    async def test_an_anchored_guard_is_not_tripped_by_a_line_deep_in_a_long_argument(self) -> None:
        command = self._long_pr_body_mentioning("uip flow debug f.json is the step to run")
        assert len(command) > CAP
        guard = flow_debug(FLOW_DEBUG_RUN, **GUARD)
        assert score_of(await run(guard, [bash(command)])) == 1.0
        assert CommandExecutedVerdict(guard).decide(trajectory_of([bash(command)])) != "fail"

    async def test_an_unanchored_pattern_still_finds_a_mention_deep_in_a_long_simple_command(self) -> None:
        command = self._long_pr_body_mentioning("uip flow debug f.json is the step to run")
        assert score_of(await run(flow_debug(FLOW_DEBUG_MENTION, **GUARD), [bash(command)])) == 0.0
        assert (
            score_of(await run(flow_debug(FLOW_DEBUG_MENTION, exclude_pattern="step to run"), [bash(command)])) == 0.0
        )

    @pytest.mark.parametrize(
        "command",
        [
            "function f { uip run; }",
            "function f() { uip run; }",
            "coproc uip run",
            "coproc NAME { uip run; }",
            "coproc NAME while uip run; do :; done",
        ],
    )
    async def test_a_command_in_a_function_or_coproc_body_trips_a_guard(self, command: str) -> None:
        assert score_of(await run(flow_debug("^uip", **GUARD), [bash(command)])) == 0.0

    async def test_the_target_of_a_clobber_redirection_is_no_command(self) -> None:
        assert score_of(await run(flow_debug("^out$", **GUARD), [bash("echo x >| out; ls")])) == 1.0

    async def test_a_dollar_env_in_a_heredoc_body_does_not_hide_the_run_after_it(self) -> None:
        command = "cat > s.ps1 <<'EOF'\nWrite-Host $env:FOO\nEOF\nuip flow debug f"
        assert score_of(await run(flow_debug(FLOW_DEBUG_RUN, **GUARD), [bash(command)])) == 0.0

    async def test_exclude_pattern_skips_one_simple_command_not_the_call(self) -> None:
        criterion = flow_debug("^uip a", exclude_pattern="--dry-run", min_count=1, max_count=1)
        assert score_of(await run(criterion, [bash("uip a --dry-run; uip a")])) == 1.0

    async def test_two_matching_simple_commands_in_one_call_count_two(self) -> None:
        calls = [bash("uip solution pack a && uip solution pack b"), bash("echo 'uip solution pack'")]
        result = await run(flow_debug(r"^uip solution pack\b", min_count=2), calls)
        assert score_of(result) == 1.0
        assert "Matched 2/2 required commands" in (result.details or "")
        assert score_of(await run(flow_debug(r"^uip solution pack\b", max_count=1), calls)) == 0.0

    async def test_an_argv_list_is_requoted_and_split(self) -> None:
        argv = call("shell", {"command": ["/bin/zsh", "-lc", "cat <<'EOF'\nuip flow debug\nEOF\nuip flow pack"]})
        assert score_of(await run(flow_debug(FLOW_DEBUG_RUN, **GUARD), [argv])) == 1.0
        assert score_of(await run(flow_debug(r"^uip flow pack$"), [argv])) == 1.0

    async def test_a_named_non_shell_tool_is_searched_on_its_json(self) -> None:
        criterion = flow_debug("uip flow debug", tool_name="Write")
        write = call("Write", {"file_path": "a.sh", "content": "uip flow debug"})
        assert score_of(await run(criterion, [write])) == 1.0

    async def test_a_call_with_nothing_to_split_takes_the_command_text_path(self) -> None:
        mixed_argv = call("shell", {"command": ["uip", 1, "flow debug"]})
        result = await run(flow_debug("flow debug", min_count=2), [mixed_argv, MENTIONS["bash-without-command"]])
        assert result.details == (
            "Matched 1/2 required commands (filters: pattern=/flow debug/, match_on=simple_commands)\n"
            + "1 call(s) without a command were not searched.\n"
            + """Examples: ['shell({"command": ["uip", 1, "flow debug"]})']"""
        )

    async def test_require_success_filters_the_call_before_the_split(self) -> None:
        criterion = flow_debug(FLOW_DEBUG_RUN, require_success=True)
        assert score_of(await run(criterion, [bash("uip flow debug f", status="error")])) == 0.0

    @pytest.mark.parametrize("shell", ["bash", "yash", "fish", "/usr/bin/zsh"])
    @pytest.mark.parametrize("match_on", ["command_text", "simple_commands"])
    async def test_a_dash_c_wrapper_unwraps_in_both_modes(self, shell: str, match_on: CommandMatchOn) -> None:
        command = f"{shell} -c 'uip flow debug x'"
        assert score_of(await run(flow_debug(FLOW_DEBUG_RUN, match_on=match_on), [bash(command)])) == 1.0


class TestCommandsEfficiency:
    """`commands_efficiency`."""

    @staticmethod
    async def efficiency(expected: int, calls: Sequence[ToolCallSpec] | None) -> CriterionResult:
        criterion = CommandsEfficiencyCriterion(description="efficiency", expected_commands=expected)
        return await graded(CommandsEfficiency(), criterion, trajectory_of(calls) if calls is not None else None)

    async def test_under_budget_scores_one(self) -> None:
        result = await self.efficiency(5, [bash("ls") for _ in range(3)])
        assert score_of(result) == 1.0
        assert "at or under budget" in (result.details or "")

    async def test_at_budget_scores_one(self) -> None:
        assert score_of(await self.efficiency(3, [bash("ls") for _ in range(3)])) == 1.0

    async def test_over_budget_scores_the_ratio(self) -> None:
        result = await self.efficiency(5, [bash("ls") for _ in range(10)])
        assert score_of(result) == 0.5
        assert "over budget by 5 commands" in (result.details or "")

    async def test_no_commands_scores_zero_and_says_why(self) -> None:
        result = await self.efficiency(5, [])
        assert score_of(result) == 0.0
        assert result.details == "No commands recorded (agent may not have run)"

    async def test_no_trajectory_fails_with_an_unmeasured_score(self) -> None:
        result = await self.efficiency(5, None)
        assert (result.score, result.passed, result.status) == (Unmeasured(), False, "error")
        assert result.error == NO_TRAJECTORY

    async def test_the_details_name_both_numbers(self) -> None:
        result = await self.efficiency(4, [bash("ls") for _ in range(8)])
        assert (result.details or "").startswith("Commands: 8, expected: 4, efficiency: 0.500")

    async def test_a_sub_agents_calls_count_against_the_budget(self) -> None:
        calls = [bash("ls"), bash("ls", thread_id="sub-1"), bash("ls", thread_id="sub-1")]
        assert score_of(await self.efficiency(3, calls)) == 1.0
        assert score_of(await self.efficiency(1, calls)) < 1.0


class TestSkillTriggered:
    """`skill_triggered`. None of these cases is a `live_verdict` case."""

    @staticmethod
    def criterion(*, skill_name: str = "alpha", expected_skill: str = "alpha") -> SkillTriggeredCriterion:
        return SkillTriggeredCriterion(description="activation", skill_name=skill_name, expected_skill=expected_skill)

    @staticmethod
    async def observe(criterion: SkillTriggeredCriterion, trajectory: Trajectory | None) -> CriterionResult:
        return await graded(SkillTriggered(), criterion, trajectory)

    @staticmethod
    def labels(result: CriterionResult) -> tuple[str, str]:
        assert isinstance(result.detail, ClassificationDetail)
        return result.detail.observed_label, result.detail.expected_label

    async def test_an_explicit_skill_tool_call_engages_it(self) -> None:
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "alpha"})]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 1.0
        assert self.labels(result) == ("yes", "yes")

    async def test_a_namespaced_skill_name_is_stripped(self) -> None:
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "plugin:alpha"})]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_reading_the_skill_off_disk_engages_it_too(self) -> None:
        """An agent with no ``Skill`` tool engages a skill by reading its files."""
        calls = [bash("cat /work/skills/alpha/SKILL.md")]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_a_read_through_the_docker_skill_tree_engages_it(self) -> None:
        """Codex under docker reads a linked skill by its resolved path in the tree (arch#codex)."""
        calls = [bash("cat /opt/coder-eval/skills/9dddbd096cfd5336/skills/alpha/SKILL.md")]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_a_windows_separator_is_read_the_same_way(self) -> None:
        calls = [ToolCallSpec(tool="Read", parameters={"file_path": r"C:\\work\\skills\\alpha\\SKILL.md"})]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_a_nested_skills_segment_still_matches(self) -> None:
        calls = [bash("cat /work/skills/skills/alpha/SKILL.md")]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_no_engagement_on_a_positive_row_scores_zero(self) -> None:
        result = await self.observe(self.criterion(), trajectory_of([bash("ls")]))
        assert score_of(result) == 0.0
        assert self.labels(result) == ("no", "yes")

    async def test_a_distractor_that_never_fires_scores_one(self) -> None:
        criterion = self.criterion(skill_name="beta", expected_skill="alpha")
        result = await self.observe(criterion, trajectory_of([bash("ls")]))
        assert score_of(result) == 1.0
        assert self.labels(result) == ("no", "no")

    async def test_a_distractor_that_fires_scores_zero(self) -> None:
        criterion = self.criterion(skill_name="beta", expected_skill="alpha")
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "beta"})]
        result = await self.observe(criterion, trajectory_of(calls))
        assert score_of(result) == 0.0
        assert self.labels(result) == ("yes", "no")

    async def test_a_negative_row_expects_no_skill_at_all(self) -> None:
        criterion = self.criterion(skill_name="alpha", expected_skill="")
        assert score_of(await self.observe(criterion, trajectory_of([bash("ls")]))) == 1.0

    async def test_any_engagement_credits_a_later_right_skill(self) -> None:
        """Reading the wrong ``SKILL.md`` first is exploration, not commitment."""
        calls = [bash("cat skills/beta/SKILL.md"), bash("cat skills/alpha/SKILL.md")]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_any_engagement_penalises_an_off_target_skill_on_its_own_criterion(self) -> None:
        calls = [bash("cat skills/alpha/SKILL.md"), bash("cat skills/beta/SKILL.md")]
        distractor = self.criterion(skill_name="beta", expected_skill="alpha")
        assert score_of(await self.observe(distractor, trajectory_of(calls))) == 0.0

    async def test_the_details_name_both_labels_and_the_skill(self) -> None:
        result = await self.observe(self.criterion(), trajectory_of([bash("ls")]))
        assert result.details == "observed='no', expected='yes' (skill_name='alpha')"

    async def test_no_trajectory_fails_with_an_unmeasured_score(self) -> None:
        result = await self.observe(self.criterion(), None)
        assert (result.score, result.passed, result.status) == (Unmeasured(), False, "error")
        assert result.error == NO_TRAJECTORY

    async def test_a_sub_agents_engagement_still_counts(self) -> None:
        """As for the command matchers: a skill a sub-agent read was still engaged by the run."""
        calls = [bash("cat skills/alpha/SKILL.md", thread_id="sub-1")]
        assert score_of(await self.observe(self.criterion(), trajectory_of(calls))) == 1.0

    async def test_a_skill_the_run_never_offered_is_a_misuse(self) -> None:
        trajectory = trajectory_of([bash("ls")])
        listed = trajectory.model_copy(update={"extra": _with_skills(trajectory, applied=["beta", "gamma"])})
        with pytest.raises(CheckerMisuseError, match="offered only"):
            await self.observe(self.criterion(), listed)

    async def test_the_plans_offer_gates_when_the_harness_listed_nothing_back(self) -> None:
        trajectory = trajectory_of([bash("ls")])
        requested = trajectory.model_copy(update={"extra": _with_skills(trajectory, requested=["beta"])})
        with pytest.raises(CheckerMisuseError, match="offered only"):
            await self.observe(self.criterion(), requested)

    async def test_an_empty_listing_is_an_answer_and_gates(self) -> None:
        """``[]`` means the harness listed nothing; ``None`` means nobody read it back."""
        trajectory = trajectory_of([bash("ls")])
        empty = trajectory.model_copy(update={"extra": _with_skills(trajectory, applied=[])})
        with pytest.raises(CheckerMisuseError, match="offered only"):
            await self.observe(self.criterion(), empty)

    async def test_an_offer_that_names_the_skill_does_not_gate(self) -> None:
        trajectory = trajectory_of([bash("cat skills/alpha/SKILL.md")])
        listed = trajectory.model_copy(update={"extra": _with_skills(trajectory, applied=["alpha"])})
        assert score_of(await self.observe(self.criterion(), listed)) == 1.0

    async def test_a_listing_prefixed_by_its_plugin_names_the_skill(self) -> None:
        """Claude Code lists a plugin's skill as ``<plugin>:<skill>``; the skill is the part after the colon."""
        trajectory = trajectory_of([bash("cat skills/alpha/SKILL.md")])
        listed = trajectory.model_copy(update={"extra": _with_skills(trajectory, applied=["probe_plugin:alpha"])})
        assert score_of(await self.observe(self.criterion(), listed)) == 1.0

    async def test_nothing_read_back_gates_nothing(self) -> None:
        assert score_of(await self.observe(self.criterion(), trajectory_of([bash("ls")]))) == 0.0

    @pytest.mark.parametrize("status", ["permission_denied"])
    async def test_a_refused_skill_call_does_not_engage(self, status: ObservationStatus) -> None:
        """A refused ``Skill`` call loaded no body."""
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "alpha"}, status=status)]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 0.0
        assert self.labels(result) == ("no", "yes")

    @pytest.mark.parametrize("status", ["unknown", None, "success", "error"])
    async def test_a_skill_call_that_was_not_refused_engages(self, status: ObservationStatus | None) -> None:
        calls = [ToolCallSpec(tool="Skill", parameters={"skill": "alpha"}, status=status)]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 1.0
        assert self.labels(result) == ("yes", "yes")

    @pytest.mark.parametrize("status", ["permission_denied"])
    async def test_a_refused_skill_read_does_not_engage(self, status: ObservationStatus) -> None:
        calls = [bash("cat .agents/skills/alpha/SKILL.md", status=status)]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 0.0
        assert self.labels(result) == ("no", "yes")

    @pytest.mark.parametrize("status", ["unknown", None, "success", "error"])
    async def test_a_skill_read_that_was_not_refused_engages(self, status: ObservationStatus | None) -> None:
        calls = [bash("cat .agents/skills/alpha/SKILL.md", status=status)]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 1.0
        assert self.labels(result) == ("yes", "yes")

    async def test_a_shell_read_that_then_exits_non_zero_engages(self) -> None:
        """The rule reads the call's status, not what the call did: the file was read, the call failed."""
        calls = [bash("cat .agents/skills/alpha/SKILL.md && false", status="error")]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert score_of(result) == 1.0
        assert self.labels(result) == ("yes", "yes")

    async def test_a_refused_call_then_a_successful_one_engages(self) -> None:
        calls = [
            ToolCallSpec(tool="Skill", parameters={"skill": "alpha"}, status="permission_denied"),
            ToolCallSpec(tool="Skill", parameters={"skill": "alpha"}),
        ]
        result = await self.observe(self.criterion(), trajectory_of(calls))
        assert self.labels(result) == ("yes", "yes")

    def test_a_refused_call_engages_nothing(self) -> None:
        calls = [bash("cat skills/alpha/SKILL.md skills/beta/SKILL.md", status="permission_denied")]
        (view,) = tool_calls(trajectory_of(calls))
        assert engaged_skill_names(view) == set()

    def test_an_error_call_that_reads_two_skills_engages_both(self) -> None:
        (view,) = tool_calls(trajectory_of([bash("cat skills/alpha/SKILL.md skills/beta/SKILL.md", status="error")]))
        assert engaged_skill_names(view) == {"alpha", "beta"}


class TestSkillTriggeredGoldenCorpus:
    """A regression lock on the any-engagement policy: a change breaks these on purpose.

    A call engages unless it was refused (``permission_denied``).

    Any move away from
    any-engagement forces an explicit acknowledgement here and a re-score of historical
    activation precision/recall before it can merge.
    """

    @pytest.mark.parametrize(
        ("case", "expected_skill", "skill_name", "calls", "observed", "score"),
        [
            ("single-target-recall", "uipath-admin", "uipath-admin", [_skill("uipath-admin")], "yes", 1.0),
            (
                "target-first-then-competitor-recall",
                "uipath-admin",
                "uipath-admin",
                [_skill("uipath-admin"), _skill("uipath-platform")],
                "yes",
                1.0,
            ),
            (
                "target-first-then-competitor-precision",
                "uipath-admin",
                "uipath-platform",
                [_skill("uipath-admin"), _skill("uipath-platform")],
                "yes",
                0.0,
            ),
            (
                "wrong-first-then-target-recall",
                "uipath-admin",
                "uipath-admin",
                [_skill("uipath-platform"), _skill("uipath-admin")],
                "yes",
                1.0,
            ),
            ("negative-target-engaged-false-positive", "", "uipath-admin", [_skill("uipath-admin")], "yes", 0.0),
            (
                "negative-no-engagement-true-negative",
                "",
                "uipath-admin",
                [ToolCallSpec(tool="Read", parameters={"file_path": "notes.txt"})],
                "no",
                1.0,
            ),
            (
                "file-read-target-recall",
                "uipath-admin",
                "uipath-admin",
                [ToolCallSpec(tool="Read", parameters={"file_path": "skills/uipath-admin/SKILL.md"})],
                "yes",
                1.0,
            ),
        ],
    )
    async def test_golden_corpus_scores_are_pinned(
        self,
        case: str,
        expected_skill: str,
        skill_name: str,
        calls: list[ToolCallSpec],
        observed: str,
        score: float,
    ) -> None:
        criterion = SkillTriggeredCriterion(description=case, skill_name=skill_name, expected_skill=expected_skill)
        result = await graded(SkillTriggered(), criterion, trajectory_of(calls))
        assert isinstance(result.detail, ClassificationDetail)
        assert result.detail.observed_label == observed, case
        assert score_of(result) == score, case


class TestSkillTriggeredWithoutASkillTool:
    """Engagement by reading the files, for a harness with no Skill tool."""

    @staticmethod
    def sed(path: str) -> ToolCallSpec:
        return bash(f"/bin/zsh -lc \"sed -n '1,220p' {path}\"")

    @staticmethod
    async def observe(calls: list[ToolCallSpec], *, expected_skill: str = "uipath-agents") -> tuple[str, float]:
        criterion = SkillTriggeredCriterion(
            description="agents", skill_name="uipath-agents", expected_skill=expected_skill
        )
        result = await SkillTriggered().check(criterion, Evidence(workspace=None, trajectory=trajectory_of(calls)))  # type: ignore[arg-type]
        assert isinstance(result.detail, ClassificationDetail)
        return result.detail.observed_label, score_of(result)

    async def test_reading_the_skill_md_off_the_repo_path_engages_it(self) -> None:
        assert await self.observe([self.sed("/Users/x/uipath/skills/skills/uipath-agents/SKILL.md")]) == ("yes", 1.0)

    async def test_reading_a_skill_reference_file_engages_it(self) -> None:
        calls = [self.sed("/Users/x/uipath/skills/skills/uipath-agents/references/context-grounding.md")]
        assert await self.observe(calls) == ("yes", 1.0)

    async def test_reading_through_the_agents_symlink_engages_it(self) -> None:
        assert await self.observe([self.sed(".agents/skills/uipath-agents/SKILL.md")]) == ("yes", 1.0)

    async def test_a_windows_path_engages_it(self) -> None:
        assert await self.observe([self.sed(r"C:\sandbox\.agents\skills\uipath-agents\SKILL.md")]) == ("yes", 1.0)

    async def test_a_json_escaped_windows_path_engages_it(self) -> None:
        assert await self.observe([self.sed(r"C:\\sandbox\\.agents\\skills\\uipath-agents\\SKILL.md")]) == ("yes", 1.0)

    async def test_reading_another_skill_does_not_count(self) -> None:
        calls = [self.sed("/Users/x/uipath/skills/skills/uipath-rpa/SKILL.md")]
        assert await self.observe(calls, expected_skill="") == ("no", 1.0)

    async def test_a_prefix_collision_is_guarded_by_the_trailing_separator(self) -> None:
        """Reading ``uipath-agents-extra`` must not read as ``uipath-agents``."""
        calls = [self.sed("/Users/x/uipath/skills/skills/uipath-agents-extra/SKILL.md")]
        assert await self.observe(calls) == ("no", 0.0)

    async def test_listing_the_skills_directory_names_no_skill(self) -> None:
        assert await self.observe([bash("ls .agents/skills/")], expected_skill="") == ("no", 1.0)

    async def test_a_read_tool_with_a_skill_path_counts(self) -> None:
        calls = [ToolCallSpec(tool="Read", parameters={"file_path": "/x/skills/uipath-agents/SKILL.md"})]
        assert await self.observe(calls) == ("yes", 1.0)

    async def test_only_the_canonical_skill_parameter_is_read(self) -> None:
        """The criterion knows ONE key; a harness whose tool spells it differently renames at its boundary."""
        calls = [ToolCallSpec(tool="Skill", parameters={"name": "uipath-agents"})]
        assert await self.observe(calls, expected_skill="") == ("no", 1.0)


def _with_skills(
    trajectory: Trajectory, *, applied: list[str] | None = None, requested: list[str] | None = None
) -> dict[str, Any]:
    """The trajectory's extension with the skills a run offered, for the gate cases."""
    from coder_eval.schema.records.extension import TrajectoryExtension, extension_of, with_extension

    extension = extension_of(trajectory.extra, TrajectoryExtension)
    assert extension is not None
    updated = extension.model_copy(
        update={"applied": Applied(skills_listed=applied), "requested": Requested(skills_offered=requested)}
    )
    return with_extension(None, updated) or {}


class TestNoTrajectoryIsUnrunnable:
    """`ev.require_trajectory()` in place of three gates: the result is the one each gate returned."""

    @pytest.mark.parametrize(
        ("checker", "criterion"),
        [
            (CommandExecuted(), CommandExecutedCriterion(description="ran", command_pattern="ls")),
            (CommandsEfficiency(), CommandsEfficiencyCriterion(description="efficiency", expected_commands=3)),
            (SkillTriggered(), SkillTriggeredCriterion(description="skill", skill_name="s", expected_skill="s")),
        ],
        ids=["command_executed", "commands_efficiency", "skill_triggered"],
    )
    async def test_the_whole_result_is_the_unrunnable_one(
        self, checker: AnyChecker, criterion: BaseSuccessCriterion
    ) -> None:
        result = await graded(checker, criterion, None)
        assert result.model_copy(update={"duration_ms": None}) == unrunnable(criterion, NO_TRAJECTORY)


@pytest.mark.parametrize("status", [*get_args(ObservationStatus), None])
def test_every_status_but_permission_denied_engages_a_skill(status: ObservationStatus | None) -> None:
    """A new ``ObservationStatus`` engages, unless the rule and its prose name it beside ``permission_denied``."""
    (view,) = tool_calls(trajectory_of([ToolCallSpec(tool="Skill", parameters={"skill": "alpha"}, status=status)]))
    assert engaged_skill_names(view) == (set() if status == "permission_denied" else {"alpha"})


def test_a_new_observation_status_needs_an_engagement_decision() -> None:
    """A new status engages a skill by default: decide whether it does, then name it here
    (ADR 0013#skill-engagement-unless-refused)."""
    assert set(get_args(ObservationStatus)) == {"success", "error", "permission_denied", "unknown"}


ENGAGEMENT_RULE_STATEMENTS = {
    "docs/adr/0013-criteria-and-judges.md": 'id="skill-engagement-unless-refused"',
    "docs/TASK_DEFINITION_GUIDE.md": "The rule reads the call's result status",
    "docs/agents/HARNESS_PARITY.md": "unless the call was refused",
    "CHANGELOG.md": "engage a `skill_triggered` skill",
}


@pytest.mark.parametrize("path", sorted(ENGAGEMENT_RULE_STATEMENTS))
def test_each_statement_of_the_engagement_rule_names_permission_denied(path: str) -> None:
    text = changelog_0200() if path == "CHANGELOG.md" else (REPO / path).read_text(encoding="utf-8")
    [paragraph] = [block for block in text.split("\n\n") if ENGAGEMENT_RULE_STATEMENTS[path] in block]
    assert "`permission_denied`" in paragraph
    assert "`error` or `permission_denied`" not in " ".join(paragraph.split()), "an `error` call engages"

"""The shell splitter of `match_on: simple_commands` (ADR 0013#match-on-simple-commands)."""

from __future__ import annotations

import gc
import time
from pathlib import Path

import pytest

from coder_eval.grading.shell_commands import (
    _MARK,
    _PROTECTED,
    NOT_POSIX,
    SUBST,
    ShellSplitError,
    simple_command_texts,
    simple_commands,
)


GUIDE = Path(__file__).resolve().parents[3] / "docs" / "TASK_DEFINITION_GUIDE.md"


def _texts(text: str) -> set[str]:
    return {" ".join(argv) for argv in simple_commands(text)}


class TestHeredocs:
    def test_quoted_delimiter_drops_the_whole_body(self) -> None:
        assert _texts("cat > a.md <<'EOF'\nuip flow debug $(uip x)\nEOF\nuip flow pack") == {"cat", "uip flow pack"}

    def test_double_quoted_and_escaped_delimiters_are_quoted(self) -> None:
        assert _texts('cat <<"EOF"\nuip a\nEOF') == {"cat"}
        assert _texts("cat <<\\EOF\nuip a\nEOF") == {"cat"}

    def test_unquoted_body_keeps_only_substitutions(self) -> None:
        text = "cat > a.md <<EOF\nrun uip flow debug\nid: $(uip flow validate x) `uip y`\nEOF"
        assert _texts(text) == {"cat", "uip flow validate x", "uip y"}

    def test_dash_heredoc_strips_tabs_before_the_delimiter(self) -> None:
        assert _texts("cat <<-EOF\n\tuip a\n\tEOF\nuip b") == {"cat", "uip b"}

    def test_heredoc_fed_to_a_shell_is_a_script(self) -> None:
        assert _texts("bash -s <<'EOF'\nuip flow debug y\nEOF") == {"bash -s", "uip flow debug y"}
        assert _texts("sh <<EOF\nuip a && uip b\nEOF") == {"sh", "uip a", "uip b"}

    def test_heredoc_fed_to_a_shell_behind_a_prefix_is_a_script(self) -> None:
        assert _texts("X=1 bash <<'EOF'\nuip flow debug\nEOF") == {"X=1 bash", "uip flow debug"}
        assert _texts("env -u Y sh -s <<EOF\nuip a\nEOF") == {"env -u Y sh -s", "uip a"}

    def test_heredoc_fed_to_a_dash_c_shell_is_stdin(self) -> None:
        assert _texts("bash -c 'uip x' <<'EOF'\nuip a\nEOF") == {"uip x"}
        assert _texts("X=1 bash -c 'uip x' <<'EOF'\nuip a\nEOF") == {f"X=1 bash -c {SUBST}", "uip x"}

    def test_stdin_piped_into_a_shell_is_not_parsed(self) -> None:
        assert _texts("cat <<'EOF' | bash\nuip a\nEOF") == {"cat", "bash"}
        assert _texts("echo 'uip a' | sh") == {"echo uip a", "sh"}

    def test_a_literal_heredoc_mark_is_a_word(self) -> None:
        assert _texts("grep -rn __HEREDOC_0__ src/") == {"grep -rn __HEREDOC_0__ src/"}
        assert _texts("cat <<EOF\nhi\nEOF\necho __HEREDOC_0__") == {"cat", "echo __HEREDOC_0__"}

    def test_heredoc_fed_to_python_is_dropped(self) -> None:
        assert _texts("python3 - <<'PY'\nimport os; os.system('uip flow debug')\nPY") == {"python3 -"}

    def test_two_heredocs_on_one_line(self) -> None:
        assert _texts("cat <<A <<'B'\nuip a\nA\nuip b\nB\nuip c") == {"cat", "uip c"}

    def test_here_string_is_a_redirection(self) -> None:
        assert _texts('cat <<<"$x" | uip w') == {"cat", "uip w"}


class TestSubstitutions:
    def test_nested_substitutions_are_commands(self) -> None:
        assert _texts("x=$(uip a $(uip b)) && echo `uip c`") == {
            f"x={SUBST}",
            f"echo {SUBST}",
            f"uip a {SUBST}",
            "uip b",
            "uip c",
        }

    def test_process_substitution(self) -> None:
        assert _texts("diff <(uip a) <(uip b) >/dev/null") == {f"diff {SUBST} {SUBST}", "uip a", "uip b"}

    def test_substitution_inside_double_quotes(self) -> None:
        assert _texts('echo "id=$(uip a)"') == {f"echo id={SUBST}", "uip a"}

    def test_arithmetic_is_not_a_command(self) -> None:
        assert _texts("echo $((1 + 2))") == {"echo $((1 + 2))"}

    def test_single_quotes_do_not_expand(self) -> None:
        assert _texts("echo '$(uip a)'") == {"echo $(uip a)"}

    def test_shell_dash_c_string_is_parsed(self) -> None:
        assert _texts('bash -lc "cd /x && uip flow debug \\"a b\\""') == {"cd /x", "uip flow debug a b"}
        assert _texts("sh -c 'uip a; uip b'") == {"uip a", "uip b"}

    def test_argv_joined_dash_c_form(self) -> None:
        assert _texts("bash -lc uip flow debug x") == {"uip flow debug x"}

    def test_eval_is_parsed(self) -> None:
        assert _texts("eval 'uip a; uip b'") == {"uip a", "uip b"}


class TestEscapesAndStrayBackticks:
    @pytest.mark.parametrize(
        ("text", "commands"),
        [
            ("echo $(printf ')'; uip x)", (f"echo {SUBST}", "printf )", "uip x")),
            ("echo `a \\` b`", (f"echo {SUBST}", "a ` b")),
            ("x $(a \\) b)", (f"x {SUBST}", "a ) b")),
            ("cat <<EOF\n\\`uip x\\` $(uip y)\nEOF", ("uip y", "cat")),
            ("cat <<EOF\n$(uip y) use `uip\nEOF", ("uip y", "cat")),
        ],
        ids=["quoted-paren", "escaped-backtick", "escaped-paren", "escaped-heredoc-backtick", "stray-backtick"],
    )
    def test_an_escape_or_a_stray_backtick_splits_where_the_shell_does(
        self, text: str, commands: tuple[str, ...]
    ) -> None:
        assert simple_command_texts(text) == commands


class TestWrappers:
    @pytest.mark.parametrize(
        "text",
        [
            "bash -o pipefail -c 'uip flow debug f'",
            "bash -eo pipefail -c 'uip flow debug f'",
            "bash +o history -c 'uip flow debug f'",
            "bash -O extglob -c 'uip flow debug f'",
            "bash --rcfile x.rc -c 'uip flow debug f'",
            "bash --init-file x.rc -lc 'uip flow debug f'",
            "set -e; bash --norc -o errexit -c 'uip flow debug f'",
            "bash -c -o pipefail 'uip flow debug f'",
            "bash -c -e 'uip flow debug f'",
            "bash -co pipefail 'uip flow debug f'",
            "bash -c -- 'uip flow debug f'",
            "cd p; sh -c -e 'uip flow debug f' _ {}",
        ],
    )
    def test_a_shell_option_with_an_argument_does_not_hide_its_script(self, text: str) -> None:
        assert "uip flow debug f" in _texts(text)

    @pytest.mark.parametrize(
        "text",
        [
            "env -S 'uip flow debug f'",
            "env --split-string 'uip flow debug f'",
            "env -S'uip flow debug f'",
            "env -S 'uip flow' debug f",
            "env -S 'uip' flow debug f",
        ],
    )
    def test_an_env_split_string_is_a_command(self, text: str) -> None:
        assert "uip flow debug f" in _texts(text)

    def test_a_shell_script_file_after_an_option_argument_is_not_a_script(self) -> None:
        assert _texts("bash -o pipefail run.sh -c x") == {"bash -o pipefail run.sh -c x"}

    def test_wrappers_with_flags_are_stripped(self) -> None:
        text = "timeout -s KILL 60 sudo -u me nohup nice -n 5 stdbuf -oL uip flow debug a"
        assert _texts(text) == {"uip flow debug a"}

    def test_exec_command_time_builtin(self) -> None:
        assert _texts("exec uip a; command uip b; time -p uip c; builtin echo d") == {
            "uip a",
            "uip b",
            "uip c",
            "echo d",
        }

    def test_xargs_with_flags(self) -> None:
        assert _texts("ls | xargs -I{} -n1 -P 4 uip y {}") == {"ls", "uip y {}"}

    def test_find_exec_is_its_own_command(self) -> None:
        assert _texts(r"find . -name x -exec timeout 5 uip flow debug {} \; -print") == {
            "find . -name x -print",
            "uip flow debug {}",
        }
        assert _texts("find . -exec rm {} + ; find . -execdir uip a ';'") == {"find .", "rm {}", "uip a"}

    def test_find_exec_shell_script_is_parsed(self) -> None:
        assert _texts("find . -name '*.flow' -exec sh -c 'uip flow validate \"$1\"' _ {} \\;") == {
            "find . -name *.flow",
            "uip flow validate $1",
        }

    def test_assignment_before_a_shell_keeps_the_assignment_and_parses_the_script(self) -> None:
        assert _texts("X=1 env -u Y bash -lc 'uip a && uip b'") == {f"X=1 env -u Y bash -lc {SUBST}", "uip a", "uip b"}

    def test_assignment_before_find_exec(self) -> None:
        assert _texts("X=1 find . -exec uip a {} +") == {"X=1 find .", "uip a {}"}

    def test_a_find_exec_inside_a_find_exec_is_a_command(self) -> None:
        assert _texts("find . -exec find . -exec uip flow debug {} ;") == {"find .", "uip flow debug {}"}

    def test_assignments_and_env_stay_visible(self) -> None:
        assert _texts("env -u UIPATH_STUDIO_PID uip rpa build; X=1 Y=2 uip x") == {
            "env -u UIPATH_STUDIO_PID uip rpa build",
            "X=1 Y=2 uip x",
        }

    def test_stripping_stops_at_an_assignment(self) -> None:
        assert _texts("timeout 5 X=1 uip a") == {"X=1 uip a"}


class TestSplitting:
    def test_operators_split(self) -> None:
        assert _texts("uip a; uip b && uip c || uip d | uip e & uip f\nuip g |& uip h") == {
            f"uip {c}" for c in "abcdefgh"
        }

    def test_subshell_and_group(self) -> None:
        assert _texts("(cd x && uip a) ; { uip b; }") == {"cd x", "uip a", "uip b"}

    def test_keywords_are_not_commands(self) -> None:
        assert _texts("if [ -f x ]; then uip z; elif true; then :; else uip y; fi") == {
            "[ -f x ]",
            "uip z",
            "true",
            ":",
            "uip y",
        }
        assert _texts("while ! uip ping; do sleep 1; done") == {"uip ping", "sleep 1"}

    def test_loop_header_is_not_a_command_and_variables_are_not_expanded(self) -> None:
        assert _texts("for t in 'flow debug' b; do uip $t; done") == {"uip $t"}

    def test_redirections_are_dropped(self) -> None:
        assert _texts("uip a > out.txt 2>&1; uip b 2>/dev/null >>log &> all") == {"uip a", "uip b"}

    @pytest.mark.parametrize(
        ("text", "argvs"),
        [
            ("echo x >| out; ls", [["echo", "x"], ["ls"]]),
            ("echo x >|out; ls", [["echo", "x"], ["ls"]]),
            ("echo x 1>| out", [["echo", "x"]]),
            ("cat <&3", [["cat"]]),
            ("cat 0<& 3", [["cat"]]),
            ("exec 3<&-", []),
            ("function f { uip run; }", [["uip", "run"]]),
            ("function f() { uip run; }", [["uip", "run"]]),
            ("coproc uip run", [["uip", "run"]]),
            ("coproc uip", [["uip"]]),
            ("coproc NAME { uip run; }", [["uip", "run"]]),
            ("coproc NAME ( uip run )", [["NAME"], ["uip", "run"]]),
            ("coproc NAME while uip run; do :; done", [["uip", "run"], [":"]]),
            ("coproc NAME until uip run; do :; done", [["uip", "run"], [":"]]),
            ("coproc NAME if uip run; then :; fi", [["uip", "run"], [":"]]),
            ("coproc NAME for x in a; do uip run; done", [["uip", "run"]]),
            ("coproc NAME [[ -n x ]]", [["[[", "-n", "x", "]]"]]),
            ("f() { uip run; }", [["f"], ["uip", "run"]]),
        ],
    )
    def test_a_clobber_or_a_dup_redirection_and_a_function_or_coproc_header_are_not_commands(
        self, text: str, argvs: list[list[str]]
    ) -> None:
        assert simple_commands(text) == argvs

    def test_backslash_continuation(self) -> None:
        assert _texts("uip flow \\\n  debug x") == {"uip flow debug x"}


class TestQuotingAndComments:
    def test_quotes_are_resolved(self) -> None:
        assert _texts("uip 'flow' \"debug\" a\\ b") == {"uip flow debug a b"}

    def test_quoted_operators_are_words(self) -> None:
        assert _texts("echo ';' 'a|b' \"x && y\" a\\;b; uip z") == {"echo ; a|b x && y a;b", "uip z"}

    def test_quoted_redirection_characters_are_words(self) -> None:
        assert _texts("grep '>' file.txt; uip a \\< b \"<x>\"") == {"grep > file.txt", "uip a < b <x>"}

    def test_echo_string_is_an_argument(self) -> None:
        assert _texts('echo "uip flow debug x"') == {"echo uip flow debug x"}

    def test_comments_are_dropped(self) -> None:
        assert _texts("uip a # then uip flow debug\n# uip b\nuip c") == {"uip a", "uip c"}

    def test_hash_inside_a_word_is_not_a_comment(self) -> None:
        assert _texts("echo a#b $#") == {"echo a#b $#"}

    def test_the_splitters_own_marks_are_unparseable(self) -> None:
        for ch in ("\ue000", "\ue007", "\ue0ff"):
            with pytest.raises(ShellSplitError):
                simple_commands(f"echo a{ch}b")

    def test_other_private_use_characters_are_words(self) -> None:
        assert _texts("echo 'x \ue200cite\ue202turn1view0\ue201' | uip a") == {
            "echo x \ue200cite\ue202turn1view0\ue201",
            "uip a",
        }

    def test_unterminated_quote_is_unparseable(self) -> None:
        with pytest.raises(ShellSplitError):
            simple_commands("echo 'oops")
        with pytest.raises(ShellSplitError):
            simple_commands("echo $(uip a")

    def test_a_line_continuation_joins_the_word_it_splits(self) -> None:
        assert _texts("u\\\nip flow debug f") == {"uip flow debug f"}
        assert _texts('echo "a\\\nb"') == {"echo ab"}
        assert _texts("uip flow \\\ndebug f") == {"uip flow debug f"}


class TestNestingLimit:
    """Nesting deeper than the limit gives one reason, whatever the caller's stack depth."""

    def test_six_nested_levels_split_and_seven_do_not(self) -> None:
        assert _texts("eval " * 6 + "uip flow debug") == {"uip flow debug"}
        assert simple_command_texts("eval " * 7 + "uip flow debug") == "not splittable into simple commands"

    def test_find_exec_nesting_counts_toward_the_limit(self) -> None:
        assert _texts("find . -exec " * 6 + "uip flow debug ;") == {"find .", "uip flow debug"}
        assert simple_command_texts("find . -exec " * 7 + "uip flow debug ;") == "not splittable into simple commands"

    @pytest.mark.parametrize("levels", [7, 790])
    def test_deep_find_exec_nesting_is_not_splittable_at_any_stack_depth(self, levels: int) -> None:
        text = "find . -exec " * levels + "uip flow debug ;"

        def at_depth(frames: int) -> tuple[str, ...] | str:
            return simple_command_texts(text) if frames == 0 else at_depth(frames - 1)

        simple_command_texts.cache_clear()
        try:
            assert at_depth(0) == "not splittable into simple commands"
            simple_command_texts.cache_clear()
            assert at_depth(200) == "not splittable into simple commands"
        finally:
            simple_command_texts.cache_clear()


class TestLinearTime:
    @pytest.mark.parametrize(
        "unit",
        [
            "uip flow debug a && echo 'x;y' | tee log\n",
            "cat <<EOF\n" + "line $(uip a) text\n" * 20 + "EOF\n",
            'x=$(echo "$(uip a `uip b`)")\n',
            "# " + "c" * 1990 + "\n",
            # Pumped wrapper and keyword runs: stripping them must not re-slice per word.
            "sudo -a ",
            "! ",
            "nohup ",
            "timeout -s KILL 5 ",
        ],
    )
    def test_time_grows_linearly(self, unit: str) -> None:
        def cost(chars: int) -> float:
            text = unit * (chars // len(unit) + 1)
            best = float("inf")
            gc.disable()  # a collection pause is not the splitter's cost
            try:
                for _ in range(5):
                    start = time.perf_counter()
                    simple_commands(text)
                    best = min(best, time.perf_counter() - start)
            finally:
                gc.enable()
            return best

        small, large = cost(20_000), cost(80_000)
        assert large < 8 * small + 0.01  # x4 input: linear, with slack for noise


class TestSimpleCommandTexts:
    """Each simple command as one string, or the reason the text is matched raw."""

    def test_a_chain_gives_one_text_per_simple_command(self) -> None:
        assert simple_command_texts("cd proj && uip 'flow' debug f.json; ls") == (
            "cd proj",
            "uip flow debug f.json",
            "ls",
        )

    @pytest.mark.parametrize(
        "command",
        [
            "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -Command 'echo uip flow debug'",
            "pwsh -Command \"Write-Output 'x'; uip flow debug\"",
            "cd x; powershell.exe -c 'uip flow debug'",
            "$env:UIPATH_STUDIO_PID = $null; uip flow debug x",
            "Get-Content a.txt; uip flow debug x",
            "cmd.exe /c uip flow debug x",
        ],
    )
    def test_powershell_and_cmd_are_not_posix(self, command: str) -> None:
        assert simple_command_texts(command) == NOT_POSIX

    def test_a_dollar_env_outside_the_simple_commands_is_posix(self) -> None:
        assert simple_command_texts("cat > s.ps1 <<'EOF'\nWrite-Host $env:FOO\nEOF\nuip flow debug f") == (
            "cat",
            "uip flow debug f",
        )
        assert simple_command_texts("uip flow debug f # $env:FOO") == ("uip flow debug f",)

    def test_a_dollar_env_in_a_simple_command_is_not_posix(self) -> None:
        assert simple_command_texts('$env:FOO="x"; uip flow debug f') == NOT_POSIX
        assert simple_command_texts("$env:FOO = 'it`s'; uip flow debug f") == NOT_POSIX
        assert simple_command_texts("uip login --token $env:T; uip flow debug f") == NOT_POSIX

    def test_a_dollar_env_inside_a_quoted_argument_is_posix(self) -> None:
        assert simple_command_texts("git commit -m 'set $env:T on Windows' && uip flow debug f") == (
            "git commit -m set $env:T on Windows",
            "uip flow debug f",
        )

    def test_an_unterminated_quote_is_not_splittable(self) -> None:
        assert simple_command_texts("echo 'oops; uip flow debug x") == "not splittable into simple commands"

    def test_a_splitter_defect_is_a_reason_not_an_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(_text: str) -> list[list[str]]:
            raise IndexError("list index out of range")

        monkeypatch.setattr("coder_eval.grading.shell_commands.simple_commands", broken)
        simple_command_texts.cache_clear()
        try:
            assert simple_command_texts("echo 'splitter-defect probe'") == "splitter error IndexError"
        finally:
            simple_command_texts.cache_clear()


class TestTheGuideNamesTheSplittersMarks:
    """The guide tells a pattern author what a substitution becomes and which code points refuse a split."""

    def test_the_guide_names_the_substitution_placeholder(self) -> None:
        assert f"`{SUBST}`" in GUIDE.read_text(encoding="utf-8")

    def test_the_guide_names_the_private_use_marks(self) -> None:
        stand_ins = sorted(ord(ch) for ch in _PROTECTED.values())
        assert stand_ins == list(range(stand_ins[0], stand_ins[-1] + 1))
        marks = f"U+{stand_ins[0]:04X}-U+{stand_ins[-1]:04X} and U+{ord(_MARK):04X}"
        assert marks in " ".join(GUIDE.read_text(encoding="utf-8").split())

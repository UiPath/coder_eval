"""A sub-agent's rollout file, read back into the generations it recorded.

The file is text and the answer is data, so no case needs a client, a thread or a
``CODEX_HOME``.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest

from coder_eval_codex.items import DECLINED_COMMAND
from coder_eval_codex.rollout import (
    _js_unescaped,
    find_rollout,
    message_text,
    parameters,
    parse_rollout_generations,
    tool_name,
)


THREAD = "0199-abcd-thread"

FORK_CHILD = Path(__file__).parent / "rollouts" / "v2_fork_child.jsonl"
"""A real child rollout from CLI 0.156.1 on `gpt-5.6-terra`, trimmed to the lines the parse reads."""


def _lines(*objects: dict[str, Any]) -> str:
    return "\n".join(json.dumps(entry) for entry in objects) + "\n"


def _call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "type": "response_item",
        "payload": {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments},
    }


def _output(call_id: str, output: Any) -> dict[str, Any]:
    return {"type": "response_item", "payload": {"type": "function_call_output", "call_id": call_id, "output": output}}


def _exec(call_id: str, script: str) -> dict[str, Any]:
    return {
        "type": "response_item",
        "payload": {"type": "custom_tool_call", "call_id": call_id, "name": "exec", "input": script},
    }


def _head(head: str = "Script completed") -> list[dict[str, Any]]:
    """An `exec` or `wait` output's parts, headed by the script's status line."""
    return [{"type": "input_text", "text": f"{head}\nWall time 0.1 seconds\nOutput:\n"}]


def _record(item: Any) -> dict[str, Any]:
    return {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}


def _command_record(
    command: str | list[str], *, exit_code: int | None, item_id: str, output: str = ""
) -> dict[str, Any]:
    """A command a script ran; a string is wrapped as the CLI wraps it on POSIX, a list is the argv."""
    return _record(
        {
            "type": "CommandExecution",
            "id": item_id,
            "command": ["/bin/zsh", "-lc", command] if isinstance(command, str) else command,
            "source": "unified_exec_startup",
            "status": "completed" if exit_code == 0 else "failed",
            "aggregated_output": output,
            "exit_code": exit_code,
        }
    )


def _zsh(command: str) -> str:
    """The command text Codex reports for a command it wrapped on POSIX."""
    return shlex.join(["/bin/zsh", "-lc", command])


def _file_change_record(path: str, *, item_id: str, status: str = "completed") -> dict[str, Any]:
    return _record(
        {"type": "FileChange", "id": item_id, "changes": {path: {"type": "add", "content": "hi\n"}}, "status": status}
    )


def _row(call_id: str, name: str, arguments: dict[str, Any], summary: str, status: str) -> dict[str, Any]:
    return {
        "kind": "tool",
        "call_id": call_id,
        "tool_name": name,
        "parameters": arguments,
        "result_summary": summary,
        "status": status,
    }


def _rows(text: str) -> list[list[dict[str, Any]]]:
    return [generation["items"] for generation in parse_rollout_generations(text)]


def _session_meta(own: str | None, forked_from: str | None) -> dict[str, Any]:
    return {"type": "session_meta", "payload": {"id": own, "forked_from_id": forked_from}}


def _settings_applied(thread: str) -> dict[str, Any]:
    return {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": thread}}


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
    }


def _tokens(inp: int, cached: int, output: int, reasoning: int = 0, *, total: int | None = None) -> dict[str, Any]:
    last = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
    }
    info: dict[str, Any] = {"last_token_usage": last}
    if total is not None:
        info["total_token_usage"] = {"total_tokens": total}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}


TURN_ABORTED = {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}}

DONE = "Script completed\nWall time 0.1 seconds\nOutput:\n"
"""The text of `_head()`: what a script that ran to its end prints first."""

CHILD, PARENT = "019e-child", "019e-parent"


class TestFindingTheFile:
    def test_the_thread_id_is_embedded_verbatim_so_the_match_is_exact(self) -> None:
        paths = [
            f"2026/03/rollout-2026-03-03T10-00-00-{THREAD}.jsonl",
            "2026/03/rollout-2026-03-03T09-00-00-other.jsonl",
        ]
        assert find_rollout(paths, THREAD) == paths[0]

    def test_the_last_file_wins_when_a_thread_was_resumed(self) -> None:
        """A resumed thread writes a second file, and the later one holds the work just waited for."""
        paths = [f"a/rollout-2026-03-03T09-00-00-{THREAD}.jsonl", f"a/rollout-2026-03-03T10-00-00-{THREAD}.jsonl"]
        assert find_rollout(paths, THREAD) == paths[1]

    def test_a_file_for_another_thread_is_not_this_thread_s(self) -> None:
        assert find_rollout(["a/rollout-2026-03-03T09-00-00-another-thread.jsonl"], THREAD) is None

    def test_no_files_at_all_is_no_rollout(self) -> None:
        assert find_rollout([], THREAD) is None


class TestParsingTheGenerations:
    def test_one_generation_with_one_tool_call_and_its_output(self) -> None:
        text = _lines(
            _call("c1", "shell", json.dumps({"command": "ls"})),
            _output("c1", "a.py\nb.py"),
            _message("two files"),
            _tokens(120, 20, 30, 5),
        )
        (generation,) = parse_rollout_generations(text)
        assert generation["tokens"]["output_tokens"] == 30
        assert [item["kind"] for item in generation["items"]] == ["tool", "text"]
        call = generation["items"][0]
        assert (call["tool_name"], call["parameters"], call["result_summary"]) == (
            "Bash",
            {"command": "ls"},
            "a.py\nb.py",
        )
        assert call["status"] == "success"

    def test_a_call_whose_output_never_arrived_is_summarised_as_nothing(self) -> None:
        text = _lines(_call("c1", "apply_patch", json.dumps({"input": "diff"})), _tokens(10, 0, 4))
        (generation,) = parse_rollout_generations(text)
        assert generation["items"][0]["result_summary"] == ""
        assert generation["items"][0]["status"] == "unknown"

    def test_a_failed_output_marks_its_call(self) -> None:
        text = _lines(
            _call("c1", "shell", "{}"), _output("c1", {"success": False, "content": "boom"}), _tokens(10, 0, 4)
        )
        (generation,) = parse_rollout_generations(text)
        assert (generation["items"][0]["status"], generation["items"][0]["result_summary"]) == ("error", "boom")

    def test_an_output_that_lands_a_generation_later_is_still_paired(self) -> None:
        """The first pass indexes every output by ``call_id``, which is why the order is free."""
        text = _lines(_call("c1", "shell", "{}"), _tokens(10, 0, 4), _output("c1", "late"), _tokens(5, 0, 2))
        first, _second = parse_rollout_generations(text)
        assert first["items"][0]["result_summary"] == "late"

    def test_trailing_items_no_token_count_closed_flush_as_one_unbilled_generation(self) -> None:
        text = _lines(_call("c1", "shell", "{}"), _tokens(10, 0, 4), _message("and finally"))
        _billed, trailing = parse_rollout_generations(text)
        assert trailing["tokens"] is None
        assert trailing["items"] == [{"kind": "text", "text": "and finally"}]

    def test_a_token_count_repeated_before_an_abort_closes_one_generation(self) -> None:
        """Codex writes the same ``token_count`` twice before ``turn_aborted``: one bill, not two."""
        text = _lines(_call("c1", "shell", "{}"), _tokens(100, 90, 20, total=120), _tokens(100, 90, 20, total=120))
        (generation,) = parse_rollout_generations(text + _lines(TURN_ABORTED))
        assert generation["tokens"]["input_tokens"] == 100
        assert [item["call_id"] for item in generation["items"]] == ["c1"]

    def test_equal_counts_under_a_moved_total_are_two_generations(self) -> None:
        text = _lines(_tokens(100, 90, 20, total=120), _tokens(100, 90, 20, total=240))
        assert [generation["tokens"]["output_tokens"] for generation in parse_rollout_generations(text)] == [20, 20]

    def test_an_empty_file_records_no_generation(self) -> None:
        assert parse_rollout_generations("") == []

    def test_a_corrupt_line_is_skipped_rather_than_failing_the_file(self) -> None:
        text = "not json at all\n" + _lines(_message("still here"), _tokens(10, 0, 4))
        (generation,) = parse_rollout_generations(text)
        assert generation["items"] == [{"kind": "text", "text": "still here"}]

    def test_a_payload_type_the_rollout_does_not_list_is_skipped(self) -> None:
        text = _lines({"type": "response_item", "payload": {"type": "reasoning", "id": "r1"}}, _tokens(10, 0, 4))
        (generation,) = parse_rollout_generations(text)
        assert generation["items"] == []


class TestAScriptsRecords:
    """A code-mode `exec` script is recorded as the commands and the file changes it ran."""

    def test_a_script_s_records_take_the_place_of_its_row(self) -> None:
        script = 'await tools.exec_command({cmd:"pytest -q"}); await tools.exec_command({cmd:"ls nope"});'
        text = _lines(
            _exec("c1", script),
            _command_record("pytest -q", exit_code=0, item_id="exec-1", output="1 passed\n"),
            _command_record("ls nope", exit_code=1, item_id="exec-2", output="ls: nope: No such file\n"),
            _output("c1", _head()),
            _tokens(10, 0, 4),
        )
        assert parse_rollout_generations(text) == [
            {
                "tokens": _tokens(10, 0, 4)["payload"]["info"]["last_token_usage"],
                "items": [
                    _row("exec-1", "Bash", {"command": _zsh("pytest -q")}, "1 passed\n", "success"),
                    _row("exec-2", "Bash", {"command": _zsh("ls nope")}, "ls: nope: No such file\n", "error"),
                ],
            }
        ]

    @pytest.mark.parametrize(
        ("head", "status"),
        [
            ("Script completed", "success"),
            ("Script failed", "error"),
            ("Script terminated", "unknown"),
            ("Script running with cell ID 3", "unknown"),
        ],
    )
    def test_a_script_with_no_record_is_one_exec_row_whose_output_heads_its_status(
        self, head: str, status: str
    ) -> None:
        script = "text(ALL_TOOLS.length);"
        text = _lines(_exec("c1", script), _output("c1", _head(head)))
        summary = f"{head}\nWall time 0.1 seconds\nOutput:\n"
        assert _rows(text) == [[_row("c1", "exec", {"input": script}, summary, status)]]

    def test_a_multi_line_command_is_matched_to_the_script_that_wrote_it(self) -> None:
        """The source holds the ``"a\\nb"`` literal and the record holds the real newline.

        The command outlives its script, and its record arrives while a later script polls it.
        """
        start = 'const r = await tools.exec_command({cmd:"set +e\\nuip --version",yield_time_ms:30000});'
        poll = 'const r = await tools.write_stdin({session_id:27738,chars:"",yield_time_ms:30000});'
        text = _lines(
            _exec("c1", start),
            _output("c1", _head()),
            _tokens(10, 0, 4),
            _exec("c2", poll),
            _command_record("set +e\nuip --version", exit_code=5, item_id="exec-1"),
            _output("c2", _head()),
            _tokens(20, 0, 4),
        )
        assert _rows(text) == [
            [_row("exec-1", "Bash", {"command": _zsh("set +e\nuip --version")}, "", "error")],
            [_row("c2", "exec", {"input": poll}, DONE, "success")],
        ]

    def test_a_record_that_matches_no_source_goes_to_the_newest_script(self) -> None:
        first = 'await tools.exec_command({cmd:"ls"});'
        loop = "for (const f of files) await tools.exec_command({cmd:`pytest ${f}`});"
        text = _lines(
            _exec("c1", first),
            _output("c1", _head()),
            _exec("c2", loop),
            _output("c2", _head()),
            _command_record("pytest test_a.py", exit_code=0, item_id="exec-1"),
        )
        assert _rows(text) == [
            [
                _row("c1", "exec", {"input": first}, DONE, "success"),
                _row("exec-1", "Bash", {"command": _zsh("pytest test_a.py")}, "", "success"),
            ]
        ]

    @pytest.mark.parametrize(
        ("state", "status", "summary"),
        [
            ("completed", "success", "1 file(s) changed"),
            ("declined", "permission_denied", "apply_patch declined: 1 file(s) not written"),
            ("failed", "error", "apply_patch failed: 1 file(s) not written"),
        ],
    )
    def test_a_file_change_record_is_a_write_row(self, state: str, status: str, summary: str) -> None:
        text = _lines(
            _exec("c1", "await tools.apply_patch(p);"), _file_change_record("/w/a.txt", item_id="fc-1", status=state)
        )
        assert _rows(text) == [[_row("fc-1", "Write", {"paths": ["/w/a.txt"]}, summary, status)]]

    @pytest.mark.parametrize(
        ("argv", "command"),
        [
            (["bash", "-c", "ls -la"], "bash -c 'ls -la'"),
            (["cmd.exe", "/d", "/c", "dir"], "cmd.exe /d /c dir"),
            (["python3", "-c", "print(1)"], "python3 -c 'print(1)'"),
            ("ls -la", "ls -la"),
        ],
        ids=["bash", "cmd", "not-a-shell", "a-string"],
    )
    def test_a_record_s_command_is_stored_as_codex_reports_it(self, argv: str | list[str], command: str) -> None:
        record = _command_record("", exit_code=0, item_id="exec-1")
        record["payload"]["item"]["command"] = argv
        text = _lines(_exec("c1", "run();"), record)
        assert _rows(text) == [[_row("exec-1", "Bash", {"command": command}, "", "success")]]

    @pytest.mark.parametrize(
        "argv",
        [
            ["bash", "-c", "git status"],
            ["C:\\Program Files\\PowerShell\\7\\pwsh.exe", "-NoProfile", "-Command", "git status"],
            ["powershell.exe", "-Command", "git status"],
            ["cmd.exe", "/d", "/c", "git status"],
        ],
        ids=["bash", "pwsh", "powershell", "cmd"],
    )
    def test_a_record_goes_to_the_script_that_holds_its_unwrapped_command(self, argv: list[str]) -> None:
        first = 'await tools.exec_command({cmd:"git status"});'
        text = _lines(
            _exec("c1", first),
            _exec("c2", "text(1);"),
            _command_record(argv, exit_code=0, item_id="exec-1"),
            _output("c2", _head()),
        )
        assert _rows(text) == [
            [
                _row("exec-1", "Bash", {"command": shlex.join(argv)}, "", "success"),
                _row("c2", "exec", {"input": "text(1);"}, DONE, "success"),
            ]
        ]

    def test_a_declined_command_record_is_a_permission_denied_bash_row(self) -> None:
        """A declined command was refused, so it has no exit code; the exit-code rule would call it unknown."""
        record = {"type": "CommandExecution", "id": "e", "command": ["/bin/zsh", "-lc", "rm x"], "exit_code": None}
        text = _lines(_exec("c1", 'tools.exec_command({cmd:"rm x"});'), _record({**record, "status": "declined"}))
        assert _rows(text) == [[_row("e", "Bash", {"command": _zsh("rm x")}, DECLINED_COMMAND, "permission_denied")]]

    def test_a_record_with_no_exit_code_is_unknown(self) -> None:
        """Its command still ran when the script yielded; an app-server command with none is an error."""
        text = _lines(
            _exec("c1", 'tools.exec_command({cmd:"make"});'), _command_record("make", exit_code=None, item_id="e")
        )
        assert _rows(text) == [[_row("e", "Bash", {"command": _zsh("make")}, "", "unknown")]]

    def test_a_record_of_a_direct_call_is_not_a_row(self) -> None:
        text = _lines(
            _exec("c1", "text(1);"),
            _call("c2", "exec_command", json.dumps({"cmd": "ls"})),
            _command_record("ls", exit_code=0, item_id="c2"),
            _output("c2", "Exit code: 0\nOutput:\na\n"),
            _output("c1", _head()),
        )
        assert _rows(text) == [
            [
                _row("c1", "exec", {"input": "text(1);"}, DONE, "success"),
                _row("c2", "Bash", {"cmd": "ls", "command": "ls"}, "Exit code: 0\nOutput:\na\n", "success"),
            ]
        ]

    def test_a_record_with_no_script_and_a_record_of_another_kind_are_no_rows(self) -> None:
        text = _lines(
            _command_record("ls", exit_code=0, item_id="exec-1"),
            _exec("c1", "text(1);"),
            _record({"type": "WebSearch", "id": "w1"}),
            _record("not an item"),
        )
        assert _rows(text) == [[_row("c1", "exec", {"input": "text(1);"}, "", "unknown")]]

    def test_a_record_that_arrives_during_a_wait_goes_to_the_yielded_script(self) -> None:
        """A `wait` that returns a yielded script's result is its own row, with that result's status."""
        wait = json.dumps({"cell_id": "3"})
        text = _lines(
            _exec("c1", 'await tools.exec_command({cmd:"make build", yield_time_ms:120000});'),
            _output("c1", _head("Script running with cell ID 3")),
            _tokens(10, 0, 4),
            _call("w1", "wait", wait),
            _command_record("make build", exit_code=2, item_id="exec-1"),
            _output("w1", _head("Script failed")),
            _tokens(20, 0, 4),
        )
        assert _rows(text) == [
            [_row("exec-1", "Bash", {"command": _zsh("make build")}, "", "error")],
            [_row("w1", "wait", {"cell_id": "3"}, "Script failed\nWall time 0.1 seconds\nOutput:\n", "error")],
        ]

    @pytest.mark.parametrize(
        ("source", "decoded"),
        [
            ("a\\nb\\tc", "a\nb\tc"),
            ("printf '%s\\\\n' \\\"x\\\"", "printf '%s\\n' \"x\""),
            ("caf\\u00e9 \\u{1F600} \\x41", "caf\u00e9 \U0001f600 A"),
            ("one \\\ntwo", "one two"),
            ("\\u{110000}", "\\u{110000}"),
        ],
        ids=["newline-tab", "escaped-backslash-and-quote", "unicode-and-hex", "line-continuation", "bad-code-point"],
    )
    def test_a_script_source_s_string_escapes_are_decoded(self, source: str, decoded: str) -> None:
        assert _js_unescaped(source) == decoded


class TestADirectCallsStatus:
    """A direct call's status comes from its output, and a call with no result is `unknown`."""

    @pytest.mark.parametrize(
        ("output", "status"),
        [
            ("Exit code: 0\nWall time: 1 seconds\nOutput:\nok\n", "success"),
            ("Exit code: 1\nWall time: 1 seconds\nOutput:\nboom\n", "error"),
            ("Chunk ID: ab12\nWall time: 0.2 seconds\nProcess exited with code 2\nOutput:\nboom\n", "error"),
            ("Chunk ID: ab12\nWall time: 0.2 seconds\nProcess exited with code 0\nOutput:\nExit code: 1\n", "success"),
            ("Chunk ID: ab12\nWall time: 10.0 seconds\nProcess running with session ID 3\nOutput:\nstill\n", "unknown"),
            ("Success. Updated the following files:\nM a.py\n", "success"),
            ("exec_command failed: boom", "error"),
            ("write_stdin failed: Unknown process id 7", "error"),
            ("aborted by user after 2.1s", "unknown"),
            ("Wall time: 3.2 seconds\naborted by user", "unknown"),
            ("Exit code: 0\nWall time: 1 seconds\nOutput:\naborted by user\n", "success"),
            ({"success": False, "content": "boom"}, "error"),
            ({"success": True, "content": "Exit code: 1\nOutput:\n"}, "error"),
        ],
        ids=[
            "exit-0",
            "exit-1",
            "unified-exec-failed",
            "exit-line-in-the-body",
            "still-running",
            "patch-with-no-header",
            "exec-command-failed",
            "write-stdin-failed",
            "call-aborted",
            "shell-aborted",
            "abort-text-in-the-body",
            "success-false",
            "dict-with-a-header",
        ],
    )
    def test_a_shell_command_s_status_comes_from_its_output_header(self, output: Any, status: str) -> None:
        text = _lines(_call("c1", "shell_command", json.dumps({"command": "ls"})), _output("c1", output))
        summary = output if isinstance(output, str) else output["content"]
        assert _rows(text) == [[_row("c1", "Bash", {"command": "ls"}, summary, status)]]

    def test_a_call_with_no_output_is_unknown(self) -> None:
        text = _lines(_call("c1", "shell_command", json.dumps({"command": "ls"})))
        assert _rows(text) == [[_row("c1", "Bash", {"command": "ls"}, "", "unknown")]]


class TestAForkedChild:
    """A forked child is read from its own `thread_settings_applied`, so the copied parent history is not its own."""

    PARENT_CALL = (
        _call("p1", "shell_command", json.dumps({"command": "git status"})),
        _output("p1", "Exit code: 0\nOutput:\n"),
    )
    CHILD_CALL = (
        _call("c1", "shell_command", json.dumps({"command": "ls"})),
        _output("c1", "Exit code: 0\nOutput:\nREADME.md\n"),
    )
    CHILD_ROW = _row("c1", "Bash", {"command": "ls"}, "Exit code: 0\nOutput:\nREADME.md\n", "success")
    PARENT_ROW = _row("p1", "Bash", {"command": "git status"}, "Exit code: 0\nOutput:\n", "success")

    def test_the_parent_history_before_the_child_s_own_settings_is_not_the_child_s(self) -> None:
        text = _lines(
            _session_meta(CHILD, PARENT),
            _session_meta(PARENT, None),
            *self.PARENT_CALL,
            _settings_applied(PARENT),
            _settings_applied(CHILD),
            *self.CHILD_CALL,
        )
        assert _rows(text) == [[self.CHILD_ROW]]

    @pytest.mark.parametrize(
        "meta",
        [_session_meta(CHILD, PARENT), _session_meta(None, PARENT), _session_meta(CHILD, None)],
        ids=["no-own-settings", "no-own-id", "not-a-fork"],
    )
    def test_a_rollout_with_no_recognisable_fork_boundary_is_parsed_whole(self, meta: dict[str, Any]) -> None:
        text = _lines(meta, *self.PARENT_CALL, _settings_applied(PARENT), *self.CHILD_CALL)
        assert _rows(text) == [[self.PARENT_ROW, self.CHILD_ROW]]


FORK_CHILD_GENERATIONS = [
    {
        "tokens": {
            "input_tokens": 8936,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 8316,
            "output_tokens": 150,
            "reasoning_output_tokens": 23,
            "total_tokens": 9086,
        },
        "items": [
            {"kind": "text", "text": "I\u2019ll run the two requested commands in order and report their output."},
            _row(
                "exec-00000000-0000-4000-8000-000000000003",
                "Bash",
                {"command": "/bin/zsh -lc 'echo child-ran'"},
                "child-ran\n",
                "success",
            ),
            _row(
                "exec-00000000-0000-4000-8000-000000000004",
                "Bash",
                {"command": "/bin/zsh -lc 'ls /nonexistent-dir'"},
                "ls: /nonexistent-dir: No such file or directory\n",
                "error",
            ),
        ],
    },
    {
        "tokens": {
            "input_tokens": 9148,
            "cached_input_tokens": 8316,
            "cache_write_input_tokens": 829,
            "output_tokens": 45,
            "reasoning_output_tokens": 0,
            "total_tokens": 9193,
        },
        "items": [
            {
                "kind": "text",
                "text": "`echo child-ran`:\n```text\nchild-ran\n```\n\n`ls /nonexistent-dir`:\n```text\n"
                "ls: /nonexistent-dir: No such file or directory\n```",
            }
        ],
    },
]
"""What the real child rollout reads as: the opening text, its one script's two commands, the final text."""


class TestARealForkedChild:
    """The trimmed rollout of a real v2 child: a fork whose one script ran two commands."""

    COPIED = "the parent's answer, copied into the fork"

    def test_the_script_is_recorded_as_its_two_commands_and_the_failed_one_is_an_error(self) -> None:
        assert parse_rollout_generations(FORK_CHILD.read_text(encoding="utf-8")) == FORK_CHILD_GENERATIONS

    def _with_copied_history(self) -> list[str]:
        """The real rollout with one parent line copied in before the child's own settings."""
        lines = FORK_CHILD.read_text(encoding="utf-8").splitlines(keepends=True)
        assert '"thread_settings_applied"' in lines[2]
        copied = {"role": "assistant", "content": [{"type": "output_text", "text": self.COPIED}]}
        return [
            *lines[:2],
            json.dumps({"type": "response_item", "payload": {"type": "message", **copied}}) + "\n",
            *lines[2:],
        ]

    def test_the_copied_parent_history_is_not_the_child_s(self) -> None:
        assert parse_rollout_generations("".join(self._with_copied_history())) == FORK_CHILD_GENERATIONS

    def test_without_its_own_settings_the_fork_is_parsed_whole(self) -> None:
        kept = [line for line in self._with_copied_history() if '"thread_settings_applied"' not in line]
        first, *rest = FORK_CHILD_GENERATIONS
        whole = [{**first, "items": [{"kind": "text", "text": self.COPIED}, *first["items"]]}, *rest]
        assert parse_rollout_generations("".join(kept)) == whole


class TestTheToolReading:
    def test_a_shell_style_name_becomes_the_canonical_one(self) -> None:
        assert tool_name({"name": "local_shell"}) == "Bash"
        assert tool_name({"name": "apply_patch"}) == "Write"

    def test_a_name_with_no_mapping_is_kept(self) -> None:
        assert tool_name({"name": "some_mcp_tool"}) == "some_mcp_tool"

    def test_a_local_shell_call_with_no_name_is_still_bash(self) -> None:
        assert tool_name({"type": "local_shell_call"}) == "Bash"

    def test_anything_else_is_a_tool(self) -> None:
        assert tool_name({"type": "custom_tool_call"}) == "Tool"

    def test_a_cmd_argument_is_read_as_the_command_too(self) -> None:
        assert parameters({"arguments": json.dumps({"cmd": "ls -l"})}) == {"cmd": "ls -l", "command": "ls -l"}

    def test_arguments_that_are_not_json_are_kept_verbatim(self) -> None:
        assert parameters({"arguments": "ls -l"}) == {"arguments": "ls -l"}

    def test_an_action_command_list_is_joined(self) -> None:
        assert parameters({"action": {"command": ["ls", "-l"]}}) == {"command": "ls -l"}

    def test_an_action_with_no_command_passes_through(self) -> None:
        assert parameters({"action": {"workdir": "/srv/work"}}) == {"workdir": "/srv/work"}

    def test_a_bare_input_is_kept_under_its_own_name(self) -> None:
        assert parameters({"input": "diff --git"}) == {"input": "diff --git"}

    def test_an_item_with_nothing_readable_has_no_parameters(self) -> None:
        assert parameters({}) == {}


class TestTheMessageText:
    def test_a_string_content_is_the_text(self) -> None:
        assert message_text("hello") == "hello"

    def test_the_parts_are_joined_in_order(self) -> None:
        assert message_text([{"text": "a"}, {"text": "b"}]) == "ab"

    def test_a_part_with_no_text_is_skipped(self) -> None:
        assert message_text([{"type": "image"}, {"text": "b"}]) == "b"

    def test_anything_else_is_no_text(self) -> None:
        assert message_text(None) == ""

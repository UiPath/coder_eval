"""`workspace_log`: the recorder lines as the log a final grade writes to `cli_mocks/calls.jsonl`."""

from __future__ import annotations

import json

from coder_eval.env.recorder import recovered_line, unreadable_line, workspace_log


FIRST = json.dumps({"ts": 1.0, "tool": "uip", "argv": ["login"], "exit": 0})
SECOND = json.dumps({"ts": 2.0, "tool": "uip", "argv": ["status"], "exit": 1})


def test_the_lines_are_joined_with_one_trailing_line_end() -> None:
    assert workspace_log([FIRST, SECOND]) == f"{FIRST}\n{SECOND}\n"


def test_no_lines_is_an_empty_log() -> None:
    """The recorder seeds an empty log, so a run that called nothing is an empty file, not a missing one."""
    assert workspace_log([]) == ""


def test_a_line_end_on_a_line_is_not_doubled() -> None:
    assert workspace_log([f"{FIRST}\r\n", f"{SECOND}\n"]) == f"{FIRST}\n{SECOND}\n"


def test_a_recovered_failures_markers_are_dropped_and_the_records_stay_in_order() -> None:
    lines = [FIRST, unreadable_line(OSError("exec failed"), "a"), recovered_line(["a"]), SECOND]
    assert workspace_log(lines) == f"{FIRST}\n{SECOND}\n"


def test_an_unrecovered_failure_writes_no_log() -> None:
    """A partial log would grade the calls the failed read lost as calls the agent never made."""
    assert workspace_log([FIRST, unreadable_line(OSError("exec failed"), "a"), SECOND]) is None


def test_a_line_of_bad_json_stays_verbatim() -> None:
    """A 0.12-format checker sees what the agent caused."""
    assert (
        workspace_log([FIRST, '{"tool": "uip", "argv": [', SECOND])
        == f'{FIRST}\n{{"tool": "uip", "argv": [\n{SECOND}\n'
    )
    deep = "[" * 100_000
    assert workspace_log([FIRST, deep, SECOND]) == f"{FIRST}\n{deep}\n{SECOND}\n"


def test_a_call_that_carries_a_marker_key_is_kept() -> None:
    """The agent can write the live log, so a marker key never hides a recorded call."""
    spoofed = json.dumps({"recorder_recovered": True, "tool": "uip", "argv": ["delete"]})
    assert workspace_log([spoofed]) == f"{spoofed}\n"

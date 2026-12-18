"""The live timing residual gate, over `task.json` turn dicts.

Each case loads `decompose_run.py` and checks the expected value directly:

- readers agree: 600 ms, and `_union_breach` is silent for a stored 600;
- the recomputing readers: 500 ms;
- a sub-agent tool outside the parent call: the span list and 1000 ms;
- no messages or commands: `_main_thread_spans(turn) == []`;
- `TurnRecord` validation: a turn dict has no required field, so the invalid record has an
  unparseable stamp.

The real comparand, the stored `tool_union_ms` of `pipeline/legacy/compat_turns.py`, is pinned by the last
case over `fixtures/legacy/runs/`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tools.decompose_run import _UNION_TOLERANCE_MS, _main_thread_spans, _tool_ms, _union_breach, main


MARK = datetime(2026, 2, 24, 12, 0, 0)  # noqa: DTZ001 — naive UTC, the one stamp basis
FIXTURE_RUNS = Path(__file__).resolve().parents[3] / "fixtures" / "legacy" / "runs"


def _at(ms: int) -> datetime:
    return MARK + timedelta(milliseconds=ms)


def _command(tool_id: str, started: datetime | None, completed: datetime | None) -> dict[str, Any]:
    return {
        "tool_id": tool_id,
        "tool_name": "Bash",
        "timestamp": (started or _at(0)).isoformat(),
        "execution_started_at": started.isoformat() if started is not None else None,
        "execution_completed_at": completed.isoformat() if completed is not None else None,
    }


def _turn(
    *, commands: list[dict[str, Any]], messages: list[dict[str, Any]] | None = None, duration_seconds: float = 3.0
) -> dict[str, Any]:
    return {
        "iteration": 1,
        "user_input": "",
        "agent_output": "",
        "duration_seconds": duration_seconds,
        "commands": commands,
        "messages": messages or [],
    }


def _generating_turn(*, stored: float | None, tool_ms: int = 500) -> dict[str, Any]:
    turn = _turn(
        duration_seconds=10.0,
        commands=[_command("t1", _at(1000), _at(1000 + tool_ms))],
        messages=[
            {
                "role": "assistant",
                "started_at": _at(0).isoformat(),
                "completed_at": _at(1000).isoformat(),
                "generation_duration_ms": 1000.0,
            }
        ],
    )
    turn["harness_startup_ms"] = 0.0
    turn["harness_teardown_ms"] = 5.0
    if stored is not None:
        turn["tool_union_ms"] = stored
    return turn


def test_the_two_recorded_command_readers_agree() -> None:
    turn = _turn(
        commands=[
            _command("a", _at(100), _at(600)),
            _command("b", _at(200), _at(700)),
            _command("c", None, None),
            _command("d", _at(900), _at(800)),
        ]
    )
    assert _tool_ms(turn) == pytest.approx(600.0)
    assert _union_breach({**turn, "tool_union_ms": 600.0}) is None


def test_the_two_recomputing_readers_exclude_the_sub_agent_tool() -> None:
    record = _turn(
        duration_seconds=3.0,
        commands=[_command("agent-call", _at(1000), _at(1500)), _command("child-tool", _at(2000), _at(2400))],
        messages=[
            {
                "role": "assistant",
                "started_at": _at(0).isoformat(),
                "completed_at": _at(1000).isoformat(),
                "parent_tool_use_id": None,
                "tool_use_ids": ["agent-call"],
            },
            {
                "role": "assistant",
                "started_at": _at(2000).isoformat(),
                "completed_at": _at(2400).isoformat(),
                "parent_tool_use_id": "agent-call",
                "tool_use_ids": ["child-tool"],
            },
        ],
    )
    assert _tool_ms(record) == pytest.approx(500.0)


def test_the_live_gate_reports_a_disagreement() -> None:
    breach = _union_breach(_generating_turn(stored=999.0))
    assert breach is not None
    assert "999.000000" in breach
    assert "500.000000" in breach


def test_the_live_gate_is_silent_when_they_agree_or_the_field_is_absent() -> None:
    assert _union_breach(_generating_turn(stored=500.0)) is None
    assert _union_breach(_generating_turn(stored=None)) is None


def test_a_sub_agent_tool_outside_the_parent_call_is_excluded_by_all_three() -> None:
    turn = _turn(
        duration_seconds=10.0,
        commands=[
            _command("agent-call", _at(1000), _at(2000)),
            _command("nested-child", _at(1200), _at(1400)),
            _command("outside-child", _at(3000), _at(3400)),
            _command("unbounded", None, None),
            _command("inverted", _at(5000), _at(4000)),
        ],
        messages=[
            {
                "role": "assistant",
                "started_at": _at(0).isoformat(),
                "completed_at": _at(1000).isoformat(),
                "generation_duration_ms": 1000.0,
                "tool_use_ids": ["agent-call", "unbounded", "inverted"],
            },
            {
                "role": "assistant",
                "started_at": _at(1200).isoformat(),
                "completed_at": _at(3400).isoformat(),
                "generation_duration_ms": 400.0,
                "parent_tool_use_id": "agent-call",
                "tool_use_ids": ["nested-child", "outside-child"],
            },
        ],
    )
    assert _main_thread_spans(turn) == [(_at(1000), _at(2000))]
    assert _tool_ms(turn) == pytest.approx(1000.0)


def test_a_turn_missing_messages_or_commands_produces_an_empty_span_set() -> None:
    turn = {"iteration": 1, "user_input": "", "agent_output": ""}
    assert _main_thread_spans(turn) == []
    assert _tool_ms(turn) == 0.0


def _record(tmp_path: Path, *, stored: float | None = None, valid: bool = True) -> str:
    turn = _generating_turn(stored=stored)
    turn["harness_teardown_ms"] = 8500.0
    if not valid:
        turn["commands"][0]["execution_started_at"] = "not a stamp"
    path = tmp_path / "task.json"
    path.write_text(json.dumps({"agent_type": "pi", "iterations": [turn]}), encoding="utf-8")
    return str(path)


def test_a_clean_record_exits_zero(tmp_path: Path) -> None:
    assert main([_record(tmp_path, stored=500.0), "--min-turn-ms", "0"]) == 0


def test_a_union_disagreement_exits_one_even_with_no_gate_asked_for(tmp_path: Path) -> None:
    assert main([_record(tmp_path, stored=999.0), "--min-turn-ms", "0"]) == 1


def test_a_union_disagreement_exits_one_even_when_every_turn_is_too_short_to_gate(tmp_path: Path) -> None:
    assert main([_record(tmp_path, stored=999.0), "--min-turn-ms", "999999999"]) == 1


def test_an_invalid_record_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([_record(tmp_path, valid=False), "--min-turn-ms", "0"]) == 1
    assert f"{tmp_path / 'task.json'} turn 0:" in capsys.readouterr().err


def test_a_legacy_record_without_the_field_exits_zero(tmp_path: Path) -> None:
    assert main([_record(tmp_path), "--min-turn-ms", "0"]) == 0


def test_a_turn_that_mixes_aware_and_naive_stamps_is_invalid(tmp_path: Path) -> None:
    turn = _generating_turn(stored=None)
    turn["commands"].append(_command("t2", datetime(2026, 2, 24, 12, 0, 3, tzinfo=UTC), _at(3500)))
    path = tmp_path / "task.json"
    path.write_text(json.dumps({"agent_type": "pi", "iterations": [turn]}), encoding="utf-8")
    assert main([str(path), "--min-turn-ms", "0"]) == 1


def test_an_agentless_turn_is_counted_no_window_and_alone_finds_no_timed_turns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agentless = {"agent_type": "none", "iterations": [_turn(commands=[], duration_seconds=0.001)]}
    path = tmp_path / "task.json"
    path.write_text(json.dumps(agentless), encoding="utf-8")
    assert main([str(path)]) == 1
    assert "no timed turns found" in capsys.readouterr().err
    timed = tmp_path / "timed"
    timed.mkdir()
    assert main([str(path), _record(timed, stored=500.0)]) == 0
    assert "1 no-window" in capsys.readouterr().out


def _write(tmp_path: Path, *turns: object) -> str:
    path = tmp_path / "task.json"
    path.write_text(json.dumps({"agent_type": "pi", "iterations": list(turns)}), encoding="utf-8")
    return str(path)


def test_a_residual_over_the_bar_fails_the_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lossy = _generating_turn(stored=500.0)
    lossy["harness_teardown_ms"] = 0.0
    assert main([_write(tmp_path, lossy), "--max-residual-pct", "5"]) == 1
    assert "gate FAILED: 1 turn(s) over 5.0% of wall clock" in capsys.readouterr().err


def test_a_turn_within_the_bar_passes_the_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([_record(tmp_path, stored=500.0), "--max-residual-pct", "5"]) == 0
    assert "gate OK: every one of 1 gateable turns is within 5.0%" in capsys.readouterr().out


def test_only_short_turns_fail_an_asked_gate_and_pass_a_report(tmp_path: Path) -> None:
    record = _record(tmp_path, stored=500.0)
    assert main([record, "--max-residual-pct", "5", "--min-turn-ms", "999999999"]) == 1
    assert main([record, "--min-turn-ms", "999999999"]) == 0


def test_a_crashed_turn_is_skipped_unless_asked_for(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    timed = {**_generating_turn(stored=500.0), "harness_teardown_ms": 8500.0}
    record = _write(tmp_path, {**timed, "crashed": True}, timed)
    assert main([record]) == 0
    assert "skipped: 1 crashed" in capsys.readouterr().out
    assert main([record, "--include-crashed"]) == 0
    assert "pi               2" in capsys.readouterr().out


def test_a_turn_with_no_duration_is_untimed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    untimed = {**_generating_turn(stored=None), "duration_seconds": None}
    timed = {**_generating_turn(stored=500.0), "harness_teardown_ms": 8500.0}
    assert main([_write(tmp_path, untimed, timed)]) == 0
    assert "1 untimed" in capsys.readouterr().out


def test_an_unmeasured_generation_shows_as_residual(tmp_path: Path) -> None:
    turn = _generating_turn(stored=500.0)
    turn["harness_teardown_ms"] = 8500.0
    turn["messages"][0]["generation_duration_ms"] = None
    assert main([_write(tmp_path, turn), "--max-residual-pct", "5"]) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"commands": "ab"},
        {"commands": [None]},
        {"messages": {"a": 1}},
        {"messages": [1]},
        {"messages": [{"role": "assistant", "parent_tool_use_id": "x", "tool_use_ids": "t1"}]},
    ],
    ids=["commands-str", "command-null", "messages-dict", "message-int", "tool-use-ids-str"],
)
def test_a_turn_of_the_wrong_shape_is_invalid(tmp_path: Path, change: dict[str, Any]) -> None:
    assert main([_write(tmp_path, {**_generating_turn(stored=None), **change}), "--min-turn-ms", "0"]) == 1


def test_a_turn_that_is_not_an_object_is_invalid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([_write(tmp_path, "x", _generating_turn(stored=None)), "--min-turn-ms", "0"]) == 1
    assert "turn 0: the turn is not an object" in capsys.readouterr().err


def _fixture_turns() -> list[tuple[str, dict[str, Any]]]:
    turns: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(FIXTURE_RUNS.rglob("task.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        for index, turn in enumerate(record.get("iterations") or []):
            if isinstance(turn.get("tool_union_ms"), (int, float)):
                turns.append((f"{path.relative_to(FIXTURE_RUNS)}#{index}", turn))
    return turns


def test_the_recomputed_union_equals_the_stored_one_on_every_fixture_turn() -> None:
    turns = _fixture_turns()
    assert len(turns) >= 8, "an empty sweep would pass while proving nothing"
    disagree = [name for name, turn in turns if abs(_tool_ms(turn) - turn["tool_union_ms"]) > _UNION_TOLERANCE_MS]
    assert disagree == []

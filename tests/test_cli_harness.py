"""The shared CLI-harness helpers: token coercion and the process-table reaper.

The process-table parsers are fed fixture text, so both the ``/proc`` and the ``ps``
parser run on every platform.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from coder_eval.agents import _cli_harness
from coder_eval.agents._cli_harness import _descendants, _proc_table, _ps_table, coerce_token_count, kill_descendants


class _Warnings:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def __call__(self, message: str, /, *args: object) -> None:
        self.calls.append((message, args))


@pytest.mark.parametrize(
    ("value", "expected", "warns"),
    [
        (None, 0, False),
        (7, 7, False),
        (7.9, 7, False),
        ("12", 12, False),
        (True, 0, True),
        ([1], 0, True),
        ({"n": 1}, 0, True),
        ("twelve", 0, True),
        (float("nan"), 0, True),
        (json.loads("1e400"), 0, True),
        (json.loads("-Infinity"), 0, True),
    ],
)
def test_coerce_token_count(value: object, expected: int, warns: bool) -> None:
    warn = _Warnings()
    assert coerce_token_count(value, warn) == expected
    assert bool(warn.calls) is warns


def _stat_line(pid: int, comm: str, ppid: int, pgid: int) -> str:
    return f"{pid} ({comm}) S {ppid} {pgid} {pgid} 0 -1 4194560 0 0 0 0\n"


class TestProcTable:
    def test_parses_a_comm_with_spaces_and_parens(self, tmp_path: Path) -> None:
        for pid, comm, ppid, pgid in [(10, "a) b", 1, 10), (11, "sh", 10, 11), (12, "x (y)", 11, 11)]:
            (tmp_path / str(pid)).mkdir()
            (tmp_path / str(pid) / "stat").write_text(_stat_line(pid, comm, ppid, pgid), encoding="utf-8")
        assert _proc_table(tmp_path) == {10: (1, 10), 11: (10, 11), 12: (11, 11)}

    def test_skips_non_pid_unreadable_and_truncated_entries(self, tmp_path: Path) -> None:
        (tmp_path / "self").mkdir()
        (tmp_path / "self" / "stat").write_text(_stat_line(1, "init", 0, 1), encoding="utf-8")
        (tmp_path / "20").mkdir()
        (tmp_path / "21").mkdir()
        (tmp_path / "21" / "stat").write_text("21 (cut) S", encoding="utf-8")
        (tmp_path / "22").mkdir()
        (tmp_path / "22" / "stat").write_text("22 (bad) S x y", encoding="utf-8")
        (tmp_path / "23").mkdir()
        (tmp_path / "23" / "stat").write_text(_stat_line(23, "ok", 1, 23), encoding="utf-8")
        assert _proc_table(tmp_path) == {23: (1, 23)}


class TestPsTable:
    def test_parses_well_formed_lines_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out = "  10     1    10\n  11    10    11\nbad line here\n  12  11\n  13 x 13\n"
        monkeypatch.setattr(_cli_harness.shutil, "which", lambda _name: "/bin/ps")
        monkeypatch.setattr(
            _cli_harness.subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess(["ps"], 0, stdout=out)
        )
        assert _ps_table() == {10: (1, 10), 11: (10, 11)}

    def test_no_ps_is_an_empty_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_cli_harness.shutil, "which", lambda _name: None)
        assert _ps_table() == {}

    @pytest.mark.parametrize("error", [subprocess.TimeoutExpired("ps", 5.0), OSError("exec failed")])
    def test_a_failing_ps_is_an_empty_table(self, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
        def fail(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
            raise error

        monkeypatch.setattr(_cli_harness.shutil, "which", lambda _name: "/bin/ps")
        monkeypatch.setattr(_cli_harness.subprocess, "run", fail)
        assert _ps_table() == {}


def test_descendants_walk_the_tree_and_skip_unrelated_processes() -> None:
    table = {10: (1, 10), 11: (10, 11), 12: (11, 11), 13: (12, 13), 14: (99, 14), 15: (14, 14)}
    assert _descendants(10, table) == {11, 12, 13}


def test_descendants_terminate_on_a_ppid_cycle() -> None:
    table = {10: (12, 10), 11: (10, 11), 12: (11, 12)}
    assert _descendants(10, table) == {10, 11, 12}


@pytest.mark.skipif(os.name != "posix", reason="kill_descendants is POSIX-only by design")
class TestKillDescendants:
    @pytest.fixture
    def signals(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[int, int]]]:
        sent: dict[str, list[tuple[int, int]]] = {"kill": [], "killpg": []}
        monkeypatch.setattr(_cli_harness.os, "kill", lambda pid, sig: sent["kill"].append((pid, sig)))
        monkeypatch.setattr(_cli_harness.os, "killpg", lambda pgid, sig: sent["killpg"].append((pgid, sig)))
        return sent

    def test_a_late_fork_is_also_stopped_and_killed(
        self, monkeypatch: pytest.MonkeyPatch, signals: dict[str, list[tuple[int, int]]]
    ) -> None:
        root = 5000
        rounds = [
            {root: (1, root), 5001: (root, 5001)},
            {root: (1, root), 5001: (root, 5001), 5002: (5001, 5002)},
            {root: (1, root), 5001: (root, 5001), 5002: (5001, 5002)},
        ]
        monkeypatch.setattr(_cli_harness, "_process_table", lambda: rounds.pop(0))
        kill_descendants(root)
        assert {pid for pid, sig in signals["kill"] if sig == signal.SIGSTOP} == {5001, 5002}
        assert {pid for pid, sig in signals["kill"] if sig == signal.SIGKILL} == {5001, 5002}
        assert {pgid for pgid, _ in signals["killpg"]} == {5001, 5002}
        assert root not in {pid for pid, _ in signals["kill"]}

    def test_an_unreadable_table_warns_once(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, signals: dict[str, Any]
    ) -> None:
        _cli_harness._warn_unreadable_table.cache_clear()
        monkeypatch.setattr(_cli_harness, "_process_table", dict)
        kill_descendants(5000)
        kill_descendants(5000)
        assert sum("Cannot read the process table" in r.getMessage() for r in caplog.records) == 1
        assert signals == {"kill": [], "killpg": []}
        _cli_harness._warn_unreadable_table.cache_clear()

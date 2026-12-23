"""`run_async`: the first Ctrl-C cancels, a second one during a `finished` cleanup waits, a third ends.

Each case runs a child process that signals itself, because a SIGINT reaches the whole process
(ADR 0007).
"""

from __future__ import annotations

import ast
import signal
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

import coder_eval.cli
from coder_eval.cli.interrupts import FINISHING_NOTICE, run_async


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

CHILD = textwrap.dedent(
    """
    import asyncio, os, signal, sys, threading, time
    from pathlib import Path

    from coder_eval.cli.interrupts import run_async
    from coder_eval.kernel.cancel import finished

    signal.signal(signal.SIGINT, signal.default_int_handler)
    signals, marker, mode = int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    catches = mode != "raises"

    async def finalize() -> None:
        await asyncio.sleep(1.0)
        marker.write_text("done", encoding="utf-8")

    async def main() -> str:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await (finalize() if mode == "unguarded" else finished(finalize()))
            if not catches:
                raise
            return "interrupted, finalized"
        return "completed"

    def send() -> None:
        for _ in range(signals):
            time.sleep(0.3)
            os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=send, daemon=True).start()
    try:
        result = run_async(main())
    except KeyboardInterrupt:
        result = "KeyboardInterrupt"
    print(result)
    """
)


def _child(tmp_path: Path, signals: int, *, mode: str = "catches") -> tuple[str, str, bool]:
    marker = tmp_path / "finalized"
    done = subprocess.run(
        [sys.executable, "-I", "-c", CHILD, str(signals), str(marker), mode],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return done.stdout.strip(), done.stderr, marker.exists()


@pytest.mark.parametrize("signals", [1, 2], ids=["one-ctrl-c", "two-ctrl-c"])
def test_one_or_two_ctrl_c_let_the_cleanup_finish(tmp_path: Path, signals: int) -> None:
    result, stderr, finalized = _child(tmp_path, signals)
    assert (result, finalized) == ("interrupted, finalized", True), stderr
    assert stderr.count(FINISHING_NOTICE) == signals - 1


def test_a_third_ctrl_c_ends_the_process_before_the_cleanup(tmp_path: Path) -> None:
    result, stderr, finalized = _child(tmp_path, 3)
    assert (result, finalized) == ("KeyboardInterrupt", False), stderr


def test_a_main_task_that_ends_cancelled_is_a_keyboard_interrupt(tmp_path: Path) -> None:
    """As `asyncio.run` reports a Ctrl-C that cancelled its main task."""
    result, stderr, finalized = _child(tmp_path, 1, mode="raises")
    assert (result, finalized) == ("KeyboardInterrupt", True), stderr


def test_a_second_ctrl_c_when_no_cleanup_runs_ends_the_process(tmp_path: Path) -> None:
    """Only a `finished` work makes a second Ctrl-C wait."""
    result, stderr, finalized = _child(tmp_path, 2, mode="unguarded")
    assert (result, finalized) == ("KeyboardInterrupt", False), stderr
    assert FINISHING_NOTICE not in stderr


def test_off_the_main_thread_it_returns_the_result() -> None:
    async def answer() -> int:
        return 42

    results: list[int] = []
    worker = threading.Thread(target=lambda: results.append(run_async(answer())))
    worker.start()
    worker.join()
    assert results == [42]


def test_the_previous_handler_is_back_after_a_run() -> None:
    async def nothing() -> None:
        return None

    before = signal.getsignal(signal.SIGINT)
    run_async(nothing())
    assert signal.getsignal(signal.SIGINT) is before


def _starts_a_loop(source: str) -> bool:
    return any(
        (isinstance(node, ast.ImportFrom) and node.module == "asyncio" and any(a.name == "run" for a in node.names))
        or (
            isinstance(node, ast.Attribute)
            and node.attr == "run"
            and isinstance(node.value, ast.Name)
            and node.value.id == "asyncio"
        )
        for node in ast.walk(ast.parse(source))
    )


@pytest.mark.parametrize(
    ("source", "starts"),
    [
        ("import asyncio\nasyncio.run(main())", True),
        ("from asyncio import run\nrun(main())", True),
        ("run_async(main())", False),
        ("subprocess.run(argv, stdin=None)", False),
    ],
)
def test_the_loop_check_finds_both_spellings(source: str, starts: bool) -> None:
    assert _starts_a_loop(source) is starts


def test_only_run_async_starts_an_event_loop_in_the_cli() -> None:
    cli = Path(coder_eval.cli.__file__).parent
    offenders = [
        path.name
        for path in sorted(cli.rglob("*.py"))
        if path.name != "interrupts.py" and _starts_a_loop(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"start the event loop through cli.interrupts.run_async (ADR 0007): {offenders}"

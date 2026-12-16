"""Tool-shell reaping against real processes: a fake ``grok`` whose tool shell runs in its own session."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coder_eval.agents import grok_build_agent
from coder_eval.agents._cli_harness import kill_descendants
from coder_eval.errors import TurnTimeoutError
from tests._fixtures.golden_streams.grok_build_fixtures import KEY_ENV, OPERATOR_ENV, make_agent


pytestmark = pytest.mark.skipif(os.name != "posix", reason="process-tree teardown is POSIX-only by design")

# The tool shell mimics grok 1.0.112's `run_terminal_command`: its own session, with a
# background child, so killpg of the CLI's group cannot reach either.
_TOOL_SHELL = "sleep 60 & echo $!; wait"

_FAKE_GROK = f"""#!{sys.executable}
import json, os, subprocess, sys, time
if "--version" in sys.argv:
    print("grok 1.0.112 (fake)")
    sys.exit(0)
shell = subprocess.Popen(
    ["/bin/sh", "-c", {_TOOL_SHELL!r}],
    start_new_session=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
)
grandchild = shell.stdout.readline().strip().decode()
pidfile = os.environ["FAKE_GROK_PIDFILE"]
with open(pidfile + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(f"{{shell.pid}} {{grandchild}}")
os.replace(pidfile + ".tmp", pidfile)
print(json.dumps({{"type": "text", "text": "working"}}), flush=True)
time.sleep(60)
"""


def _gone(pid: int) -> bool:
    """Dead, or a zombie its (stopped-reaping) parent has not collected yet."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    stat = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, encoding="utf-8", check=False
    ).stdout.strip()
    return not stat or stat.startswith("Z")


def _assert_all_gone(pids: list[int], within: float = 3.0) -> None:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline and not all(_gone(p) for p in pids):
        time.sleep(0.05)
    alive = [p for p in pids if not _gone(p)]
    for pid in alive:
        os.kill(pid, 9)
    assert not alive, f"processes survived the teardown: {alive}"


@pytest.fixture
def fake_grok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "grok"
    script.write_text(_FAKE_GROK, encoding="utf-8")
    script.chmod(0o755)
    pidfile = tmp_path / "pids"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_GROK_PIDFILE", str(pidfile))
    monkeypatch.setenv(KEY_ENV, "sentinel-not-a-key")
    for name, value in OPERATOR_ENV.items():
        monkeypatch.setenv(name, value)
    return pidfile


def _tool_pids(pidfile: Path, within: float = 30.0) -> list[int]:
    deadline = time.monotonic() + within
    while not pidfile.exists():
        assert time.monotonic() < deadline, f"the fake CLI wrote no pidfile within {within:.0f}s"
        time.sleep(0.05)
    return [int(p) for p in pidfile.read_text(encoding="utf-8").split()]


class _JumpingClock:
    """``time`` for the agent module: jumps past any turn deadline once told to."""

    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.offset


async def test_timeout_reaps_a_tool_shell_in_its_own_session(
    tmp_path: Path, fake_grok: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _JumpingClock()
    monkeypatch.setattr(grok_build_agent, "time", clock)

    def expire_once_the_shell_runs() -> bool:
        # The fake CLI prints its first event only after it wrote the pidfile.
        clock.offset = 3600.0
        return False

    agent = make_agent()
    work = tmp_path / "work"
    work.mkdir()
    await agent.start(str(work))
    try:
        with pytest.raises(TurnTimeoutError):
            await agent.communicate("go", timeout=60, should_stop=expire_once_the_shell_runs)
        _assert_all_gone(_tool_pids(fake_grok))
    finally:
        await agent.stop()


async def test_should_stop_reaps_a_tool_shell_in_its_own_session(tmp_path: Path, fake_grok: Path) -> None:
    agent = make_agent()
    work = tmp_path / "work"
    work.mkdir()
    await agent.start(str(work))
    try:
        record = await agent.communicate("go", timeout=10, should_stop=lambda: True)
        assert record.crashed is False
        _assert_all_gone(_tool_pids(fake_grok))
    finally:
        await agent.stop()


def test_kill_descendants_spares_the_root_and_reaps_a_new_session_child(tmp_path: Path) -> None:
    script = tmp_path / "fake_cli.py"
    script.write_text(_FAKE_GROK, encoding="utf-8")
    pidfile = tmp_path / "pids"
    root = subprocess.Popen(
        [sys.executable, str(script)],
        env={**os.environ, "FAKE_GROK_PIDFILE": str(pidfile)},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert root.stdout is not None
        root.stdout.readline()

        kill_descendants(root.pid)

        _assert_all_gone(_tool_pids(pidfile))
        assert root.poll() is None
    finally:
        root.kill()
        root.wait()

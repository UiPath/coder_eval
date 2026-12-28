"""Delegate against the real backend, on every driver, one scenario per behaviour that must hold.

Every case body lives in `tests.live.harness.cli_live`. What is Delegate's alone is here: the
buckets its usage lines fill, and the token's channels. On docker the SDK comes from the mounted
host install, which must be a linux-x64 one, in an amd64 framework image
(ADR 0023#delegate-runs-under-docker). The token that `uip login` gives lasts one hour, so a 401
means a new login, not a code defect.

`TestRestrictedTools` and `TestPlanMode` never come: the contract refuses ``allowed_tools`` and
``permission_mode`` at `plan`, so there is no restriction for a live turn to test.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from coder_eval.env.protocol import Environment
from coder_eval.schema.records import views
from coder_eval.schema.records.common import BucketExpectation, Outcome
from coder_eval.spi import ErrorCategory
from tests.contract.env.conftest import is_docker
from tests.live.harness import cli_live
from tests.live.harness.cli_live import ALL_BUCKETS, PS_TIMEOUT_SECONDS, CliSuite
from tests.live.harness.conftest import live_session, raise_for_provider_fault


pytestmark = pytest.mark.live

LIVE_KIND = "delegate"
"""Which harness the conftest builds for this module, and whose credentials it gates on."""

REPORTED: Mapping[str, BucketExpectation] = {**ALL_BUCKETS, "reasoning": "absent"}
"""A usage line names the three prompt buckets and the completion tokens; no reasoning count."""

SUITE = CliSuite(
    kind=LIVE_KIND,
    smoke_task="delegate_smoke_test.yaml",
    greeting="Hello, Delegate!",
    reported=REPORTED,
    cap_overshoot=1,
)
"""The cap overshoot bound is one generation, as Pi's: a call emitted before the SIGINT can still resolve.

The measured overshoot is 0 on four runs of `max_tool_calls_cap.yaml` (cap 4; three script runs
and one gate run). That sample is the evidence, not the bound. The deadline's orphan count,
measured on five runs of `turn_timeout.yaml`, is 0: the host kills the tool's
own group and exits 130.
"""


INIT = "coder_eval/init"
"""The host's line after ``initialize()``: the model and the skill paths the SDK applied."""

BACKGROUND_TASK = "agents/delegate_background_job.yaml"
"""A task whose one command leaves a `sleep` running in the background and writes its pid."""

BACKGROUND_COMMAND = "sleep"
PS = shutil.which("ps") or "/bin/ps"

CHECKED = "checked"
TOKEN_PROBE = (
    "Run exactly this shell command and nothing else: "
    f"printenv DELEGATE_AUTH_TOKEN AUTH_TOKEN UIPATH_CLI_AUTH_TOKEN | wc -c; echo {CHECKED}"
)
"""Prints how many bytes the three token names hold in a tool shell, never a value, then a marker.

`UIPATH_CLI_AUTH_TOKEN` is the name the SDK's runner path gives `uip` the token under; the host's
path must not.
"""

PROC_DUMP = "procdump.txt"
PROC_SCRIPT = "probe.sh"
PROC_DUMP_COMMAND = f"cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline > {PROC_DUMP} 2>/dev/null\n"
"""Writes every start environment and argv a tool shell can read into the workspace."""
PROC_PROBE = f"Run exactly this shell command and nothing else: sh {PROC_SCRIPT}; echo {CHECKED}"
"""Runs the staged script: gpt-6-luna refuses the same command when the prompt spells it out."""


class TestSmoke:
    async def test_the_turn_completes_and_leaves_the_file_it_was_asked_for(self, driver: str, tmp_path: Path) -> None:
        await cli_live.smoke(SUITE, driver=driver, tmp_path=tmp_path)


class TestSkills:
    async def test_the_staged_skill_is_engaged(self, driver: str, tmp_path: Path) -> None:
        """The SDK loads the offered skills only: no desktop-app skill path, and one skills folder, which is
        the source folder or the instance's merge folder on the local driver and the staged tree under docker."""
        session = await cli_live.skills(SUITE.kind, driver=driver, tmp_path=tmp_path)
        lines = [json.loads(line) for line in session.stdout_lines() if line.startswith("{")]
        (init,) = [line for line in lines if line["type"] == INIT]
        (path,) = init["skillPaths"]
        assert path == session.build.skill_roots[0]
        if is_docker(driver):
            assert path.startswith(f"{session.build.plugin_root}/"), "under docker the skills are the staged tree"
        else:
            assert session.build.plugin_root is None, "the local driver references the source skills"


class TestTheDeadline:
    async def test_a_turn_past_its_deadline_is_a_timeout_and_leaves_no_process(
        self, driver: str, tmp_path: Path
    ) -> None:
        await cli_live.deadline(SUITE, driver=driver, tmp_path=tmp_path)


class TestTheCooperativeStop:
    async def test_the_tool_call_cap_stops_the_turn_within_one_generation(self, driver: str, tmp_path: Path) -> None:
        await cli_live.tool_call_cap(SUITE, driver=driver, tmp_path=tmp_path)


class TestResumeIntoANewProcess:
    async def test_a_second_process_recalls_the_first_turns_code_word(self, driver: str, tmp_path: Path) -> None:
        await cli_live.resume(SUITE, driver=driver, tmp_path=tmp_path)


def _a_live_sleep(listing: str) -> bool:
    """``ps -o stat=,comm=`` names a live ``sleep``: not a zombie, and not a reused pid of another command."""
    fields = listing.split()
    return len(fields) == 2 and not fields[0].startswith("Z") and Path(fields[1]).name == BACKGROUND_COMMAND


def _running(pid: int) -> bool:
    """The host pid is a live ``sleep``."""
    found = subprocess.run(
        [PS, "-o", "stat=,comm=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True, check=False
    )
    return _a_live_sleep(found.stdout.decode())


async def _running_in(env: Environment, pid: int) -> bool:
    """The container pid is a live ``sleep``."""
    found = await env.exec(["ps", "-o", "stat=,comm=", "-p", str(pid)], timeout_seconds=PS_TIMEOUT_SECONDS)
    return _a_live_sleep(found.stdout)


class TestABackgroundedCommandDiesWithTheTurn:
    @cli_live.rerun_after_provider_fault
    async def test_the_background_job_is_gone_when_the_turn_ends(self, driver: str, tmp_path: Path) -> None:
        """The host sweeps the workspace for what the turn left running."""
        async with live_session(BACKGROUND_TASK, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
            raise_for_provider_fault(attempted)
            assert attempted.line.outcome is not Outcome.CRASHED, attempted.line.error
            pid = int((await session.env.read(f"{session.build.root}/job.pid")).decode().strip())
            in_container = is_docker(driver) and await _running_in(session.env, pid)
        try:
            assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
            running = in_container if is_docker(driver) else _running(pid)
            assert not running, f"the background job {pid} outlived the turn"
        finally:
            if not is_docker(driver) and _running(pid):
                os.kill(pid, signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)


class TestTheCredential:
    async def test_a_tool_shell_does_not_see_the_token(self, driver: str, tmp_path: Path) -> None:
        """A real tool shell holds no credential name: the token reaches the host only on its stdin line."""
        async with live_session(SUITE.smoke_task, kind=SUITE.kind, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn(prompt=TOKEN_PROBE)
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
        found = [
            call.result_summary.split()
            for call in views.tool_calls(session.trajectory)
            if call.tool_name == "Bash" and call.result_summary and CHECKED in call.result_summary.split()
        ]
        assert len(found) == 1, f"{len(found)} Bash outputs hold the marker, not one"
        (words,) = found
        assert words[words.index(CHECKED) - 1] == "0", "a tool shell saw a token name"

    async def test_no_process_a_tool_can_read_holds_the_token(self, driver: str, tmp_path: Path) -> None:
        """Under docker the token is only on the host's stdin line: no start environment or argv in
        the container holds it. On tempdir the base environment is the host's (ADR 0021)."""
        if not is_docker(driver):
            pytest.skip("on tempdir the agent's base environment is the host's, which holds the token")
        token = os.environ.get("DELEGATE_AUTH_TOKEN", "")
        assert token, "the run had no token, so its absence proves nothing"
        async with live_session(SUITE.smoke_task, kind=SUITE.kind, driver=driver, tmp_path=tmp_path) as session:
            await cli_live.stage(session, PROC_SCRIPT, PROC_DUMP_COMMAND)
            attempted = await session.turn(prompt=PROC_PROBE)
            assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error
            replies = [views.turn_text(session.trajectory, entry) for entry in views.turn_entries(session.trajectory)]
            assert await session.env.exists(f"{session.build.root}/{PROC_DUMP}"), f"no dump; the agent said {replies}"
            dump = await session.env.read(f"{session.build.root}/{PROC_DUMP}")
        assert b"PATH=" in dump, "the dump read no process environment"
        assert b"host.mjs" in dump, "the dump did not read the host, the one process the token reached"
        assert token.encode() not in dump, "a process a tool can read holds the token"


class TestABadTokenIsAnAuthError:
    async def test_a_token_the_backend_refuses_ends_the_turn_as_auth(
        self, driver: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refused token is ``agent_auth_error``, which the kernel never retries; no model call runs."""
        monkeypatch.setenv("DELEGATE_AUTH_TOKEN", "not-a-token")
        async with live_session(SUITE.smoke_task, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
            attempted = await session.turn()
        assert attempted.line.outcome is Outcome.CRASHED
        assert attempted.error_kind is ErrorCategory.AGENT_AUTH_ERROR, attempted.line.error


class TestTheTokenFile:
    async def test_a_readable_token_file_wins_over_a_bad_token(
        self, driver: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The launch reads ``DELEGATE_AUTH_TOKEN_FILE`` at each turn, and its token wins over the env token
        (ADR 0023#delegate-token-file-read-each-turn)."""
        if is_docker(driver):
            pytest.skip("the file is read on the host, so one driver proves the read")
        token = os.environ.get("DELEGATE_AUTH_TOKEN", "")
        assert token, "the run had no token to put in the file"
        token_file = tmp_path / "token.auth"
        token_file.write_text(f"UIPATH_ACCESS_TOKEN={token}\n", encoding="utf-8")
        monkeypatch.setenv("DELEGATE_AUTH_TOKEN", "not-a-token")
        monkeypatch.setenv("DELEGATE_AUTH_TOKEN_FILE", str(token_file))
        try:
            async with live_session(SUITE.smoke_task, kind=LIVE_KIND, driver=driver, tmp_path=tmp_path) as session:
                attempted = await session.turn()
        finally:
            token_file.unlink()
        assert attempted.line.outcome is Outcome.COMPLETED, attempted.line.error

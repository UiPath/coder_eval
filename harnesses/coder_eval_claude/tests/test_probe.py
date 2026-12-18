"""What `open()` records as the harness version, read from the CLI inside the environment.

``claude --version`` prints ``2.1.278 (Claude Code)``, and the contract's `version_range`
compares the numbers. The probe reduces the line to them, so the record and the range agree and
a CLI that answers something else is still recorded verbatim.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.testing.conformance import conformance_environment, write_fake_cli
from coder_eval_claude.harness import ClaudeHarness


async def probed(root: Path, *, answer: str, exit_code: int = 0) -> str | None:
    directory = root / "fake-bin"
    write_fake_cli(directory, "claude", body="pass", version=answer, version_exit=exit_code)
    async with conformance_environment(root, task_id="plugin/claude-probe") as environment:
        return await ClaudeHarness().probe(environment, path_prepend=[str(directory)])


async def test_the_version_line_is_reduced_to_its_numbers(tmp_path: Path) -> None:
    assert await probed(tmp_path, answer="2.1.278 (Claude Code)") == "2.1.278"


async def test_an_answer_with_no_numbers_is_recorded_verbatim(tmp_path: Path) -> None:
    assert await probed(tmp_path, answer="unknown build") == "unknown build"


async def test_a_cli_that_fails_its_version_call_has_no_version(tmp_path: Path) -> None:
    assert await probed(tmp_path, answer="2.1.278", exit_code=3) is None


@pytest.mark.skipif(
    os.name == "nt",
    reason="CreateProcess also searches the parent's PATH and System32 (ADR 0010#windows-program-found-on), "
    "and the runner has claude installed",
)
async def test_no_cli_at_all_has_no_version(tmp_path: Path) -> None:
    async with conformance_environment(tmp_path, task_id="plugin/claude-probe") as environment:
        assert await ClaudeHarness().probe(environment) is None


@pytest.mark.parametrize(("version", "inside"), [("2.0.0", True), ("2.1.278", True), ("1.9.9", False)])
def test_the_contract_admits_what_the_decoder_was_written_against(version: str, inside: bool) -> None:
    window = ClaudeHarness.contract.version_range
    assert window is not None
    assert window.contains(version) is inside

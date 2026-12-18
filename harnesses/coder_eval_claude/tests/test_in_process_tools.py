"""The in-process tool relay: the handler runs in this process while the CLI calls it in the environment.

A spec that carries an `InProcessTool` names the relayed SDK server in its options; the adapter's
proxy relays each call to the host, whose answer the CLI reads back. The capture semantics of the
judge's verdict tool belong to `tests/unit/grading/test_agent_judge.py`, beside the capture.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from conformance_body import RELAY_BODY, RELAYED_MARKER, RELAYED_TOOL

from coder_eval.spi import InProcessTool, Outcome
from coder_eval.testing.conformance import (
    RunnerBudgets,
    conformance_environment,
    conformance_spec,
    require_audit,
    run_conformance,
    write_fake_cli,
)
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.contract import EXECUTABLE, SERVER_NAME
from coder_eval_claude.harness import ClaudeHarness


FAKE_VERSION = "2.1.278 (Claude Code)"


def test_the_harness_hosts_in_process_tools() -> None:
    assert ClaudeHarness.hosts_in_process_tools is True


async def test_a_call_runs_the_handler_here_and_the_cli_reads_its_text(tmp_path: Path, echo: InProcessTool) -> None:
    seen: list[Mapping[str, Any]] = []

    async def recorded(arguments: Mapping[str, Any]) -> str:
        seen.append(dict(arguments))
        return await echo.handler(arguments)

    fake_dir = tmp_path / "fake-bin"
    write_fake_cli(fake_dir, EXECUTABLE, body=RELAY_BODY, version=FAKE_VERSION)
    config = ClaudeCodeAgentConfig(type="claude-code", allowed_tools=[f"mcp__{SERVER_NAME}__{RELAYED_TOOL}"])
    async with conformance_environment(tmp_path, task_id="plugin/claude", harness=ClaudeHarness) as environment:
        spec = conformance_spec(
            config,
            workspace_cwd=str(environment.workspace_root),
            in_process_tools=(InProcessTool(echo.spec, recorded),),
        )
        result = await run_conformance(
            ClaudeHarness(), spec, env=environment, fake_dir=fake_dir, budgets=RunnerBudgets()
        )

    assert result.attempt.line.outcome is Outcome.COMPLETED, result.attempt.line.error
    assert seen == [{"marker": RELAYED_MARKER}], "the handler ran in this process"
    replies = [json.loads(text) for text in require_audit(result).stdin.splitlines() if "mcp_response" in text]
    called = replies[-1]["response"]["response"]["mcp_response"]["result"]
    assert called["content"] == [{"type": "text", "text": f"echo {RELAYED_MARKER}"}]

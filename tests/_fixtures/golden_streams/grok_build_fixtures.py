"""Grok Build golden-master scenarios: recorded ``grok`` streaming-json lines + a runner.

The agent shells out to ``grok --output-format streaming-json`` and reduces its
newline-delimited JSON, so a scenario is an ordered list of event LINES and the
driver is a fake process that replays them. The fakes and line helpers live HERE
and are imported back into ``test_grok_build_agent`` — one definition, two
consumers.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from coder_eval.agents.grok_build_agent import GrokBuildAgent
from coder_eval.errors import AgentCrashError
from coder_eval.models import GROK_ENDPOINTS_ENV, GrokBuildAgentConfig


_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
HAPPY_STREAM = (_FIXTURES / "grok_build_happy_stream.jsonl").read_text(encoding="utf-8").splitlines()
SUBAGENT_STREAM = (_FIXTURES / "grok_build_subagent_stream.jsonl").read_text(encoding="utf-8").splitlines()

# Every real stream opens with this housekeeping line, so a drift scenario must too.
AVAILABLE_COMMANDS = HAPPY_STREAM[0]

KEY_ENV = "GROK_BUILD_TEST_KEY"
FIXTURE_HOST = "example-resource.openai.azure.com"
OPERATOR_ENV = {
    GROK_ENDPOINTS_ENV: f"{FIXTURE_HOST}={KEY_ENV},bedrock-runtime.us-east-2.amazonaws.com={KEY_ENV}",
}
VERSION_LINE = b"grok 1.0.112 (87734434fd21)\n"


def usage_line(inp: int, out: int, *, cache_read: int = 0, reasoning: int = 0) -> str:
    return json.dumps(
        {
            "type": "usage",
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": 0,
                "reasoning_tokens": reasoning,
            },
        }
    )


def text_line(data: str) -> str:
    return json.dumps({"type": "text", "data": data})


def tool_call_line(call_id: str, name: str, raw_input: dict[str, Any]) -> str:
    return json.dumps(
        {"type": "tool_call", "toolCallId": call_id, "toolName": name, "status": "pending", "rawInput": raw_input}
    )


def tool_done_line(call_id: str, text: str, *, exit_code: int | None = None) -> str:
    raw = None if exit_code is None else {"type": "Bash", "output_for_prompt": text, "exit_code": exit_code}
    return json.dumps(
        {
            "type": "tool_call_update",
            "toolCallId": call_id,
            "status": "completed",
            "content": [{"type": "content", "content": {"type": "text", "text": text}}],
            "rawOutput": raw,
        }
    )


def end_line(stop_reason: str = "end_turn", usage: dict[str, int] | None = None) -> str:
    obj: dict[str, Any] = {"type": "end", "stopReason": stop_reason}
    if usage is not None:
        obj["usage"] = usage
    return json.dumps(obj)


def error_line(message: str) -> str:
    return json.dumps({"type": "error", "message": message})


def nested_error_line(message: str, *, http_status: int | None = None, error_kind: str | None = None) -> str:
    """The real ``error`` line shape: ``Internal error: `` followed by a pretty-printed JSON object."""
    inner: dict[str, Any] = {"message": message}
    if http_status is not None:
        inner["http_status"] = http_status
    if error_kind is not None:
        inner["error_kind"] = error_kind
    return error_line("Internal error: " + json.dumps(inner, indent=2))


class FakeProcess:
    """Replays ``lines`` on stdout, then exits with ``returncode``; a fresh one answers ``--version``."""

    def __init__(self, lines: list[str], returncode: int = 0, stderr: bytes = b"") -> None:
        self._lines = [f"{line}\n".encode() for line in lines]
        self.returncode: int | None = None
        self._final_returncode = returncode
        self._stderr = stderr
        self.pid = 4343
        self.terminated = False
        self.killed = False
        self.stdout = self
        self.stderr = self

    async def communicate(self) -> tuple[bytes, bytes]:
        self.returncode = 0
        return VERSION_LINE, b""

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        self.returncode = self._final_returncode
        return b""

    async def read(self) -> bytes:
        return self._stderr

    async def wait(self) -> int:
        self.returncode = self._final_returncode
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = self._final_returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = self._final_returncode


class RunningProcess(FakeProcess):
    """A process that stays alive until it is explicitly terminated or killed."""

    def __init__(self, lines: list[str], **kwargs: Any) -> None:
        super().__init__(lines, **kwargs)
        self._exited = asyncio.Event()

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        await self._exited.wait()
        return b""

    async def wait(self) -> int:
        await self._exited.wait()
        self.returncode = self._final_returncode
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self._exited.set()

    def kill(self) -> None:
        self.killed = True
        self._exited.set()


def make_agent(**overrides: Any) -> GrokBuildAgent:
    fields: dict[str, Any] = {
        "type": "grok-build",
        "model": "grok-4.7",
        "base_url": f"https://{FIXTURE_HOST}/openai/v1",
        "api_key_env": KEY_ENV,
        "sdk_options": {"effort": "low"},
    }
    fields.update(overrides)
    return GrokBuildAgent(GrokBuildAgentConfig(**fields), task_id="t1")


@dataclass
class GrokBuildScenario:
    """One recorded CLI event stream; ``expects`` names the exception it must raise."""

    name: str
    lines: list[str]
    returncode: int = 0
    expects: type[BaseException] | None = None


async def run_grok_build_scenario(scenario: GrokBuildScenario, working_dir: str) -> dict[str, Any]:
    """Replay one scenario and return the resulting record as a plain dump."""
    import pytest

    proc = FakeProcess(scenario.lines, returncode=scenario.returncode)

    async def fake_exec(*argv: str, **_kwargs: Any) -> FakeProcess:
        return FakeProcess([]) if "--version" in argv else proc

    agent = make_agent()
    with (
        patch.object(asyncio, "create_subprocess_exec", fake_exec),
        patch("shutil.which", lambda _name: "/usr/local/bin/grok"),
        patch.object(os, "killpg", lambda _pgid, _sig: None, create=True),
        patch("coder_eval.agents.grok_build_agent.kill_descendants", lambda _pid: None),
        patch.dict(os.environ, {KEY_ENV: "sentinel-not-a-key", **OPERATOR_ENV}),
    ):
        await agent.start(working_dir)
        try:
            if scenario.expects is not None:
                with pytest.raises(scenario.expects):
                    await agent.communicate("do it", max_turns=5)
                record = agent.pending_turn
                assert record is not None, f"{scenario.name}: pending_turn was not set on the failure path"
            else:
                record = await agent.communicate("do it", max_turns=5)
        finally:
            await agent.stop()
    return record.model_dump(mode="json")


def _build_catalogue() -> list[GrokBuildScenario]:
    return [
        GrokBuildScenario(name="a_tool_calls_resolved", lines=list(HAPPY_STREAM)),
        GrokBuildScenario(name="b_sub_agent", lines=list(SUBAGENT_STREAM)),
        GrokBuildScenario(
            name="c_max_turns",
            lines=[
                usage_line(41, 124, cache_read=7606, reasoning=26),
                tool_call_line("call_1", "run_terminal_command", {"command": "ls"}),
                tool_done_line("call_1", "main.py", exit_code=0),
                json.dumps({"type": "max_turns_reached"}),
                end_line(
                    "max_turn_requests",
                    {
                        "input_tokens": 41,
                        "output_tokens": 124,
                        "cache_read_input_tokens": 7606,
                        "cache_creation_input_tokens": 0,
                        "reasoning_tokens": 26,
                    },
                ),
            ],
            returncode=1,
        ),
        GrokBuildScenario(
            name="d_error",
            lines=[error_line('Internal error: {"message": "Unauthorized (401)", "http_status": 401}')],
            returncode=1,
            expects=AgentCrashError,
        ),
        GrokBuildScenario(
            name="e_drift",
            lines=[AVAILABLE_COMMANDS, json.dumps({"type": "brand_new_event"})],
            expects=AgentCrashError,
        ),
    ]


GROK_BUILD_SCENARIOS: list[GrokBuildScenario] = _build_catalogue()

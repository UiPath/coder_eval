"""A harness kind that hosts an in-process tool and calls it: what the agent judge's tests run.

Its adapter (`judge_adapter.py`) only waits for the host's ``close``. `during` plays the script
the test wrote on the host: some tool calls, the verdict calls through the handler it was handed
on `LaunchSpec.in_process_tools`, a final reply, or a crash. The `LaunchSpec` it received is kept
so a test can read the security floor off it, and what it saw of the reference that the prompt
names is kept beside it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field

import coder_eval_adapter
from coder_eval.env.protocol import AdapterFiles
from coder_eval.harness.base import Harness, adapter_files_of
from coder_eval.spi import (
    SPI_VERSION,
    AdapterHarness,
    AdapterLaunch,
    AdapterTurn,
    AttemptOutcome,
    BaseAgentConfig,
    CostReported,
    Environment,
    Fact,
    FactBlock,
    GenerationEnded,
    HarnessContract,
    HarnessLine,
    InProcessTool,
    LaunchSpec,
    ModelTurnStarted,
    SettingSource,
    SystemPromptMode,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    Usage,
)
from coder_eval.spi import Block as RecordBlock
from tests.unit.harness.fake_harness import NoModeConfig, fake_contract


JUDGE_KIND = "fake-judge-kind"
JUDGE_LOGIN = "FAKE_JUDGE_API_KEY"
"""The one credential variable the fake judge kind declares, so the judge environment keeps it."""

REFERENCE_AT = re.compile(r"a complete reference is at `(?P<path>[^`]+)/`")
"""The path of the staged reference, as the judge's user message names it."""


class FakeJudgeConfig(NoModeConfig):
    """The fields the judge's floor forces, as the Claude config declares them."""

    type: Literal["fake-judge-kind"] = "fake-judge-kind"  # type: ignore[assignment]
    system_prompt_mode: SystemPromptMode = "append"
    sdk_options: dict[str, Any] = Field(default_factory=dict)
    setting_sources: list[SettingSource] | None = None


@dataclass
class ScriptedCall:
    tool: str = "Bash"
    args: dict[str, Any] = field(default_factory=dict)
    output: str | None = "ok"


@dataclass
class JudgeScript:
    """What the next judge turn does. A test sets it on the class before the executor runs."""

    verdicts: list[Mapping[str, Any]] = field(default_factory=list)
    calls: list[ScriptedCall] = field(default_factory=list)
    final_reply: str = "Verdict submitted."
    crash: str | None = None
    crash_once: bool = False
    """Whether only the first session crashes."""
    usage: Usage = field(default_factory=lambda: Usage(uncached_input=120, output=30))
    cost_usd: float | None = None
    """What the vendor says the turn cost; ``None`` when it says nothing."""
    hold: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    """Set once `during` is inside the turn, for a test that cancels the check mid-turn."""
    received: list[LaunchSpec] = field(default_factory=list)
    handler_replies: list[str] = field(default_factory=list)
    seen_files: list[str] = field(default_factory=list)
    """Every path under the judge's working directory when the turn ran, links included."""
    seen_reference: list[str] = field(default_factory=list)
    """Every path under the reference that the prompt names, when the turn ran."""
    reference_is_dir: bool | None = None
    """Whether the reference that the prompt names is a directory; ``None`` when it names none."""
    reference_writable: bool | None = None
    """Whether the judge can write a file of that reference; ``None`` when the prompt names none."""


class _JudgeDecoder:
    """One stored notification to one fact; `finish` closes a turn the stream left open."""

    def __init__(self) -> None:
        self._ended_turn = False

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        if line.src != "stdout" or not line.line.startswith("{"):
            return ()
        message = json.loads(line.line)
        fact = _decode(str(message.get("method")), message.get("params") or {})
        if fact is None:
            return ()
        self._ended_turn = self._ended_turn or isinstance(fact, TurnEnded)
        return (fact,)

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        ended = self._ended_turn
        self._ended_turn = False
        return () if ended else (TurnEnded(stop_reason=outcome.value.lower()),)


class FakeJudgeHarness(AdapterHarness[_JudgeDecoder]):
    """An adapter kind whose vendor "client" is this class's own `during`."""

    kind: ClassVar[str] = JUDGE_KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = fake_contract(
        sdk_package="coder-eval", stall_seconds=None, credential_variables=(JUDGE_LOGIN,)
    )
    config_model: ClassVar[type[BaseAgentConfig]] = FakeJudgeConfig
    hosts_in_process_tools: ClassVar[bool] = True
    script: ClassVar[JudgeScript] = JudgeScript()

    def __init__(self) -> None:
        super().__init__(_JudgeDecoder())
        self._tools: Sequence[InProcessTool] = ()

    async def probe(self, env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
        return None

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        self.script.received.append(spec)
        self._tools = spec.in_process_tools
        return AdapterLaunch(request={})

    async def during(self, turn: AdapterTurn) -> None:
        self.script.seen_files = _listing(turn.spec.workspace_cwd)
        if (named := REFERENCE_AT.search(turn.spec.prompt)) is not None:
            _look_at_reference(self.script, named["path"])
        self.script.started.set()
        if self.script.hold is not None:
            await self.script.hold.wait()
        turn.notify({"method": "turn_started"})
        for index, call in enumerate(self.script.calls):
            turn.notify({"method": "tool_start", "params": {"id": f"c{index}", "tool": call.tool, "args": call.args}})
            turn.notify({"method": "tool_end", "params": {"id": f"c{index}", "output": call.output}})
        for arguments in self.script.verdicts:
            self.script.handler_replies.append(await self._submit(arguments))
        if self.script.crash is not None:
            reason = self.script.crash
            if self.script.crash_once:
                self.script.crash = None
            raise RuntimeError(reason)
        reply = {"text": self.script.final_reply, **self.script.usage.model_dump()}
        turn.notify({"method": "gen_end", "params": reply})
        if self.script.cost_usd is not None:
            turn.notify({"method": "cost", "params": {"usd": self.script.cost_usd}})
        turn.notify({"method": "turn_end"})
        await turn.close()

    async def _submit(self, arguments: Mapping[str, Any]) -> str:
        (tool,) = [tool for tool in self._tools if tool.spec.name == "submit_verdict"]
        return await tool.handler(arguments)


JUDGE_ADAPTER = AdapterFiles(Path(coder_eval_adapter.__file__).parent, Path(__file__).with_name("judge_adapter.py"))
"""What the judge's environment runs for this kind: the host's protocol package and `judge_adapter.py`."""


def judge_adapter_files(harness: type[Harness]) -> AdapterFiles | None:
    """`adapter_files_of`, with `JUDGE_ADAPTER` for this kind, whose root package (`tests`) ships no adapter."""
    return JUDGE_ADAPTER if issubclass(harness, FakeJudgeHarness) else adapter_files_of(harness)


def _look_at_reference(script: JudgeScript, reference: str) -> None:
    script.reference_is_dir = Path(reference).is_dir()
    script.seen_reference = _listing(reference)
    script.reference_writable = any(os.access(Path(reference, name), os.W_OK) for name in script.seen_reference)


def _listing(root: str) -> list[str]:
    base = Path(root)
    found: list[str] = []
    for directory, dirnames, filenames in os.walk(base):
        here = Path(directory)
        links = [name for name in dirnames if (here / name).is_symlink()]
        dirnames[:] = [name for name in dirnames if name not in links]
        found.extend((here / name).relative_to(base).as_posix() for name in (*links, *filenames))
    return sorted(found)


def _decode(method: str, params: Mapping[str, Any]) -> Fact | None:
    match method:
        case "turn_started":
            return ModelTurnStarted(turn_id="judge-turn")
        case "tool_start":
            return ToolStarted(
                call_id=str(params["id"]), canonical=params["tool"], native=params["tool"], args=dict(params["args"])
            )
        case "tool_end":
            return ToolEnded(call_id=str(params["id"]), status="success", output=params.get("output"))
        case "gen_end":
            usage = Usage(uncached_input=params.get("uncached_input"), output=params.get("output"))
            block = FactBlock(RecordBlock(kind="text", sequence=0), str(params.get("text", "")))
            return GenerationEnded(message_id="m-judge", blocks=(block,), usage_delta=usage)
        case "cost":
            return CostReported(usd=params["usd"])
        case "turn_end":
            return TurnEnded(stop_reason="end_turn")
    return None

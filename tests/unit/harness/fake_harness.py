"""A third-party harness the registry tests discover through a hand-built entry point.

It stands in for a package outside this repository: its own kind name, its own config field and
nothing the core knows about, so "a plugin needs no edit to `coder_eval`" is actually exercised.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from typing import ClassVar, Literal, get_args

from pydantic import Field

from coder_eval.spi import (
    SPI_VERSION,
    AgentErrorCategory,
    Applied,
    AttemptOutcome,
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    CostReported,
    Enforcement,
    ErrorCategory,
    Fact,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessContract,
    HarnessError,
    HarnessLine,
    LaunchSpec,
    ModelTurnStarted,
    PermissionMode,
    ProviderRetried,
    ProviderRetry,
    SessionId,
    SubagentStarted,
    TimingBasis,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    Usage,
    UsageGranularity,
    VersionRange,
)


DEMO_KIND = "byoa-demo"
"""The kind the fake entry point registers. Never a name `coder_eval` knows."""


class NoModeConfig(BaseAgentConfig):
    """The base of every fake config whose contract honours no ``permission_mode``, as registration requires."""

    permission_mode: PermissionMode | None = Field(default=None, description="No mode: the fake reads none.")


class DemoAgentConfig(NoModeConfig):
    """The demo harness's own ``agent:`` block, with one field no built-in kind has."""

    type: Literal["byoa-demo"]  # type: ignore[assignment]

    demo_label: str = Field(default="demo", description="A plugin-only field, for the -D override test.")


class _NoFacts:
    """A decoder that reads nothing, for a harness that runs nothing."""

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        del line
        return ()

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        del outcome
        return ()


class DemoHarness(CliHarness[_NoFacts]):
    """A conforming third-party harness that runs nothing."""

    kind: ClassVar[str] = DEMO_KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = HarnessContract(
        system_prompt=Enforcement.UNSUPPORTED,
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=Enforcement.UNSUPPORTED,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=True,
        reports_cost=False,
        honours_route=True,
        usage_granularity=UsageGranularity.STEP,
        timing_basis=TimingBasis.TURN_CLOCK,
        stall_seconds=None,
    )
    config_model: ClassVar[type[BaseAgentConfig]] = DemoAgentConfig

    def __init__(self) -> None:
        super().__init__(_NoFacts())

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        del spec
        return None


class OtherHarness(DemoHarness):
    """A second, distinct class claiming the demo kind, so the shadow refusal has a subject."""


SECOND_KIND = "byoa-second"
"""A second third-party kind, so a group can hold one good entry point beside a bad one."""


class SecondAgentConfig(NoModeConfig):
    """The second demo harness's own ``agent:`` block."""

    type: Literal["byoa-second"]  # type: ignore[assignment]


class SecondHarness(DemoHarness):
    """A conforming harness for :data:`SECOND_KIND`, identical to the demo one otherwise."""

    kind: ClassVar[str] = SECOND_KIND
    config_model: ClassVar[type[BaseAgentConfig]] = SecondAgentConfig


FAKE_KIND = "fake-cli-kind"
"""The kind the runner's own suites drive. Never a name `coder_eval` ships."""

FAKE_EXECUTABLE = "fake-cli"
"""What `FakeHarness.launch` spawns, resolved through the fake directory on `path_prepend`."""

FAKE_VERSION = "1.2.3"

LATE_WRITE_SECONDS = 1.0
"""How long `hang_then_write` waits before it writes ``late.txt``: longer than a Windows ``taskkill``
takes, so a child killed at once never writes it."""

WINDOWS_START_SECONDS = 2.0 if os.name == "nt" else 0.0
"""What a Windows host adds to a bound that a fake's turn or kill must meet: the launcher ``.exe``
and its Python start, and each ``taskkill.exe`` start, about 0.5 s each on a loaded runner."""


class FakeAgentConfig(NoModeConfig):
    """The fake harness's own ``agent:`` block."""

    type: Literal["fake-cli-kind"] = "fake-cli-kind"  # type: ignore[assignment]


def fake_contract(
    *,
    stall_seconds: int | None = 1,
    empty_turn_exempt: bool = False,
    version_range: VersionRange | None = None,
    granularity: UsageGranularity = UsageGranularity.STEP,
    sdk_package: str | None = None,
    session_resume: bool = False,
    credential_variables: tuple[str, ...] = (),
) -> HarnessContract:
    """A contract that honours no agent field and reads the route, so a scenario is about the runner and
    not about a field."""
    return HarnessContract(
        system_prompt=Enforcement.UNSUPPORTED,
        plugin_skills=Enforcement.UNSUPPORTED,
        permission_mode=Enforcement.UNSUPPORTED,
        allowed_tools=Enforcement.UNSUPPORTED,
        disallowed_tools=Enforcement.UNSUPPORTED,
        cooperative_stop=True,
        reports_cost=False,
        honours_route=True,
        usage_granularity=granularity,
        timing_basis=TimingBasis.TURN_CLOCK,
        stall_seconds=stall_seconds,
        empty_turn_exempt=empty_turn_exempt,
        version_range=version_range,
        sdk_package=sdk_package,
        session_resume=session_resume,
        credential_variables=credential_variables,
    )


class FakeDecoder:
    """One JSON event per stdout line; a `result` event closes the turn, and `finish` closes one it did not."""

    def __init__(self, *, finish_ends_the_turn: bool = True) -> None:
        self.finish_ends_the_turn = finish_ends_the_turn
        self.ended_turn = False
        self.finish_outcomes: list[AttemptOutcome] = []

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        if line.src != "stdout" or not line.line.startswith("{"):
            return ()
        event = json.loads(line.line)
        if event.get("ev") == "result":
            self.ended_turn = True
            return _result(event)
        fact = _FACT_OF.get(str(event.get("ev")))
        if fact is None:
            return ()
        produced = fact(event)
        self.ended_turn = self.ended_turn or isinstance(produced, TurnEnded)
        return (produced,)

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        """A `TurnEnded` labelled ``outcome`` when the stream carried none, unless told to add nothing."""
        self.finish_outcomes.append(outcome)
        ended = self.ended_turn
        self.ended_turn = False
        return () if ended or not self.finish_ends_the_turn else (TurnEnded(stop_reason=outcome.value.lower()),)


class NotificationFakeDecoder(FakeDecoder):
    """One stored notification (``method`` and ``params``) to one fact, which is what a replay reads back."""

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        if line.src != "stdout" or not line.line.startswith("{"):
            return ()
        message = json.loads(line.line)
        fact = _FACT_OF.get(str(message.get("method")))
        if fact is None:
            return ()
        produced = fact(message.get("params") or {})
        self.ended_turn = self.ended_turn or isinstance(produced, TurnEnded)
        return (produced,)


class _FakeState:
    """What every fake shares, whichever base it builds on: its kind, its config and its launch knobs.

    It sits before the base in each fake's bases, so its ``__init__`` hands the base the decoder.
    """

    kind: ClassVar[str] = FAKE_KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = fake_contract()
    config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig
    executable: ClassVar[str | None] = FAKE_EXECUTABLE

    def __init__(
        self,
        *,
        stdin: bytes | None = None,
        credentials: Mapping[str, str] | None = None,
        config_files: tuple[tuple[str, bytes], ...] = (),
        env: Mapping[str, str] | None = None,
        launch_raises: bool = False,
        decoder: FakeDecoder | None = None,
    ) -> None:
        self.stdin = stdin
        self.credentials = credentials
        self.config_files = config_files
        self.env = dict(env or {})
        self.launch_raises = launch_raises
        super().__init__(decoder or FakeDecoder())  # type: ignore[call-arg]

    def _refuse_if_told(self) -> None:
        if self.launch_raises:
            raise RuntimeError("this harness refuses to build a launch")


class FakeHarness(_FakeState, CliHarness[FakeDecoder]):
    """A `cli` harness whose child is a generated fake and whose decoder reads one JSON line.

    Every scenario is a body in :data:`BODIES`; the harness itself is the same in all of them, so
    a test changes the child rather than the harness.
    """

    def __init__(
        self,
        *,
        stdin: bytes | None = None,
        credentials: Mapping[str, str] | None = None,
        config_files: tuple[tuple[str, bytes], ...] = (),
        env: Mapping[str, str] | None = None,
        launch_raises: bool = False,
        finish_ends_the_turn: bool = True,
    ) -> None:
        super().__init__(
            stdin=stdin,
            credentials=credentials,
            config_files=config_files,
            env=env,
            launch_raises=launch_raises,
            decoder=FakeDecoder(finish_ends_the_turn=finish_ends_the_turn),
        )

    @property
    def finish_outcomes(self) -> list[AttemptOutcome]:
        """Every outcome `finish` was called with, in order."""
        return self._decoder.finish_outcomes

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        self._refuse_if_told()
        return CliLaunch(
            argv=(FAKE_EXECUTABLE,),
            env=self.env,
            stdin=self.stdin,
            credentials=self.credentials,
            config_files=self.config_files,
        )


class ExemptHarness(FakeHarness):
    """A fake whose contract calls an empty turn normal, the way the agentless kind does."""

    contract: ClassVar[HarnessContract] = fake_contract(empty_turn_exempt=True)


class NoStallHarness(FakeHarness):
    """A fake with no stall budget, so the watchdog never starts."""

    contract: ClassVar[HarnessContract] = fake_contract(stall_seconds=None)


class ResumingHarness(NoStallHarness):
    """A fake whose contract promises `session_resume`, so a dialog driver requires a session id."""

    contract: ClassVar[HarnessContract] = fake_contract(stall_seconds=None, session_resume=True)


class CredentialedHarness(FakeHarness):
    """A fake whose contract names three credential variables, the first one set winning."""

    contract: ClassVar[HarnessContract] = fake_contract(
        credential_variables=("FAKE_PRIMARY_KEY", "FAKE_SECONDARY_TOKEN", "FAKE_TERTIARY_TOKEN")
    )


class TagEchoingHarness(ResumingHarness):
    """A resuming fake that hands its child the cost tag as Claude Code's overlay would, and keeps
    every spec the runner gave it, so a case can read the tag per attempt and per turn."""

    specs: ClassVar[list[LaunchSpec]] = []

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        TagEchoingHarness.specs.append(spec)
        if spec.cost_tag is not None:
            header, value = spec.cost_tag.header()
            self.env["ANTHROPIC_CUSTOM_HEADERS"] = f"{header}: {value}"
        return super().launch(spec)


class VersionedHarness(FakeHarness):
    """A fake whose contract pins a version window, for the `open()` refusal."""

    contract: ClassVar[HarnessContract] = fake_contract(version_range=VersionRange(minimum="2.0.0"))


class UnlaunchableHarness(FakeHarness):
    """A registered fake that cannot build its launch, so the runner fails the attempt with agent_config_error."""

    def __init__(self) -> None:
        super().__init__(launch_raises=True)


FINISH_REFUSAL = "this decoder cannot close its turn"
"""What a `finish` that cannot read the end of the turn says, raised or decoded."""


class RefusingFinishHarness(FakeHarness):
    """A fake whose `finish` raises, so the runner's own close of the turn has a failure path."""

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        raise RuntimeError(FINISH_REFUSAL)


class ErroringFinishHarness(FakeHarness):
    """A fake whose `finish` DECODES a failure, so the terminal facts contradict the stream."""

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        return (HarnessError(kind=ErrorCategory.AGENT_INVALID_OUTPUT, message=FINISH_REFUSAL),)


class SpendAtFinishHarness(FakeHarness):
    """A fake whose `finish` closes the open generation with its spend, so a closing fact carries usage."""

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        ended = self._decoder.ended_turn
        self._decoder.ended_turn = False
        return () if ended else _result({"id": "m1", "usage": {"uncached_input": 100, "output": 50}})


def _usage(event: Mapping[str, object]) -> Usage:
    reported = event.get("usage")
    values = reported if isinstance(reported, dict) else {"uncached_input": 10, "output": 5}
    return Usage(**values)


def _thread(event: Mapping[str, object]) -> str | None:
    thread = event.get("thread")
    return str(thread) if thread is not None else None


def _agent_category(event: Mapping[str, object]) -> AgentErrorCategory:
    """The fake vendor names its error with an `ErrorCategory` value; only an agent one is a decoder's to name."""
    category = ErrorCategory(str(event.get("kind", ErrorCategory.AGENT_CRASH.value)))
    for member in get_args(AgentErrorCategory):
        if category is member:
            return member
    raise ValueError(f"{category.value!r} is no category a decoder names")


_FACT_OF: Mapping[str, Callable[[Mapping[str, object]], Fact]] = {
    "turn_started": lambda event: ModelTurnStarted(turn_id=str(event.get("id", "t1"))),
    "gen_start": lambda event: GenerationStarted(),
    "gen_end": lambda event: GenerationEnded(message_id=str(event.get("id", "m1")), usage_delta=_usage(event)),
    "tool_start": lambda event: ToolStarted(
        call_id=str(event["id"]), canonical="Bash", native="Bash", thread=_thread(event)
    ),
    "tool_end": lambda event: ToolEnded(call_id=str(event["id"]), status="success", thread=_thread(event)),
    "subagent": lambda event: SubagentStarted(thread=str(event["thread"]), parent_call_id=str(event["parent"])),
    "turn_end": lambda event: TurnEnded(stop_reason=str(event.get("reason", "end_turn"))),
    "session": lambda event: SessionId(id=str(event["id"])),
    "applied": lambda event: HarnessApplied(applied=Applied(model=str(event.get("model", "fake-model")))),
    "error": lambda event: HarnessError(
        kind=_agent_category(event),
        message=str(event.get("message", "the vendor said no")),
        request_id=str(found) if (found := event.get("request_id")) is not None else None,
        end_attempt=bool(event.get("end_attempt", False)),
    ),
    "retried": lambda event: ProviderRetried(
        ProviderRetry(
            kind=_agent_category(event),
            code=str(event.get("code", "overloaded")),
            message=str(event.get("message", "try again")),
            http_status=529,
        )
    ),
    "ghost": lambda event: GenerationEnded(thread=str(event.get("thread", "ghost")), usage_delta=Usage()),
    "cost": lambda event: CostReported(usd=float(str(event["usd"]))),
}
"""One JSON line to one fact. ``ghost`` names a thread no `SubagentStarted` registered, which is
how a test makes the reducer refuse a fact mid-stream."""


def _result(event: Mapping[str, object]) -> tuple[Fact, ...]:
    """One line that closes the turn and reports its spend with it, as Claude Code's ``result`` does."""
    spend: list[Fact] = []
    if "usage" in event:
        spend.append(GenerationEnded(message_id=str(event.get("id", "m1")), usage_delta=_usage(event)))
    if "usd" in event:
        spend.append(CostReported(usd=float(str(event["usd"]))))
    return (*spend, TurnEnded(stop_reason="end_turn"))


def line_of(**event: object) -> str:
    """One stdout line the fake child writes, in the shape :data:`_FACT_OF` reads."""
    return json.dumps(event)


_UNPRICED_GENERATIONS = """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        usage = {"uncached_input": 100000, "output": 50000}
        for index in range(6):
            write(json.dumps({"ev": "gen_start"}))
            write(json.dumps({"ev": "gen_end", "id": f"m{index}", "usage": usage}))
            time.sleep(1.0)
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """
"""Six generations nothing can price, one second apart: a kill at the first leaves five unrun."""


BODIES: Mapping[str, str] = {
    "clean": """
        write(json.dumps({"ev": "session", "id": "s-1"}))
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "crash": """
        sys.stderr.write("boom one\\n")
        sys.stderr.write("boom two\\n")
        sys.stderr.flush()
        exit(3)
    """,
    "slow_crash": """
        time.sleep(0.4)
        sys.stderr.write("slow boom\\n")
        sys.stderr.flush()
        exit(3)
    """,
    "crash_then_clean": """
        marker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "attempted")
        if not os.path.exists(marker):
            with open(marker, "w") as handle:
                handle.write("1")
            sys.stderr.write("first attempt exploded\\n")
            sys.stderr.flush()
            exit(3)
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "crash_after_tool": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        write(json.dumps({"ev": "tool_end", "id": "c1"}))
        sys.stderr.write("boom after a tool\\n")
        sys.stderr.flush()
        exit(3)
    """,
    "crash_mid_tool": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        with open(os.path.join(os.getcwd(), "side_effect.txt"), "a") as handle:
            handle.write("x")
        exit(3)
    """,
    "crash_in_a_sub_agent": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "tool_start", "id": "agent-1"}))
        write(json.dumps({"ev": "subagent", "thread": "t1", "parent": "agent-1"}))
        write(json.dumps({"ev": "tool_start", "id": "c1", "thread": "t1"}))
        write(json.dumps({"ev": "tool_end", "id": "c1", "thread": "t1"}))
        exit(3)
    """,
    "child_left_behind": """
        import subprocess
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        write(json.dumps({"ev": "child", "pid": child.pid}))
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "child_holds_stdout": """
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        write(json.dumps({"ev": "child", "pid": child.pid}))
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "unpriced_generations": _UNPRICED_GENERATIONS,
    "unpriced_then_error_on_interrupt": """
        def on_interrupt(signum, frame):
            write(json.dumps({"ev": "error", "kind": "agent_crash", "message": "interrupted"}))
            exit(130)
        signal.signal(signal.SIGINT, on_interrupt)
    """
    + _UNPRICED_GENERATIONS,
    "unpriced_then_tools_on_interrupt": """
        def on_interrupt(signum, frame):
            for index in range(3):
                write(json.dumps({"ev": "tool_start", "id": f"c{index}"}))
                write(json.dumps({"ev": "tool_end", "id": f"c{index}"}))
            exit(130)
        signal.signal(signal.SIGINT, on_interrupt)
    """
    + _UNPRICED_GENERATIONS,
    "unpriced_crash": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1", "usage": {"uncached_input": 100, "output": 50}}))
        sys.stderr.write("boom with tokens spent\\n")
        sys.stderr.flush()
        exit(3)
    """,
    "hang_talking_on_stderr": """
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        while True:
            sys.stderr.write("still here\\n")
            sys.stderr.flush()
            time.sleep(0.01)
    """,
    "hang": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        while True:
            time.sleep(0.05)
    """,
    "hang_then_write": f"""
        write(json.dumps({{"ev": "turn_started", "id": "t1"}}))
        time.sleep({LATE_WRITE_SECONDS})
        with open(os.path.join(os.getcwd(), "late.txt"), "w") as handle:
            handle.write("late")
        while True:
            time.sleep(0.05)
    """,
    "stall_in_generation": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        while True:
            time.sleep(0.05)
    """,
    "stall_with_a_tool_running": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        time.sleep(2.5)
        write(json.dumps({"ev": "tool_end", "id": "c1"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "ignore_sigint": """
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        while True:
            time.sleep(0.05)
    """,
    "tool_then_ignore_sigint": """
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        write(json.dumps({"ev": "tool_end", "id": "c1"}))
        while True:
            time.sleep(0.05)
    """,
    "empty": """
        exit(0)
    """,
    "applied_only": """
        write(json.dumps({"ev": "applied", "model": "fake-model"}))
        exit(0)
    """,
    "open_generation": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        exit(0)
    """,
    "truncated": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        exit(0)
    """,
    "truncated_after_tool": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        write(json.dumps({"ev": "tool_end", "id": "c1"}))
        exit(0)
    """,
    "report_cwd": """
        write(json.dumps({"ev": "cwd", "path": os.getcwd()}))
        exit(0)
    """,
    "orphan_tool": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "two_tools": """
        write("\\n".join(json.dumps(line) for line in (
            {"ev": "turn_started", "id": "t1"},
            {"ev": "gen_start"},
            {"ev": "tool_start", "id": "c1"},
            {"ev": "tool_end", "id": "c1"},
            {"ev": "tool_start", "id": "c2"},
            {"ev": "tool_end", "id": "c2"},
            {"ev": "gen_end", "id": "m1"},
            {"ev": "turn_end"},
        )))
        time.sleep(5)
        exit(0)
    """,
    "tokens_on_the_last_line": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "result", "id": "m1", "usage": {"uncached_input": 100, "output": 50}}))
        exit(0)
    """,
    "cost_on_the_last_line": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "result", "usd": 0.5}))
        exit(0)
    """,
    "reported_cost": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1", "usage": {"uncached_input": 1000, "output": 500}}))
        write(json.dumps({"ev": "cost", "usd": 0.75}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "two_tools_then_exit": """
        write(json.dumps({"ev": "session", "id": "s-1"}))
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "tool_start", "id": "c1"}))
        write(json.dumps({"ev": "tool_end", "id": "c1"}))
        write(json.dumps({"ev": "tool_start", "id": "c2"}))
        write(json.dumps({"ev": "tool_end", "id": "c2"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "no_session": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "slow_lines": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        for _ in range(6):
            time.sleep(0.3)
            write(json.dumps({"ev": "noise"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "stderr_only": """
        sys.stderr.write(json.dumps({"ev": "turn_end"}) + "\\n")
        sys.stderr.flush()
        exit(0)
    """,
    "crash_after_the_turn_end": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        write("{" + "x" * 20000)
        time.sleep(5)
        exit(0)
    """,
    "huge_line": """
        write("{" + "x" * 20000)
        time.sleep(5)
        exit(0)
    """,
    "reducer_refusal": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "ghost"}))
        write(json.dumps({"ev": "gen_start"}))
        while True:
            time.sleep(0.05)
    """,
    "auth_error": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "error", "kind": "agent_auth_error", "message": "the key was refused"}))
        exit(7)
    """,
    "retried_then_done": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "retried"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "auth_refused_hangs": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "error", "kind": "agent_auth_error", "message": "refused", "end_attempt": True}))
        while True:
            time.sleep(0.05)
    """,
    "auth_error_with_request": """
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "error", "kind": "agent_auth_error", "message": "the key was refused",
                          "request_id": "req_fake1"}))
        exit(7)
    """,
    "reads_stdin": """
        first = read_line()
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
    "reads_all_stdin": """
        while read_line() is not None:
            pass
        write(json.dumps({"ev": "turn_started", "id": "t1"}))
        write(json.dumps({"ev": "gen_start"}))
        write(json.dumps({"ev": "gen_end", "id": "m1"}))
        write(json.dumps({"ev": "turn_end"}))
        exit(0)
    """,
}
"""One body per scenario, all written through `coder_eval.testing.conformance.write_fake_cli`.

A body may use `json`, `os`, `signal`, `sys` and `time`, which the generated child imports, and
the four helpers it defines: `write`, `read_line`, `record_stdin` and `exit`.
"""

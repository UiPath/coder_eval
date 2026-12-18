"""A fake `AdapterHarness`, driven against the scripted adapter of `coder_eval.testing.write_fake_adapter`.

Its decoder reads one stored notification (``method`` and ``params``) as one fact, so a fake
adapter's body scripts a turn by emitting those notifications.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar, Literal

import coder_eval_adapter
from coder_eval.env.protocol import AdapterFiles
from coder_eval.harness.base import AdapterHarness
from coder_eval.harness.launch import AdapterLaunch, LaunchSpec
from coder_eval.harness.session import AdapterTurn
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.spi import SPI_VERSION
from coder_eval.testing import write_fake_adapter
from tests.unit.harness.fake_harness import NoModeConfig, NotificationFakeDecoder, fake_contract


ADAPTER_KIND = "fake-adapter-kind"
"""The kind the session arm's suites drive. Never a name `coder_eval` ships."""

PACKAGE_DIR = Path(coder_eval_adapter.__file__).parent
"""The host's `coder_eval_adapter` directory, which a fake adapter runs under like a plugin's does."""


CLEAN = """
emit({"method": "session", "params": {"id": "s-1"}})
emit({"method": "turn_started", "params": {"id": "t1"}})
emit({"method": "gen_start", "params": {}})
emit({"method": "gen_end", "params": {"id": "m1"}})
emit({"method": "note", "params": {"pid": os.getpid()}})
stderr("the adapter's stderr")
emit({"method": "turn_end", "params": {}})
"""
"""One completed turn that names the adapter's pid in a notification."""

TWO_TOOLS = """
emit({"method": "turn_started", "params": {"id": "t1"}})
emit({"method": "gen_start", "params": {}})
emit({"method": "tool_start", "params": {"id": "c1"}})
emit({"method": "tool_end", "params": {"id": "c1"}})
emit({"method": "tool_start", "params": {"id": "c2"}})
emit({"method": "tool_end", "params": {"id": "c2"}})
emit({"method": "gen_end", "params": {"id": "m1"}})
emit({"method": "note", "params": {"pid": os.getpid()}})
"""
"""Two tool calls in one generation, which a cap of one stops."""

TWO_TOOLS_THEN_WAIT = TWO_TOOLS + "await wait_stop()\n"
"""Two tool calls, then a turn that ends only when the host stops it."""


class FakeAdapterConfig(NoModeConfig):
    """The adapter fake's own ``agent:`` block."""

    type: Literal["fake-adapter-kind"] = "fake-adapter-kind"  # type: ignore[assignment]


def adapter_files(directory: Path, body: str, *, prepare: str = "") -> AdapterFiles:
    """Write a fake adapter into ``directory`` and name the two files an `EnvSpec` mounts."""
    return AdapterFiles(PACKAGE_DIR, write_fake_adapter(directory, body, prepare=prepare))


class FakeAdapterHarness(AdapterHarness[NotificationFakeDecoder]):
    """An adapter harness whose launch is data the fake adapter can read, and whose host steps are recorded."""

    kind: ClassVar[str] = ADAPTER_KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = fake_contract(stall_seconds=None)
    config_model: ClassVar[type[BaseAgentConfig]] = FakeAdapterConfig
    executable: ClassVar[str | None] = None

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        credentials: Mapping[str, str] | None = None,
        close_after_s: float | None = None,
        after_note: bool = False,
        fail_step: str | None = None,
        request: Mapping[str, Any] | None = None,
        after_sleep_s: float | None = None,
    ) -> None:
        super().__init__(NotificationFakeDecoder())
        self.env = dict(env or {})
        self.credentials = dict(credentials or {})
        self.close_after_s = close_after_s
        self.after_note = after_note
        self.fail_step = fail_step
        self.request = dict(request or {})
        self.after_sleep_s = after_sleep_s
        self.in_after = asyncio.Event()
        self.steps: list[tuple[str, float, bool]] = []
        self.budgets: list[float | None] = []

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        request: dict[str, Any] = {"label": "fake", "attempt": spec.attempt, **self.request}
        return AdapterLaunch(request=request, env=self.env, credentials=self.credentials, methods={"note": "note"})

    async def during(self, turn: AdapterTurn) -> None:
        self.steps.append(("during", asyncio.get_running_loop().time(), turn.stopped))
        self.budgets.append(turn.turn_timeout_s)
        self._fail_if_told("during")
        if self.close_after_s is not None:
            await asyncio.sleep(self.close_after_s)
            await turn.close()

    async def after(self, turn: AdapterTurn) -> None:
        self.steps.append(("after", asyncio.get_running_loop().time(), turn.stopped))
        self._fail_if_told("after")
        self.in_after.set()
        if self.after_sleep_s is not None:
            await asyncio.sleep(self.after_sleep_s)
        if self.after_note:
            turn.notify({"method": "note", "params": {"from": "after"}})

    def _fail_if_told(self, step: str) -> None:
        if self.fail_step == step:
            raise RuntimeError(f"the {step} step broke")


class PinnedAdapterHarness(FakeAdapterHarness):
    """A fake pinned to a version of an installed distribution that it is not."""

    pinned: ClassVar[Mapping[str, str]] = {"pytest": "0"}


class AbsentPinHarness(FakeAdapterHarness):
    """A fake pinned to a distribution that is not installed."""

    pinned: ClassVar[Mapping[str, str]] = {"coder-eval-no-such-distribution": "1.0"}

"""What a harness is, and the two bases a harness package builds on (arch#harness-what-plugin-implements and
arch#six-built-ins-two).

`Harness` is the one declaration the registry, resolve and the runner read: its class
attributes, its defaults and its abstract `launch`/`decode`/`finish`. A package builds on
exactly one of two bases, each generic over its decoder: `CliHarness` (the runner spawns, reads
and reaps the process) and `AdapterHarness` (the vendor SDK runs in the replicate's adapter
process in the environment). The defaults are the answers most harnesses give: no in-process tool,
a preflight that reports each `pinned` distribution that drifted, the version from
``executable --version`` (or the installed `sdk_package` when there is no executable), and
`decode`/`finish` through the one decoder the harness is constructed with, so its buffers live
for one replicate.
"""

from __future__ import annotations

import importlib.util
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar

import coder_eval_adapter.base
from coder_eval.env.protocol import AdapterFiles, Environment
from coder_eval.harness.launch import AdapterLaunch, CliLaunch, Launch, LaunchSpec
from coder_eval.harness.protocol import (
    PreflightProblem,
    installed_version,
    pinned_version_problem,
    probe_executable,
    version_number,
)
from coder_eval.harness.session import AdapterTurn
from coder_eval.kernel.facts import Fact, TurnDecoder
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.harness_contract import HarnessContract, ToolNameMap
from coder_eval.schema.inputs.routing import ApiRoute
from coder_eval.schema.records.common import AttemptOutcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine
from coder_eval.schema.settings import HarnessSettings, Settings


class Harness(ABC):
    """One harness kind. Constructed with no arguments, one instance per replicate.

    A harness is a decoder: it declares a contract, builds a launch and turns one raw line into
    facts. Everything stateful — the process handle, the clock, the caps, the retries and the
    record — belongs to the runner.
    """

    kind: ClassVar[str]
    spi_version: ClassVar[int]
    contract: ClassVar[HarnessContract]
    config_model: ClassVar[type[BaseAgentConfig]]
    tool_names: ClassVar[ToolNameMap | None] = None
    executable: ClassVar[str | None] = None
    pinned: ClassVar[Mapping[str, str]] = MappingProxyType({})
    """The distributions this harness was verified against, each at its exact version."""
    settings_model: ClassVar[type[HarnessSettings] | None] = None
    """The plugin's own settings (keys, endpoints), read from the environment by the session."""
    hosts_in_process_tools: ClassVar[bool] = False
    """Whether the kind offers the agent the `LaunchSpec.in_process_tools`, whose handlers run in
    this process: the adapter relays each call. The agent judge is refused at `plan` on a kind that
    does not."""

    @classmethod
    def preflight(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> list[PreflightProblem]:
        """Everything `plan` can refuse without an environment. Empty means the config is honoured.

        ``settings`` is the run's and ``harness_settings`` the kind's own (`settings_model`), so a
        kind whose credential or endpoint is a setting can refuse at `plan` rather than at the
        first turn. The default is one problem per `pinned`
        distribution whose installed version drifted, in mapping order. A harness with problems of
        its own returns them FIRST (``problems + super().preflight(...)``): `plan` refuses on the
        first problem's ``path``, and a pin carries none.
        """
        del config, settings, harness_settings
        drifted = (pinned_version_problem(package, version) for package, version in cls.pinned.items())
        return [PreflightProblem(problem) for problem in drifted if problem is not None]

    @classmethod
    def effective_model(
        cls, config: BaseAgentConfig, route: ApiRoute | None, harness_settings: HarnessSettings | None
    ) -> str | None:
        """The model a launch of ``config`` pins: ``config.model``, unless the kind fills in or rewrites it.

        ``route`` is the route the launch takes (``None`` off a route), and ``harness_settings`` the kind's own
        settings, or ``None`` for their defaults. `requested_of` records the result: the rate card tries it
        first for a turn that runs one model, before the models that the turn names, and the `max_usd` check
        reads it. A kind whose
        launch fills in or rewrites a model from a route or a setting overrides this with the function its
        launch calls. It must not raise: ``plan`` calls it for each entry that resolves, to store
        `TaskPlan.effective_model`, and the `max_usd` check can call it again.
        """
        del route, harness_settings
        return config.model

    @classmethod
    def contract_for(
        cls, config: BaseAgentConfig, settings: Settings, harness_settings: HarnessSettings | None
    ) -> HarnessContract:
        """The contract that a run of ``config`` runs under: the class's `contract`, unless the kind resolves it.

        `plan` calls it once for each task and variant and records the result in `plan.json`; every check
        and every later reader uses that copy (ADR 0003#contract-resolved-at-plan). ``config`` is the merged
        config, before lenient mode drops a field the contract does not honour; ``settings`` and
        ``harness_settings`` are as `preflight` gets them. Refuse a config in `preflight`, not here. The
        result passes the registration checks and stays within the class constant: it may reorder
        ``credential_variables``, drop ``home_files`` and ``login_files`` entries, and keeps ``sdk_package``
        (ADR 0003#resolved-contract-stays-within-class).
        """
        del config, settings, harness_settings
        return cls.contract

    @classmethod
    def vendor_dir(cls, environ: Mapping[str, str]) -> Path | None:
        """The one host directory the harness runs from, which an isolated driver mounts read-only
        at `vendor_mount_point` (ADR 0028#vendor-dir-read-only).

        ``environ`` is the host mapping. ``None`` mounts nothing. The agent can read the mount, so the
        dir holds no credential; docker refuses ``/`` and a dir that holds the host HOME.
        """
        del environ
        return None

    async def probe(self, env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
        """The harness version inside the environment: the dotted number ``executable --version`` prints.

        With no executable, the installed version of the contract's `sdk_package` (``None`` when
        the contract names none or it is not installed); a line that holds no number is kept verbatim.
        """
        if self.executable is None:
            package = self.contract.sdk_package
            return None if package is None else installed_version(package)
        found = await probe_executable(env, self.executable, path_prepend=path_prepend)
        return None if found is None else version_number(found)

    def prepare_decoding(self, requested: Requested) -> None:
        """Take the replicate's `Requested` before the first line is decoded
        (ADR 0003#decoder-learns-requested-before-lines).

        The runner calls it when it opens, and `replay` with the ``requested`` it gets. Override it
        when a decoding needs something the launch pins, such as the model, that the stream does not
        say. The default ignores it.
        """
        del requested

    @abstractmethod
    def launch(self, spec: LaunchSpec) -> Launch:
        """The process for one attempt, of the launch type the harness's base declares."""

    @abstractmethod
    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        """One stored line to facts. Pure: no clock, no I/O, no pricing (R10)."""

    @abstractmethod
    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        """The facts only the end of the turn can carry, and the reset of any per-turn buffer."""


class _Decoded[D: TurnDecoder](Harness):
    """`decode` and `finish` through the one decoder the harness is constructed with."""

    def __init__(self, decoder: D) -> None:
        self._decoder = decoder

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        return self._decoder.decode(line)

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        return self._decoder.finish(outcome)


class CliHarness[D: TurnDecoder](_Decoded[D]):
    """A harness whose process the runner spawns, reads and reaps itself."""

    @abstractmethod
    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """The process to start for one attempt, or ``None`` when the kind runs nothing."""


class AdapterHarness[D: TurnDecoder](_Decoded[D]):
    """A harness whose vendor SDK runs in the replicate's adapter process, inside the environment.

    `launch` is one turn's data. `during` runs on the host beside the turn and `after` once the
    turn ended cleanly and the attempt has not failed, both with the decoder in reach; the defaults
    do nothing. The adapter module is the ``adapter`` module of the class's root package
    (`adapter_files_of`).
    """

    @abstractmethod
    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        """The turn's data for the adapter, as JSON values only."""

    async def during(self, turn: AdapterTurn) -> None:
        """The host's own decisions while the turn runs; cancelled when it ends."""
        del turn

    async def after(self, turn: AdapterTurn) -> None:
        """The host's steps after a clean end of the turn in an attempt that has not failed, before `finish`."""
        del turn


def adapter_files_of(harness: type[Harness]) -> AdapterFiles | None:
    """The two host files an `AdapterHarness` runs in its adapter, found and never imported; ``None`` for any other.

    The module is the ``adapter`` module of the class's root package, else of the nearest base
    class's, so a kind that subclasses a plugin's harness runs that plugin's adapter.

    Raises:
        ModuleNotFoundError: neither the harness's package nor a base's ships an ``adapter`` module.
    """
    if not issubclass(harness, AdapterHarness):
        return None
    names = [
        f"{cls.__module__.split('.')[0]}.adapter" for cls in harness.__mro__[: harness.__mro__.index(AdapterHarness)]
    ]
    origin = next((found for name in dict.fromkeys(names) if (found := _origin(name)) is not None), None)
    if origin is None:
        raise ModuleNotFoundError(
            f"harness {harness.kind!r} runs an adapter, and {names[0]} is not installed", name=names[0]
        )
    return AdapterFiles(package_dir=Path(coder_eval_adapter.base.__file__).parent, module_file=origin)


def _origin(name: str) -> Path | None:
    """Where the module ``name`` would load from, or ``None`` when its root holds no such module."""
    try:
        found = importlib.util.find_spec(name)
    except ModuleNotFoundError:
        return None
    return None if found is None or found.origin is None else Path(found.origin)

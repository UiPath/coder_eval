"""UiPath's Delegate agent over ``@uipath/delegate-sdk``, one Node host process per turn (arch#six-built-ins-two).

A `cli` harness: the runner spawns ``node <host.mjs> <sdk-entry>``, tees its stdout into
`stream.jsonl` and hands each line back here. A new process resumes the session from the id the
previous turn reported. One instance lives per replicate, so the decoder's buffers
serve the turns of that replicate and nothing else. Importing this module registers the rates of
the Delegate model ids.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar

from coder_eval.spi import (
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    Environment,
    HarnessContract,
    HarnessSettings,
    LaunchSpec,
    probe_executable,
    register_pricing,
)
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import CONTRACT, EXECUTABLE
from coder_eval_uipath.delegate.decode import DelegateDecoder
from coder_eval_uipath.delegate.launch import build_launch, container_entry, install_modules, sdk_entry
from coder_eval_uipath.delegate.pricing import rates
from coder_eval_uipath.delegate.settings import DelegateSettings


PROBE_SCRIPT = (
    'const p=require("path"),f=require("fs");'
    'process.stdout.write(JSON.parse(f.readFileSync(p.join(p.dirname(process.argv[1]),"..","package.json"),'
    '"utf8")).version+"\\n")'
)
"""What ``node -e`` runs to print the SDK version: the ``package.json`` beside the entry's ``dist/``."""

register_pricing(rates())


class DelegateHarness(CliHarness[DelegateDecoder]):
    """The ``delegate`` kind. Only the offered skills reach the SDK: one folder of skills as it is;
    two or more roots, or one root that is a skill (tempdir), merged by the host into one folder of
    this instance.

    It refuses nothing at `plan`: the plan of a ``delegate`` task does not depend on what this
    machine has installed. A missing SDK fails the version gate at execute start, and
    a missing credential is the host's ``config`` error at the first turn.
    """

    kind: ClassVar[str] = "delegate"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = DelegateAgentConfig
    executable: ClassVar[str | None] = EXECUTABLE
    settings_model: ClassVar[type[HarnessSettings] | None] = DelegateSettings

    def __init__(self) -> None:
        super().__init__(DelegateDecoder())
        self._entry: str | None = None
        self._home_id = uuid.uuid4().hex

    @classmethod
    def vendor_dir(cls, environ: Mapping[str, str]) -> Path | None:
        """The host install's ``node_modules`` directory, which docker mounts read-only; ``None``
        when no SDK is found or it is outside any ``node_modules``."""
        entry = sdk_entry(environ, Path.cwd(), _home(environ))
        return None if entry is None else install_modules(entry)

    async def probe(self, env: Environment, *, path_prepend: Sequence[str] = ()) -> str | None:
        """The installed SDK's version, read by Node in the environment; ``None`` when no SDK is found.

        The SDK is looked up on the host in the environment's own mapping. In a container the entry
        is the same file under the mounted vendor dir, and ``None`` when the dir was not mounted.
        The entry is kept for `launch`.
        """
        environ = env.spec.environ
        entry = sdk_entry(environ, Path.cwd(), _home(environ))
        if entry is None:
            self._entry = None
        elif env.capabilities.isolation == "container":
            self._entry = container_entry(entry, env.spec.vendor_dir)
        else:
            self._entry = str(entry)
        if self._entry is None:
            return None
        return await probe_executable(
            env, EXECUTABLE, path_prepend=path_prepend, args=("-e", PROBE_SCRIPT, self._entry)
        )

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        """The process for one turn, over the SDK install `probe` found (``None`` before a probe)."""
        return build_launch(spec, entry=self._entry, home_id=self._home_id)


def _home(environ: Mapping[str, str]) -> Path:
    """Where the SDK search ends: the environment's HOME, else this user's."""
    return Path(environ.get("HOME") or Path.home())

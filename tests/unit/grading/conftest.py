"""One real workspace over a `LocalEnvironment`, which every checker test grades against.

Each checker gets the same `EnvWorkspace` that the pipeline hands it, so a case proves the
checker against the containment and glob rules the workspace really has rather than against a
mock's answers. `UnreadableWorkspace` is the one fake: a read fault that a real file cannot make
on every host.
"""

from __future__ import annotations

import errno
import os
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath

import pytest

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import Evidence
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.execution import CommandResult
from tests.unit.resolve.conftest import clear_ambient_settings


type Plant = Callable[..., None]
"""Write files into the workspace: ``plant(**{"a__b": "text"})`` makes ``a/b``."""

READ_FAULTS = [
    pytest.param(IsADirectoryError("/workspace/result.txt"), "result.txt: IsADirectoryError", id="directory"),
    pytest.param(PermissionError(errno.EACCES, "Permission denied"), "result.txt: Permission denied", id="permission"),
]
"""A failed read of ``result.txt`` and the reason it scores zero with. Both drivers raise a
directory read with the path only, so that reason names the error type."""

COMPOUND_HEAD = "cd /work/OrderTotals && "
COMPOUND_STEP = "uip solution resources refresh --solution-folder . --output json 2>&1 | tail -4 && "
COMPOUND_END = "uip maestro flow debug OrderTotals --log-level error"
LONG_COMPOUND_COMMAND = COMPOUND_HEAD + COMPOUND_STEP * 15 + COMPOUND_END
"""The nightly's shape: a compound command past the judge's cap, whose significant part is its end."""


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[LocalEnvironment]:
    environment = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "ws",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="grading",
            capture_ignore=frozenset(),
            environ={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / "home")},
        )
    )
    await environment.start()
    try:
        yield environment
    finally:
        await environment.stop()


@pytest.fixture
def workspace(env: LocalEnvironment) -> EnvWorkspace:
    build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
    return EnvWorkspace(env, build)


@pytest.fixture
def plant(env: LocalEnvironment) -> Plant:
    """Write files under the workspace root. ``__`` in a name is a path separator."""

    def write(**files: str) -> None:
        for name, content in files.items():
            path = Path(str(env.workspace_root)) / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    return write


@pytest.fixture
def evidence(workspace: EnvWorkspace) -> Evidence:
    return Evidence(workspace=workspace)


class UnreadableWorkspace:
    """A workspace where every path exists and every read raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    @property
    def root(self) -> PurePosixPath:
        return PurePosixPath("/workspace")

    async def read_text(self, path: str) -> str:
        raise self.error

    async def exists(self, path: str) -> bool:
        return True

    async def label(self, path: str) -> str:
        return path

    async def run(
        self, cmd: str, *, timeout_seconds: float, env: Mapping[str, str], path_prepend: Sequence[str] = ()
    ) -> CommandResult:
        return CommandResult(command=cmd, exit_code=0)


@pytest.fixture(autouse=True)
def _hermetic_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every environment variable ``Settings`` reads, so a developer's shell (an exported
    ``API_BACKEND`` or ``EVALUATION_BACKEND``) cannot change what a test resolves; telemetry stays off."""
    clear_ambient_settings(monkeypatch)
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")

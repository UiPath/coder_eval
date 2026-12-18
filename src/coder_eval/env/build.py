"""`WorkspaceBuild`: what the builder steps produce, and the one thing a step may write to.

Its own module because both `env/steps.py` and `env/workspace.py` need it, and a shared type
that lives in either of them makes the two import each other.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Protocol

from coder_eval.env.protocol import Environment
from coder_eval.schema.records.execution import CommandResult


@dataclass
class WorkspaceBuild:
    """What the builder steps produced, and what every layer above reads instead of guessing.

    Mutable on purpose: a step's whole output is what it adds here, and the alternative — each
    step returning a new copy — makes the order of the copies, rather than the order of the
    steps, decide what survives.
    """

    root: PurePosixPath
    scratch: PurePosixPath
    ignore: frozenset[str]
    path_prepend: list[str] = field(default_factory=list)
    """The recorder shims, then the mock directories: the PATH head of the agent, the criteria and
    the login-shell profiles; never of a pre_run or post_run command."""
    venv_bin: str | None = None
    installed_tools: dict[str, str] = field(default_factory=dict)
    pre_run: list[CommandResult] = field(default_factory=list)
    post_run: list[CommandResult] = field(default_factory=list)
    home: str | None = None
    login_shell_home: str | None = None
    """A generated profile dir that a login-shell harness uses as its HOME so the mock PATH
    survives; ``None`` without mock dirs or under an isolated driver."""
    plugin_root: str | None = None
    plugin_dirs: tuple[str, ...] = ()
    """The dirs a CLI loads as whole plugins, in declaration order."""
    skill_roots: tuple[str, ...] = ()
    """The folders a CLI loads skills from, in order."""
    env_overlay: dict[str, str] = field(default_factory=dict)
    """What a registered workspace step learned and the agent, every criterion command and every
    ``pre_run``/``post_run`` command must see, merged under the launch's own variables and under a
    criterion's ``env``. Never a name in `RESERVED_OVERLAY_NAMES`: the build refuses a step that
    writes one."""
    tool_plugins: dict[str, str] | None = None
    """Tool name -> version a workspace step read off the toolchain; ``None`` when none ran."""
    image_versions: dict[str, str] | None = None
    """Name -> version the image declares at `IMAGE_VERSIONS_PATH`; ``None`` when it declares none or the
    environment is not a container."""


RESERVED_OVERLAY_NAMES = frozenset({"HOME", "PATH"})
"""Names no step may put on the overlay: HOME is the build's own, and PATH travels as the prepend."""


class BuilderStep(Protocol):
    """One thing done to an environment on the way to a workspace."""

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None: ...

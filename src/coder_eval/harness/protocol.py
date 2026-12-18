"""The small types a harness answers with, and the version probes every harness shares
(arch#harness-what-plugin-implements).

`PreflightProblem` is what `Harness.preflight` answers with, and `InProcessTool` what
`LaunchSpec.in_process_tools` holds; `HarnessVersionError` is the runner's refusal of a version
outside the contract's range; `probe_executable`, `version_number`, `installed_version` and
`pinned_version_problem` read a version. `Harness` itself, and its two bases, live in `harness/base.py`.
"""

from __future__ import annotations

import importlib.metadata
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from coder_eval.env.protocol import DEVNULL, Environment
from coder_eval.kernel.llm.transport import ToolSpec


PROBE_TIMEOUT_SECONDS = 15.0
"""How long a ``--version`` call may take before the version counts as unknown."""

_DOTTED_NUMBERS = re.compile(r"\d+(?:\.\d+)+")
"""The version inside a ``--version`` line: ``codex-cli 0.156.1`` is ``0.156.1``."""


@dataclass(frozen=True, slots=True)
class PreflightProblem:
    """One reason `plan` refuses a config, with the agent field it came from for lineage."""

    message: str
    path: str | None = None


@dataclass(frozen=True, slots=True)
class InProcessTool:
    """A tool that runs in this process while the agent runs in the environment.

    ``spec`` names the tool, says what it does and gives its argument schema; the handler takes the
    tool's arguments and answers the text the agent reads back. A kind that sets
    `Harness.hosts_in_process_tools` offers it to the agent, and its adapter relays each call here.
    """

    spec: ToolSpec
    handler: Callable[[Mapping[str, Any]], Awaitable[str]]


class HarnessVersionError(RuntimeError):
    """The probed CLI version falls outside the contract's `version_range`, or none was read.

    Raised by the runner after `stream_opened` is written, so the version found is recorded
    either way. The message names the range, and the version when one was read.
    """


def _any_line(_line: str) -> bool:
    return True


async def probe_executable(
    env: Environment,
    executable: str,
    *,
    path_prepend: Sequence[str] = (),
    accept: Callable[[str], bool] = _any_line,
    args: Sequence[str] = ("--version",),
    overlay: Mapping[str, str] | None = None,
) -> str | None:
    """The first non-empty line of ``<executable> <args>`` in the environment that ``accept`` takes.

    Args:
        env: Where the command runs.
        executable: The CLI to ask, resolved through the environment's PATH.
        path_prepend: Directories put in front of that PATH.
        accept: Which stripped line counts; the default takes the first. A CLI that prints an
            update or sync envelope before its version passes a version-shaped test here.
        args: The words after ``executable``. A kind whose version is not behind a flag of its
            own CLI names the command that prints it.
        overlay: Variables put over the environment's own for this one command.

    Returns:
        The version text, or ``None`` when the command failed, timed out or printed nothing
        acceptable. An unknown version is never an error here: the runner records what the probe
        found, and refuses a ``None`` when the contract names a `version_range`.
    """
    result = await env.exec(
        [executable, *args],
        env=overlay,
        path_prepend=path_prepend,
        timeout_seconds=PROBE_TIMEOUT_SECONDS,
        stdin=DEVNULL,
    )
    if result.exit_code != 0:
        return None
    lines = (line.strip() for line in result.stdout.splitlines())
    return next((line for line in lines if line and accept(line)), None)


def version_number(text: str) -> str:
    """The first dotted number in ``text`` (``codex-cli 0.156.1`` is ``0.156.1``), or ``text`` if it holds none."""
    numbers = _DOTTED_NUMBERS.search(text)
    return numbers.group() if numbers is not None else text


def installed_version(package: str) -> str | None:
    """The installed version of the distribution ``package``, or ``None`` when it is not installed."""
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def pinned_version_problem(package: str, pinned: str) -> str | None:
    """Why the installed ``package`` is not the ``pinned`` release a harness was verified against.

    ``None`` when it is. The base `preflight` reports it for each `pinned` entry, so `plan`
    refuses the drift.
    """
    installed = installed_version(package)
    if installed is None:
        return f"{package} is not installed; this harness needs {pinned}"
    if installed != pinned:
        return f"{package} {installed} is installed; this harness was verified against {pinned}"
    return None

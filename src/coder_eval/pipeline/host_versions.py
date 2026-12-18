"""What produced a run on the host: the coder-eval and skills commits and the package versions.

A user compares runs by these, so the execute side fills them once per process. The packages
are the host's own and each harness's, the run's and each agent judge's: the distribution that
registers its kind, and each distribution it pins. Each probe never raises: a missing tool or a package that is not
installed leaves its slot out.
"""

from __future__ import annotations

import functools
import logging
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError, entry_points, version
from pathlib import Path

import coder_eval
from coder_eval.env.host import host_cli
from coder_eval.harness.base import Harness
from coder_eval.harness.protocol import PROBE_TIMEOUT_SECONDS, installed_version
from coder_eval.harness.registry import HARNESS_GROUP, registry
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import StagedPlugins


logger = logging.getLogger(__name__)

HOST_PACKAGES = ("anthropic", "openai", "pydantic")
"""The Python packages 0.12.7 recorded, by distribution name."""

UV = "uv"
SHORT_SHA_LENGTH = 8


def coder_eval_commit() -> str | None:
    """The commit of the checkout this package runs from, or ``None`` for an installed wheel.

    Only a source checkout (``<repo>/src/coder_eval`` beside ``<repo>/.git``) is asked: a wheel
    in a virtual environment inside some other repository must not report that repository.
    """
    repo = Path(coder_eval.__file__).resolve().parent.parent.parent
    return git_short_head(repo) if (repo / ".git").exists() else None


def skills_commit(staged: StagedPlugins | None) -> str | None:
    """The short commit of the git checkout that holds the first staged plugin source.

    ``None`` with no staged plugin, or when that source is in no git checkout.
    """
    if staged is None or not staged.sources:
        return None
    return git_short_head(Path(staged.sources[0]))


@functools.cache
def git_short_head(repo: Path) -> str | None:
    """The short ``HEAD`` commit of the git checkout that holds ``repo``; ``None`` on any failure."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 — an absolute path from shutil.which, no shell
            [git, "-C", str(repo), "rev-parse", f"--short={SHORT_SHA_LENGTH}", "HEAD"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("could not read the commit of %s", repo, exc_info=exc)
        return None
    return (completed.stdout.strip() or None) if completed.returncode == 0 else None


@functools.cache
def host_packages() -> dict[str, str]:
    """The installed versions of `HOST_PACKAGES`, and ``uv --version``, as far as each is found."""
    packages: dict[str, str] = {}
    for name in HOST_PACKAGES:
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            continue
    uv = host_cli(UV)
    if uv is not None and uv.version is not None:
        packages[UV] = uv.version
    return packages


def harness_packages(harness: Harness) -> dict[str, str]:
    """The installed versions of the distribution that registers ``harness.kind`` and of each pin.

    A kind that no installed distribution registers (a test's fake) records no plugin; a pin
    that is not installed leaves its slot out.
    """
    return _harness_packages(harness.kind, type(harness))


def judge_packages(task: TaskDefinition | None) -> dict[str, str]:
    """The host packages of each agent judge's harness kind, which drive the judge's turn.

    Under docker the judge's vendor CLI runs in the task image, whose digest the execute record
    holds, so its version is not among these.
    """
    packages: dict[str, str] = {}
    for criterion in task.success_criteria if task is not None else ():
        if isinstance(criterion, AgentJudgeCriterion) and criterion.agent.type is not None:
            harness_cls = registry()[str(criterion.agent.type)]
            packages |= _harness_packages(harness_cls.kind, harness_cls)
    return packages


@functools.cache
def _harness_packages(kind: str, harness_cls: type[Harness]) -> dict[str, str]:
    packages: dict[str, str] = {}
    for point in entry_points(group=HARNESS_GROUP, name=kind):
        if point.dist is not None:
            packages[point.dist.name] = point.dist.version
    for name in harness_cls.pinned:
        installed = installed_version(name)
        if installed is not None:
            packages[name] = installed
    return packages

"""The workspace step: find the ``node_modules/@uipath`` plugin-tools directory and say where it is.

Registered under ``coder_eval.workspace``. Once the directory is found it lands on the build's
overlay as ``PLUGIN_TOOLS_DIR`` — the agent and every criterion command read it there — and
its CLI's and tool plugins' versions on `WorkspaceBuild.tool_plugins`, the CLI under ``"cli"``.
An authored ``PLUGIN_TOOLS_DIR`` in the environment wins when it names a directory; otherwise
the walk up from the ``uip`` the build's PATH resolves. With no directory, nothing lands on the
overlay, and the CLI's version comes from ``uip --version`` on the environment's own PATH, never
through the build's prepend, where a ``record_cli`` shim may sit; when the ``uip`` the build
resolves is on that prepend, the agent runs no other, and no version is recorded. On tempdir that
probe also runs with the version sync off. ``CODER_EVAL_REMEDIATE_HOME_PLUGINS``, set
to a true value (``1``, ``true``, ``yes``, ``on``, ``t``, ``y``), removes a leaked
``node_modules/@uipath`` from the run's own copied HOME under an isolated driver, never the host's;
there a value that is not a boolean fails the build. On tempdir, and with no HOME, the step does not
read the flag. On tempdir the step also puts ``UIPATH_CLI_DISABLE_VERSION_SYNC=1`` beside
``PLUGIN_TOOLS_DIR``, unless the environment names it, so the agent and the criteria of replicates
that share the real ``~/.uipath`` cannot re-pin each other's ``uip``. ``pre_run``, ``post_run`` and
the ``uip --version`` fallback (arch#uipath) get it too. On tempdir the search runs in this process,
never in the host's shell (ADR 0010#local-step-reads-host).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import ClassVar

from pydantic import TypeAdapter, ValidationError

from coder_eval.spi import Environment, WorkspaceBuild
from coder_eval_uipath.probes import holds, host_path, runtime_uip_versions


logger = logging.getLogger(__name__)

PLUGIN_TOOLS_DIR = "PLUGIN_TOOLS_DIR"
"""The variable the agent and the criteria read the plugin-tools directory from."""

VERSION_SYNC_OFF = "UIPATH_CLI_DISABLE_VERSION_SYNC"
"""Truthy, ``uip`` skips its daily version sync; set on tempdir only, where ``~/.uipath`` is shared."""

REMEDIATE_HOME_PLUGINS = "CODER_EVAL_REMEDIATE_HOME_PLUGINS"
"""Set to a true value (``1``, ``true``, ``yes``, ``on``, ``t``, ``y``), the step removes
``<HOME>/node_modules/@uipath`` from the copied HOME."""

HOME_PLUGINS = "node_modules/@uipath"


class PluginToolsStep:
    """`BuilderStep`: resolve the plugin-tools directory, publish it, remediate the copied HOME."""

    spi_version: ClassVar[int] = 1

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        environ = env.spec.environ
        if build.home is not None:
            await _remediate(env, build.home)
        sync_off = (
            {VERSION_SYNC_OFF: "1"} if env.capabilities.isolation == "none" and VERSION_SYNC_OFF not in environ else {}
        )
        tools_dir = await resolve_plugin_tools_dir(env, build)
        if tools_dir is None:
            if not await _uip_on_prepend(env, build):
                build.tool_plugins = await runtime_uip_versions(env, None, (), sync_off) or None
            return
        build.env_overlay[PLUGIN_TOOLS_DIR] = tools_dir
        build.env_overlay |= sync_off
        build.tool_plugins = await runtime_uip_versions(env, tools_dir, build.path_prepend, build.env_overlay)


def _remediation_on(environ: Mapping[str, str]) -> bool:
    """``REMEDIATE_HOME_PLUGINS`` read as `Settings` reads a bool; unset or empty is off.

    Raises:
        ValueError: the value is not a boolean.
    """
    value = environ.get(REMEDIATE_HOME_PLUGINS, "").strip()
    if not value:
        return False
    try:
        return TypeAdapter(bool).validate_strings(value)
    except ValidationError as exc:
        msg = f"{REMEDIATE_HOME_PLUGINS}={value!r} is not a boolean: use 1/true/yes/on/t/y or 0/false/no/off/f/n"
        raise ValueError(msg) from exc


async def _remediate(env: Environment, home: str) -> None:
    """Remove a leaked plugin-tools tree from a copied HOME when the flag is on.

    A local HOME is the host's, never touched: there a set flag is not read, only reported as ignored.

    Raises:
        ValueError: under an isolated driver, the flag is not a boolean.
    """
    environ = env.spec.environ
    if env.capabilities.isolation == "none":
        if environ.get(REMEDIATE_HOME_PLUGINS, "").strip():
            logger.warning("%s is ignored on tempdir: the HOME is the host's", REMEDIATE_HOME_PLUGINS)
        return
    if not _remediation_on(environ):
        return
    target = f"{home}/{HOME_PLUGINS}"
    logger.warning("remediation: removing %s from the run's copied HOME (%s is set)", target, REMEDIATE_HOME_PLUGINS)
    await env.remove(target)


async def resolve_plugin_tools_dir(env: Environment, build: WorkspaceBuild) -> str | None:
    """The ``node_modules/@uipath`` directory: the authored pin when it is a directory, else the walk."""
    pinned = env.spec.environ.get(PLUGIN_TOOLS_DIR)
    if pinned and await _is_dir(env, pinned):
        return pinned
    return await plugin_tools_dir_of_uip(env, build)


async def _is_dir(env: Environment, path: str) -> bool:
    """Judged where the environment's files are: in this process on tempdir, by the container's shell in one.

    A relative ``path`` starts at the workspace; a path that cannot be stat'ed is no directory.
    """
    if env.capabilities.isolation == "none":
        return await asyncio.to_thread(holds, Path.is_dir, host_path(env, path))
    return (await env.exec(["test", "-d", path])).exit_code == 0


async def plugin_tools_dir_of_uip(env: Environment, build: WorkspaceBuild) -> str | None:
    """Walk up from the ``uip`` the environment resolves to the first ``@uipath`` under ``node_modules``.

    Resolved on the build's prepend, then the environment's PATH, so a container's own install is
    what is found. Bun installs ``uip`` as a symlink into the package's ``dist``, so the resolved
    path is walked, not the link. On tempdir a ``uip`` outside such a tree may sit beside one
    (npm's Windows layout), and a relative or empty PATH entry starts at the workspace, as it does
    for the environment's commands. ``None`` when there is no ``uip``, its real path does not
    resolve, or no tree is found.
    """
    if env.capabilities.isolation == "none":
        path = env.spec.environ.get("PATH")
        entries = [*build.path_prepend, *(path.split(os.pathsep) if path else [])]
        search = [str(host_path(env, entry)) for entry in entries]
        return await asyncio.to_thread(_tree_of_uip_on_host, search)
    located = await env.exec(["sh", "-c", "command -v uip"], path_prepend=build.path_prepend)
    found = located.stdout.strip()
    if located.exit_code != 0 or not found:
        return None
    try:
        real = await env.realpath(found)
    except FileNotFoundError:
        return None
    return _tree(PurePosixPath(real))


async def _uip_on_prepend(env: Environment, build: WorkspaceBuild) -> bool:
    """Whether the ``uip`` the build resolves is on its prepend, where a ``record_cli`` shim or a mock sits."""
    if not build.path_prepend:
        return False
    if env.capabilities.isolation == "none":
        search = os.pathsep.join(str(host_path(env, entry)) for entry in build.path_prepend)
        return await asyncio.to_thread(shutil.which, "uip", path=search) is not None
    located = await env.exec(["sh", "-c", "command -v uip"], path_prepend=build.path_prepend)
    found = PurePosixPath(located.stdout.strip()).parent
    return located.exit_code == 0 and found in {PurePosixPath(entry) for entry in build.path_prepend}


def _tree_of_uip_on_host(search: Sequence[str]) -> str | None:
    """The tree of the ``uip`` that ``shutil.which`` finds on ``search`` (PATHEXT applies), else its sibling tree."""
    found = shutil.which("uip", path=os.pathsep.join(search))
    if found is None:
        return None
    sibling = Path(found).absolute().parent / HOME_PLUGINS
    return _tree(
        PurePosixPath(Path(found).resolve().as_posix()), sibling.as_posix() if holds(Path.is_dir, sibling) else None
    )


def _tree(real: PurePosixPath, sibling: str | None = None) -> str | None:
    """The nearest ``node_modules/@uipath`` among ``real``'s ancestors, else ``sibling``."""
    for ancestor in real.parents:
        if ancestor.name == "@uipath" and ancestor.parent.name == "node_modules":
            return ancestor.as_posix()
    if sibling is None:
        logger.debug("`uip` at %s is not inside a node_modules/@uipath tree", real)
    return sibling

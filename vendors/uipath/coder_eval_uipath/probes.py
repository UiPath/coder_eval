"""The ``uip`` version probes, over the environment's own files and PATH.

The CLI shell (``@uipath/cli``) and its tool plugins (``@uipath/*-tool``) are versioned apart,
so a regression timeline needs both. The manifest under the plugin-tools directory is the
source of truth for each; ``uip --version`` is the fallback for a CLI installed outside a
``node_modules/@uipath`` tree, and newer builds can print a JSON envelope or a sync line
before or instead of the version, so only a version-shaped line is ever recorded. In a container
the manifests are read in one command, because each command is one ``docker exec``; on tempdir
they are read in this process (ADR 0010#local-step-reads-host).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TypeGuard

from coder_eval.spi import Environment, probe_executable


_VERSION_TOKEN = re.compile(r"^v?\d+\.\d+\.\d+\S*$")
_MANIFESTS_SCRIPT = r"""CDPATH= cd -- "$1" 2>/dev/null || exit 0
for manifest in cli/package.json *-tool/package.json; do
  [ -f "$manifest" ] || continue
  case "$manifest" in *-tool/package.json) [ -L "${manifest%/package.json}" ] && continue ;; esac
  printf '%s\0' "$manifest"; cat -- "$manifest"; printf '\0'
done"""


def looks_like_version(value: object) -> TypeGuard[str]:
    """Whether ``value`` is a string of the ``major.minor.patch`` shape, an optional ``v`` in front."""
    return isinstance(value, str) and bool(_VERSION_TOKEN.fullmatch(value.strip()))


async def uip_version(
    env: Environment, path_prepend: Sequence[str] = (), overlay: Mapping[str, str] | None = None
) -> str | None:
    """The first version-shaped line of ``uip --version`` in the environment, else ``None``.

    ``overlay`` is put over the environment's variables for the probe.
    """
    return await probe_executable(env, "uip", path_prepend=path_prepend, accept=looks_like_version, overlay=overlay)


async def read_manifests(env: Environment, tools_dir: str) -> dict[str, dict[str, object]]:
    """``{directory: manifest}`` for ``cli``, then every ``*-tool`` directly under ``tools_dir`` by name.

    A relative ``tools_dir`` starts at the workspace. A ``*-tool`` directory that is a symlink or a
    junction, or whose name starts with a dot, is skipped. A manifest that will not parse, is not an
    object, or cannot be read is ``{}``. A ``tools_dir`` that cannot be listed, or a command that
    fails, times out or cannot spawn, gives ``{}``: reproducibility metadata never fails a run.
    """
    if env.capabilities.isolation == "none":
        return await asyncio.to_thread(_manifests_on_host, host_path(env, tools_dir))
    result = await env.exec(["sh", "-c", _MANIFESTS_SCRIPT, "sh", tools_dir])
    if result.exit_code != 0:
        return {}
    fields = result.stdout.split("\0")
    return {path.split("/", 1)[0]: _parsed(text) for path, text in zip(fields[0::2], fields[1::2], strict=False)}


def tool_plugin_versions(manifests: Mapping[str, Mapping[str, object]]) -> dict[str, str]:
    """``{plugin: version}`` for every ``*-tool`` manifest, keyed by the short package name.

    The ``@uipath/`` scope is dropped. A manifest that names something that is not a ``-tool`` is
    skipped, and so is one with no string version: an unmeasured version is no entry, never a word.
    """
    plugins: dict[str, str] = {}
    for directory, data in manifests.items():
        name = data.get("name")
        if not directory.endswith("-tool") or not isinstance(name, str) or not name.endswith("-tool"):
            continue
        version = data.get("version")
        if isinstance(version, str):
            plugins[name.rsplit("/", 1)[-1]] = version
    return plugins


def cli_version_from_manifest(manifests: Mapping[str, Mapping[str, object]]) -> str | None:
    """``@uipath/cli``'s version from its own manifest, or ``None`` when absent or not a version."""
    version = manifests.get("cli", {}).get("version")
    return version if looks_like_version(version) else None


async def runtime_uip_versions(
    env: Environment,
    plugin_tools_dir: str | None,
    path_prepend: Sequence[str] = (),
    overlay: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """``{"cli": <version>, <plugin>: <version>, …}`` as the run saw them: the shape of `Versions.tool_plugins`.

    The CLI's version comes from its manifest first and from ``uip --version`` when there is
    none; a CLI neither measures is left out, never recorded as a word. With no plugin-tools
    directory the CLI comes from ``uip --version`` in the environment alone. Strict about its input:
    tool plugins come only from the directory, never from a fallback to the host's own installs,
    which is exactly the pollution this reads past. ``overlay`` reaches the ``uip --version``
    fallback.
    """
    manifests = await read_manifests(env, plugin_tools_dir) if plugin_tools_dir else {}
    cli = cli_version_from_manifest(manifests) or await uip_version(env, path_prepend, overlay)
    return ({"cli": cli} if cli is not None else {}) | tool_plugin_versions(manifests)


def host_path(env: Environment, path: str) -> Path:
    """``path`` on this host, a relative one taken from the workspace, where the environment's commands run."""
    return Path(env.workspace_root, path)


def holds(test: Callable[[Path], bool], path: Path) -> bool:
    """``test(path)``, false when the stat raises ``OSError``, as the shell's ``[ -f ]`` and ``test -d``."""
    try:
        return test(path)
    except OSError:
        return False


def _manifests_on_host(tools_dir: Path) -> dict[str, dict[str, object]]:
    """`_MANIFESTS_SCRIPT` in this process: the same entries and skips, and the order by code point."""
    try:
        tools = sorted(
            entry.name
            for entry in tools_dir.iterdir()
            if entry.name.endswith("-tool")
            and not entry.name.startswith(".")
            and not (holds(Path.is_symlink, entry) or holds(Path.is_junction, entry))
        )
    except OSError:
        return {}
    manifests: dict[str, dict[str, object]] = {}
    for directory in ["cli", *tools]:
        manifest = tools_dir / directory / "package.json"
        if holds(Path.is_file, manifest):
            manifests[directory] = _read_parsed(manifest)
    return manifests


def _read_parsed(manifest: Path) -> dict[str, object]:
    try:
        return _parsed(manifest.read_bytes().decode("utf-8", errors="replace"))
    except OSError:
        return {}


def _parsed(text: str) -> dict[str, object]:
    try:
        loaded = json.loads(text)
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}

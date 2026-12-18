"""The process one Delegate turn runs as: ``node <host.mjs> <sdk-entry>``, with its request on stdin.

The host script is uploaded under the agent HOME. The request holds the prompt, the session id
and the SDK options, and no credential: the runner stores it. The credential is the first stdin
line, which the runner never stores (ADR 0009#cli-credentials-first-stdin-line). The backend is in
the options. ``enableConnections`` is always false, so an eval never
reaches the tenant's connections; sub-agents are always off; and ``maxSteps`` is
never sent (the SDK does not enforce it).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any

from coder_eval.spi import CliLaunch, LaunchSpec, vendor_mount_point
from coder_eval_uipath.delegate.config import DelegateAgentConfig
from coder_eval_uipath.delegate.contract import EXECUTABLE, HOST_SUBPATH, LIVE_CREDENTIAL_NAMES, NO_SUB_AGENTS
from coder_eval_uipath.delegate.settings import DelegateSettings


logger = logging.getLogger(__name__)

SDK_ENTRY = Path("node_modules") / "@uipath" / "delegate-sdk" / "dist" / "index.mjs"
"""Where an ``npm install @uipath/delegate-sdk`` puts the module the host imports, under its root."""

HOST_SOURCE = files("coder_eval_uipath.delegate").joinpath("host.mjs").read_bytes()
"""The packaged host script, read once."""

UIP_LOGIN_TOKEN = "UIPATH_ACCESS_TOKEN="  # noqa: S105 — a line prefix, not a secret
"""The line of a ``uip login`` file (``~/.uipath/.auth``) that holds the token."""


def sdk_entry(environ: Mapping[str, str], cwd: Path, home: Path) -> Path | None:
    """The SDK's ``dist/index.mjs`` on the host, or ``None`` when no install is found.

    ``DELEGATE_SDK_PATH`` names the file, ``DELEGATE_SDK_NODE_MODULES`` the install root; either
    one set and wrong is ``None``, never another install. With neither, the search walks up from
    ``cwd`` and ends at ``home``, as Node's own resolution does.
    """
    explicit = environ.get("DELEGATE_SDK_PATH")
    if explicit:
        path = Path(explicit).expanduser().resolve()
        return path if path.is_file() else None
    root = environ.get("DELEGATE_SDK_NODE_MODULES")
    if root:
        path = (Path(root).expanduser().resolve() / SDK_ENTRY).resolve()
        return path if path.is_file() else None
    start = cwd.resolve()
    roots = [start, *start.parents]
    if home.resolve() not in roots:
        roots.append(home.resolve())
    return next((found for candidate in roots if (found := (candidate / SDK_ENTRY).resolve()).is_file()), None)


def install_modules(entry: Path) -> Path | None:
    """The nearest ``node_modules`` directory that holds ``entry``, or ``None``.

    The directory itself, never its parent, which can be the user's HOME: it is what docker mounts
    (ADR 0023#delegate-runs-under-docker).
    """
    return next((parent for parent in entry.parents if parent.name == "node_modules"), None)


def container_entry(entry: Path, vendor_dir: Path | None) -> str | None:
    """``entry`` as the container sees it under the mounted ``vendor_dir``, or ``None`` when it is not under it."""
    if vendor_dir is None or not entry.is_relative_to(vendor_dir):
        return None
    return f"{vendor_mount_point(vendor_dir)}/{entry.relative_to(vendor_dir).as_posix()}"


def build_launch(spec: LaunchSpec, *, entry: str | None) -> CliLaunch:
    """One turn's process. ``entry`` is the SDK module as the environment names it; ``None`` sends an
    empty argument, which the host refuses as ``config``.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME to upload the host under.
    """
    config = spec.config_as(DelegateAgentConfig)
    settings = DelegateSettings.of(spec.harness_settings)
    host = host_path(spec)
    return CliLaunch(
        argv=(EXECUTABLE, host, entry or ""),
        stdin=json.dumps(request(spec, config, settings)).encode(),
        config_files=((host, HOST_SOURCE),),
        credentials=auth_values(settings),
    )


def file_token(raw: str | None) -> str | None:
    """The token in the first readable file of the ``os.pathsep`` list ``raw``, or ``None``.

    In a ``uip login`` file the token is the value of its `UIP_LOGIN_TOKEN` line; any other file is
    the token when its stripped text is one line with no ``=``. A readable file that holds neither,
    such as a half-written one, gives ``None``, never an empty token or another line. Nothing of the
    file's content is logged or raised.
    """
    for entry in (raw or "").split(os.pathsep):
        stripped = entry.strip()
        if not stripped:
            continue
        path = Path(stripped).expanduser()
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        line = next((line for line in text.splitlines() if line.startswith(UIP_LOGIN_TOKEN)), None)
        if line is not None:
            return line.removeprefix(UIP_LOGIN_TOKEN).strip() or None
        token = text.strip()
        return token if len(token.splitlines()) == 1 and "=" not in token else None
    return None


def auth_values(settings: DelegateSettings) -> dict[str, str]:
    """The credentials line's values: each `LIVE_CREDENTIAL_NAMES` name whose setting is set.

    The token is read from ``delegate_auth_token_file`` at each call, so a file refreshed during a
    run reaches the next turn; ``delegate_auth_token`` is the fallback.
    """
    values = dict(
        zip(
            LIVE_CREDENTIAL_NAMES,
            (
                file_token(settings.delegate_auth_token_file) or settings.delegate_auth_token,
                settings.delegate_tenant_id,
                settings.delegate_org_id,
                settings.delegate_org_slug,
                settings.delegate_tenant_slug,
            ),
            strict=True,
        )
    )
    return {name: value for name, value in values.items() if value}


def host_path(spec: LaunchSpec) -> str:
    """Where the host script lands inside the environment.

    Raises:
        ValueError: the build recorded no agent HOME.
    """
    return spec.under_home(HOST_SUBPATH)


def request(spec: LaunchSpec, config: DelegateAgentConfig, settings: DelegateSettings) -> dict[str, Any]:
    """What the host reads on stdin after the credentials line. ``sessionId`` ``None`` asks the SDK
    for a new session."""
    options: dict[str, Any] = {
        "workingDirectory": spec.workspace_cwd,
        "enableComputerUse": config.enable_computer_use,
        "enableConnections": False,
        "toolSettings": NO_SUB_AGENTS,
    }
    if config.model:
        options["model"] = config.model
    if config.effort:
        options["effort"] = config.effort
    if config.project_id:
        options["projectId"] = config.project_id
    if settings.delegate_env:
        options["environment"] = settings.delegate_env
    if settings.delegate_backend_url:
        options["backendUrl"] = settings.delegate_backend_url
    if settings.delegate_interop_url and spec.isolation == "none":
        options["interopUrl"] = settings.delegate_interop_url
    if spec.path_prepend:
        options["shellPathPrepend"] = list(spec.path_prepend)
    if spec.skill_roots:
        first, *rest = spec.skill_roots
        options["bundledSkillsPath"] = first
        if rest:
            logger.warning("delegate: the SDK takes one skills folder; using %s and ignoring: %s", first, rest)
    return {"prompt": spec.prompt, "sessionId": spec.session, "options": options}

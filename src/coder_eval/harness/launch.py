"""What the runner hands a harness, and what the harness hands back (arch#harness-what-plugin-implements).

A `LaunchSpec` carries everything one attempt needs. The spec of an agent under test holds nothing the
grade needs: no criterion, no reference and no task directory ever reaches the agent's environment
(arch#rule-grading-material-never). An agent judge's spec names the reference staged in the judge's own
environment. A `Launch`
is pure data the runner spawns; `None` is the agentless kind, which starts no process.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.paths import is_glob
from coder_eval.env.protocol import container_url
from coder_eval.harness.adapter_process import request_line
from coder_eval.harness.protocol import InProcessTool
from coder_eval.kernel.cost_tag import CostTag
from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.credentials import is_credential_name
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.inputs.routing import ApiRoute, DirectRoute
from coder_eval.schema.records.execution import Isolation
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.plan import StagedPlugins, TaskPlan
from coder_eval.schema.records.stream import FOLLOWED_STREAM_PATTERN
from coder_eval.schema.settings import REDACTED, HarnessSettings, Settings
from coder_eval_adapter.base import CREDENTIALS


_NO_HOME = "the build recorded no agent HOME, and this harness keeps its files under it"
"""Why `LaunchSpec.under_home` refuses."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LaunchSpec:
    """One attempt's inputs: the prompt, the resolved config and where the process runs."""

    prompt: str
    config: BaseAgentConfig
    route: ApiRoute | None = None
    settings: Settings
    harness_settings: HarnessSettings | None = None
    """The kind's own settings (`Harness.settings_model`), or ``None`` when it declares none or the
    caller passed none. A harness reads it with ``MySettings.of(spec.harness_settings)``."""
    workspace_cwd: str
    home: str | None
    staged_plugin_dirs: tuple[str, ...] = ()
    """The dirs Claude Code loads as plugins: staged copies under an isolated driver, the authored
    roots under tempdir."""
    session: str | None = None
    isolation: Isolation = "none"
    path_prepend: tuple[str, ...] = ()
    login_shell_home: str | None = None
    """`WorkspaceBuild.login_shell_home`; only a harness whose CLI runs commands in a login shell
    reads it."""
    skill_roots: tuple[str, ...] = ()
    """The folders a skills-folder CLI loads skills from, in order: the staged merged view under an
    isolated driver, the authored source folders under tempdir. Empty when the run
    offers no plugin."""

    in_process_tools: tuple[InProcessTool, ...] = ()
    """The tools an adapter relays to this process, where their handlers run (the judge's verdict
    tool). Runtime-only, never recorded."""
    env_overlay: Mapping[str, str] = field(default_factory=dict)
    """What the launch adds to the process environment: `WorkspaceBuild.env_overlay` for the agent, because
    a harness sees the spec and no build, and the staged reference for an agent judge."""
    withheld: tuple[str, ...] = ()
    """The credential variables `overlay` blanks last."""
    credentials: Mapping[str, str] = field(default_factory=dict, repr=False)
    """The agent's model credential (`inherited_credentials`), which only its launch carries: the
    ``credentials`` message of an adapter harness, or the exec env of a CLI harness (a 0600 env-file
    under docker). Never in an adapter's spawn environment, a turn request or a repr."""
    cost_tag: CostTag | None = None
    """What this attempt's provider calls are tagged with on a gateway route; ``None`` elsewhere.

    The runner re-stamps its turn and attempt on every attempt, so a retry sends its own tag. A
    harness renders it with `CostTag.header` and never builds the value itself."""
    dialog: bool = False
    """Whether a simulated user drives this turn's conversation, so a harness that answers its agent's
    questions itself hands them to the user instead."""
    attempt: int = 1
    """Which attempt of its turn this spec launches. The runner sets it; a harness that stamps its
    own steps reads it, as the conformance kit's fake does."""

    def config_as[C: BaseAgentConfig](self, model: type[C]) -> C:
        """The resolved config as the harness's own model.

        Raises:
            TypeError: the plan resolved another kind's config, which this harness cannot launch.
        """
        if not isinstance(self.config, model):
            raise TypeError(f"this harness takes {model.__name__}, not {type(self.config).__name__}")
        return self.config

    def under_home(self, sub: str) -> str:
        """``sub`` under the agent HOME, as a path inside the environment.

        Raises:
            ValueError: the build recorded no agent HOME.
        """
        if self.home is None:
            raise ValueError(_NO_HOME)
        return f"{self.home}/{sub}"


@dataclass(frozen=True, slots=True)
class FollowedFile:
    """A file of JSON lines that the runner reads while the turn runs, one record per line.

    ``path`` is ``/``-joined and absolute in the environment (a POSIX path, or a Windows path with a
    drive). A component with a glob character makes the rest a pattern that
    `PurePosixPath.full_match` reads (``**`` included), under the components before it (`split`);
    every match is followed. Two entries may share ``stream``.

    Raises:
        ValueError: ``stream`` does not match `FOLLOWED_STREAM_PATTERN`; the part of ``path``
            before its first glob component (all of it, when it has none) is not absolute, because
            a relative path is the runner's own working folder on the local driver and the exec
            folder under docker; or that part is ``/``, because each poll would walk every file.
    """

    stream: str
    path: str

    def __post_init__(self) -> None:
        if re.fullmatch(FOLLOWED_STREAM_PATTERN, self.stream) is None:
            raise ValueError(f"the stream name {self.stream!r} does not match {FOLLOWED_STREAM_PATTERN}")
        root, _ = self.split()
        if not (PurePosixPath(root).is_absolute() or PureWindowsPath(root).is_absolute()):
            raise ValueError(f"the followed path {self.path!r} does not start with an absolute folder")
        if root == "/":
            raise ValueError(f"the followed path {self.path!r} starts its pattern at /, so each poll walks every file")

    def split(self) -> tuple[str, str | None]:
        """``(root, pattern)``: the components before the first one with a glob character, and the
        rest; ``(path, None)`` when no component has one."""
        parts = self.path.split("/")
        first_glob = next((index for index, part in enumerate(parts) if is_glob(part)), None)
        if first_glob is None:
            return self.path, None
        return "/".join(parts[:first_glob]), "/".join(parts[first_glob:])


@dataclass(frozen=True, slots=True)
class CliLaunch:
    """A process the runner spawns, whose stdout lines and followed files it decodes."""

    argv: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    """The overlay the runner merges over the environment's own base. Never ``os.environ``."""
    stdin: bytes | None = None
    """What the runner writes on the process's stdin. With ``None``, and no ``credentials``, the process gets
    ``DEVNULL``: OpenCode and Pi read a stdin that is no TTY to its end, so an open pipe would hang them."""
    config_files: tuple[tuple[str, bytes], ...] = ()
    """``(remote path, bytes)`` uploaded into the environment before the spawn."""
    credentials: Mapping[str, str] | None = None
    """The values the process reads from its first stdin line (ADR 0009#cli-credentials-first-stdin-line).
    ``None`` writes no line; a mapping, even empty, writes one. Never stored and never in a repr."""
    follow: tuple[FollowedFile, ...] = ()
    """The files the runner reads while the process runs, each record a ``follow`` line of its stream."""

    def __repr__(self) -> str:
        """Every field, each credential-named ``env`` value and every ``credentials`` value masked (as `EnvSpec`)."""
        credentials = None if self.credentials is None else dict.fromkeys(self.credentials, REDACTED)
        return (
            f"{type(self).__name__}(argv={self.argv!r}, env={_masked(self.env)!r}, stdin={self.stdin!r}, "
            f"config_files={self.config_files!r}, credentials={credentials!r}, follow={self.follow!r})"
        )


@dataclass(frozen=True, slots=True)
class AdapterLaunch:
    """One turn's data for the replicate's adapter, as JSON values only.

    ``request`` reaches the adapter as ``turn.data`` and ``methods`` (the plugin's notification
    names) as ``turn.methods``. ``env`` is the binary's overlay: each credential-named entry travels
    in the ``credentials`` message, never in a request. ``credentials`` holds the values only the
    adapter uses, which no environment gets.
    """

    request: Mapping[str, Any]
    env: Mapping[str, str] = field(default_factory=dict)
    credentials: Mapping[str, str] = field(default_factory=dict)
    methods: Mapping[str, str] = field(default_factory=dict)
    config_files: tuple[tuple[str, bytes], ...] = ()

    def __repr__(self) -> str:
        """Every field, each credential-named ``env`` value and every ``credentials`` value masked (as `EnvSpec`)."""
        return (
            f"{type(self).__name__}(request={self.request!r}, env={_masked(self.env)!r}, "
            f"credentials={dict.fromkeys(self.credentials, REDACTED)!r}, methods={self.methods!r}, "
            f"config_files={self.config_files!r})"
        )


type Launch = CliLaunch | AdapterLaunch | None
"""What `Harness.launch` returns. ``None`` starts no process: one empty completed turn."""


def _masked(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` with each credential-named value shown as `REDACTED`."""
    return {name: REDACTED if is_credential_name(name) else value for name, value in env.items()}


def credentials_payload(values: Mapping[str, str]) -> dict[str, Any]:
    """The credentials message both a CLI's first stdin line and an adapter's first request carry."""
    return {"type": CREDENTIALS, "values": dict(values)}


def credentials_line(values: Mapping[str, str]) -> bytes:
    """`credentials_payload` as one JSON line, which the runner writes first and never stores."""
    return request_line(credentials_payload(values))


def launch_spec(
    task_plan: TaskPlan,
    build: WorkspaceBuild,
    *,
    prompt: str,
    settings: Settings,
    isolation: Isolation,
    session: str | None = None,
    in_process_tools: Sequence[InProcessTool] = (),
    cost_tag: CostTag | None = None,
    withheld: Sequence[str] = (),
    credentials: Mapping[str, str] | None = None,
    harness_settings: HarnessSettings | None = None,
    dialog: bool = False,
) -> LaunchSpec:
    """One attempt's inputs, read from the plan and from what the builder actually produced.

    Each ``withheld`` name is blanked (``""``) last, in `overlay`, never removed, so the child does
    not inherit it from the driver's base environment either; the blank wins over the build's and
    the launch's values. ``credentials`` is the agent's own model credential, name to value, which
    the caller picks with `inherited_credentials`; it never shares a name with ``withheld``.

    Raises:
        ValueError: the plan entry carries no resolved task or no agent block, so there is
            nothing to launch.
    """
    task = task_plan.task
    if task is None or task.agent is None:
        raise ValueError(
            f"plan entry {task_plan.key.task_id!r} carries no resolved agent config: {task_plan.load_error}"
        )
    return LaunchSpec(
        prompt=prompt,
        config=task.agent,
        route=task_plan.routes.agent,
        settings=agent_settings(settings, task_plan.driver, task.sandbox.docker.network),
        harness_settings=harness_settings,
        workspace_cwd=str(build.root),
        home=build.home,
        staged_plugin_dirs=build.plugin_dirs,
        session=session,
        isolation=isolation,
        path_prepend=tuple(build.path_prepend),
        login_shell_home=build.login_shell_home,
        skill_roots=build.skill_roots,
        in_process_tools=tuple(in_process_tools),
        env_overlay=dict(build.env_overlay),
        withheld=tuple(withheld),
        credentials=dict(credentials or {}),
        cost_tag=cost_tag,
        dialog=dialog,
    )


def is_direct(route: ApiRoute | None) -> bool:
    """Whether the agent picks its own credential: a direct route, or a harness that reads no route."""
    return route is None or isinstance(route, DirectRoute)


def inherited_credentials(names: Sequence[str], route: ApiRoute | None, environ: Mapping[str, str]) -> tuple[str, ...]:
    """The names of ``names``, in their order, that ``environ`` holds with a non-empty value.

    Empty on a route that is not direct (`is_direct`): that route's credential comes from
    `Settings`. The agent uses the first; the rest are withheld. Only names, never a value.
    """
    if not is_direct(route):
        return ()
    return tuple(name for name in names if environ.get(name))


def first_credential(names: Sequence[str], route: ApiRoute | None, environ: Mapping[str, str]) -> dict[str, str]:
    """The first of `inherited_credentials` with its value: what `LaunchSpec.credentials` carries."""
    return {name: environ[name] for name in inherited_credentials(names, route, environ)[:1]}


def home_copies(
    contract: HarnessContract, route: ApiRoute | None, credentials: Mapping[str, str], *, no_mount: bool
) -> tuple[str, ...]:
    """The HOME files an isolated driver copies for one launch: none under the opt-out; the
    contract's `home_files`, then its `login_files` when the agent's credential is the host's
    login: a direct route (`is_direct`) on which the launch carries no credential.

    ``credentials`` is the launch's own credential (`first_credential`), so the copy and the
    launch read one decision."""
    if no_mount:
        return ()
    login = is_direct(route) and not credentials
    return (*contract.home_files, *(contract.login_files if login else ()))


def agent_settings(settings: Settings, driver: str, network: str) -> Settings:
    """``settings`` as the agent sees them: it reads the proxy from inside its environment.

    Under ``driver: docker`` the LiteLLM URL is the one the container uses (`container_url`);
    otherwise, or with no proxy set, the same object is returned.
    """
    if driver != "docker" or not settings.litellm_base_url:
        return settings
    url = container_url(settings.litellm_base_url, network)
    return settings if url == settings.litellm_base_url else settings.model_copy(update={"litellm_base_url": url})


def overlay(spec: LaunchSpec, launch_env: Mapping[str, str]) -> Mapping[str, str]:
    """The environment overlay one child is spawned with: the HOME, the spec's, the launch's, then
    a blank for each withheld credential.

    Never ``os.environ`` and never ``PATH``, which travels as `LaunchSpec.path_prepend` (R06).
    """
    home = {"HOME": spec.home} if spec.home is not None else {}
    return {**home, **spec.env_overlay, **launch_env, **dict.fromkeys(spec.withheld, "")}


def requested_of(config: BaseAgentConfig, staged: StagedPlugins | None, *, model: str | None) -> Requested:
    """What the plan asked the harness for, beside which the decoder's `Applied` is recorded.

    ``model`` is the model the launch pins (`Harness.effective_model`).
    """
    return Requested(
        model=model,
        permission_mode=config.permission_mode,
        allowed_tools=list(config.allowed_tools) if config.allowed_tools is not None else None,
        disallowed_tools=list(config.disallowed_tools) if config.disallowed_tools is not None else None,
        skills_offered=list(staged.skills_offered) if staged is not None else None,
    )

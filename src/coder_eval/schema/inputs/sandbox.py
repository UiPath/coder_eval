"""``sandbox:``: the driver, the language environments, the resource limits and the templates.

``record_cli`` lives in :mod:`coder_eval.schema.inputs.recorded_cli`, split off for the module
cap. `env/` builds the workspace these models describe.
"""

from __future__ import annotations

import re
import warnings
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import AliasChoices, ConfigDict, Field, StrictInt, field_validator, model_validator

from coder_eval import __version__
from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.container_paths import is_reserved_container_path
from coder_eval.schema.inputs.finite import FiniteFloat
from coder_eval.schema.inputs.ignore_patterns import normalize_ignore_pattern_entry
from coder_eval.schema.inputs.merge_strategy import AppendField
from coder_eval.schema.inputs.recorded_cli import RecordedCli
from coder_eval.schema.inputs.templates import RepoSource, TemplateSource


GradeIsolation = Literal["same", "fresh"]
"""Where a docker grade runs: in the agent's own container, or in a new one."""

SandboxDriverName = Literal["tempdir", "docker"]
"""The two environment drivers a replicate can run in."""


def _default_docker_image_tag() -> str:
    """``coder-eval-agent:<version>``: the framework image of this release."""
    return f"coder-eval-agent:{__version__}"


class ResourceLimits(Input):
    """Resource limits for sandbox execution.

    ``timeout`` bounds nothing, and ``plan`` warns when a task sets it; ``run_limits`` bounds the
    agent. Under ``driver: tempdir`` the other fields are accepted but not enforced -- the agent
    can consume arbitrary host memory/CPU/PIDs/disk -- and ``plan`` warns for each one that is set.

    Under ``driver: docker`` ``max_memory_mb``, ``max_cpus``, ``max_pids`` and ``max_disk_mb``
    translate to ``--memory``, ``--cpus``, ``--pids-limit`` and ``--storage-opt size=``; a daemon
    that ignores the disk limit refuses the task rather than run it unlimited.
    """

    timeout: int | None = Field(
        default=None,
        ge=1,
        description="Bounds nothing: bound the agent with `run_limits`. Accepted, with a warning at `plan` and `run`.",
    )
    max_memory_mb: int | None = Field(
        default=None,
        gt=0,
        description="Maximum memory in MB. Mapped to `docker run --memory` under driver:docker; else a warning.",
    )
    max_cpus: FiniteFloat | None = Field(
        default=None,
        gt=0,
        description="Max CPU shares (fractional). Mapped to `docker --cpus` under driver:docker; else a warning.",
    )
    max_pids: int | None = Field(
        default=None,
        gt=0,
        description="Max PID count. Mapped to `docker run --pids-limit` under driver:docker; else a warning.",
    )
    max_disk_mb: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Maximum disk usage in MB. Mapped to `docker run --storage-opt size=` under driver:docker, and "
            "refused when the daemon cannot enforce it; else a warning."
        ),
    )


class PythonEnvConfig(Input):
    """Configuration for the Python virtual environment in the sandbox."""

    env_packages: list[str] = Field(default_factory=list, description="Packages to install")


class NodeEnvConfig(Input):
    """Configuration for Node.js environment in the sandbox."""

    env_packages: list[str] = Field(
        default_factory=list, description="npm packages to install (e.g., '@uipath/cli@0.1.5')"
    )


def validate_template_sources_list(sources: list[TemplateSource]) -> None:
    """Validate a list of template sources for correctness.

    Checks:
      - At most one RepoSource
      - RepoSource must be first (git clone requires empty directory)
      - Warns if more than 10 sources

    Args:
        sources: List of template sources to validate.

    Raises:
        ValueError: If validation fails.
    """
    repo_sources = [src for src in sources if isinstance(src, RepoSource)]
    if len(repo_sources) > 1:
        raise ValueError("Only one RepoSource is allowed in template_sources.")

    if len(repo_sources) == 1 and not isinstance(sources[0], RepoSource):
        raise ValueError(
            "RepoSource must be the first element in template_sources (git clone requires an empty directory)."
        )

    if len(sources) > 10:
        warnings.warn(
            f"Many template sources ({len(sources)}) - this may be a misconfiguration",
            UserWarning,
            stacklevel=2,
        )


class DockerBuildConfig(Input):
    """``docker build`` customization for a ``dockerfile_path`` task image.

    Only consulted when ``DockerDriverConfig.dockerfile_path`` is set. BuildKit
    (required for ``secrets``) is inherited from the invoking environment by
    default; set ``buildkit`` to force it on or off.

    SECURITY: these fields are task-author-controlled and flow straight into the
    ``docker build`` argv. Task YAMLs are trusted infra; treat ``extra_args``
    like any other shell-adjacent config.
    """

    buildkit: bool | None = Field(
        default=None,
        description=(
            "Controls the DOCKER_BUILDKIT env var for `docker build`. None (default) inherits the "
            "invoker's environment -- export DOCKER_BUILDKIT before running coder-eval to control it. "
            "true forces it on; false forces it off. BuildKit is REQUIRED for `secrets`: set this true "
            "(or export DOCKER_BUILDKIT=1) when using build secrets, else the build fails."
        ),
    )

    args: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Build-time variables -> `--build-arg KEY=VALUE`. Values are environment-expanded "
            "($VAR / ${VAR}) against the host env, so you can forward host values "
            "(e.g. {VERSION: '${BUILD_VERSION}'}). For credentials, prefer `secrets` -- build-args "
            "are recorded in the image history."
        ),
    )
    secrets: list[str] = Field(
        default_factory=list,
        description=(
            "BuildKit secret specs -> `--secret <spec>`, each exactly 'id=<id>,env=<NAME>' (in "
            "either order): the docker build client (never the container) gets the host's NAME. "
            "Any other form is refused. Exposed only to RUN steps that mount them; BuildKit keeps "
            "no mount in a layer, but a step that writes the value to a file bakes it in. Reference "
            "in the Dockerfile via `RUN --mount=type=secret,id=<id> ...`."
        ),
    )
    extra_args: list[str] = Field(
        default_factory=list,
        description=(
            "Additional raw `docker build` flags inserted before the build context, e.g. "
            "['--target', 'runtime'] or ['--network', 'host']. Escape hatch for options without a "
            "dedicated field."
        ),
    )

    @field_validator("secrets")
    @classmethod
    def _literal_env_secrets(cls, secrets: list[str]) -> list[str]:
        for spec in secrets:
            secret_env_name(spec)
        return secrets


_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_ID = re.compile(r"[A-Za-z0-9_.-]+")
_SECRET_FIELDS = {"id": _SECRET_ID, "env": _VARIABLE_NAME}


def secret_env_name(spec: str) -> str:
    """The host variable a build secret spec forwards: the ``NAME`` of ``id=<id>,env=<NAME>``.

    A secret file travels as such a variable, not through the build context, which a layer can keep.

    Raises:
        ValueError: the spec is any other form. The message names the spec.
    """
    refused = ValueError(f"build secret spec {spec!r} is not 'id=<id>,env=<NAME>'")
    fields: dict[str, str] = {}
    for field in spec.split(","):
        key, _, value = field.partition("=")
        pattern = _SECRET_FIELDS.get(key)
        if pattern is None or key in fields or not pattern.fullmatch(value):
            raise refused
        fields[key] = value
    if set(fields) != set(_SECRET_FIELDS):
        raise refused
    return fields["env"]


class DockerDriverConfig(Input):
    """Per-task overrides for ``driver: docker``.

    Only consulted when ``SandboxConfig.driver == "docker"``. ``env_passthrough``
    names the host environment variables that a container may receive; a
    credential-named one never enters its config. Under coder-eval's own docker
    driver, the first set name of the task harness's ``credential_variables``
    reaches its agent through the launch with no entry. Use
    ``env_passthrough_extra`` to add vars to the default list without replacing it.

    Under coder-eval's docker driver, the default allowlist carries the route and plain
    variables and the task secrets; a Harbor export forwards every name in it. A declared
    harness credential needs no entry.
    """

    removed_keys = MappingProxyType(
        {
            key: f"{key} is not a field; 0.20 has no egress proxy."
            for key in ("egress_allowlist", "grading_network", "grading_egress_allowlist")
        }
    )

    image: str = Field(
        default_factory=_default_docker_image_tag,
        description=(
            "Container image (default: coder-eval-agent:<pkg-version>). Override to use a custom image "
            "(e.g., for BYOD: Bring Your Own Docker)."
        ),
    )
    grade_isolation: GradeIsolation = Field(
        default="same",
        description=(
            "Where the grade runs: 'same' in the execute container after the agent's process tree "
            "is reaped and swept; 'fresh' in a new container from a snapshot, for untrusted or "
            "adversarial agents"
        ),
    )
    integrity: bool = Field(
        default=False,
        description=(
            "Record Grade.integrity: the paths outside the workspace that changed after the agent, from docker "
            "diff. Off by default, because every final grade waits for the diff, which can take seconds on a busy "
            "daemon. A detached grade (run --resume, evaluate) records None, because its container is not the one the "
            "agent ran in. Docker driver only; ignored under driver:tempdir."
        ),
    )
    dockerfile_path: str | None = Field(
        default=None,
        description=(
            "Optional path to a Dockerfile to build a custom image for this task, relative to the "
            "task YAML directory (resolved to an absolute path at load time). When set it overrides "
            "`image`: the image is built with the Dockerfile's parent directory as the build context, "
            "so relative COPY paths resolve. Example: `./environment/Dockerfile`."
        ),
    )
    build: DockerBuildConfig = Field(
        default_factory=DockerBuildConfig,
        description=(
            "`docker build` customization (build args / BuildKit secrets / extra flags) applied when "
            "`dockerfile_path` is set. Ignored when building is not in play."
        ),
    )
    network: Literal["bridge", "none", "host"] = Field(
        default="bridge",
        description=(
            "Container network. 'bridge' for tasks needing LLM/pkg access; 'none' for fully sealed runs; "
            "'host' shares the host's network namespace, so a loopback LITELLM_BASE_URL is reachable as "
            "written; it also exposes the host's own loopback services to the agent's commands, and it "
            "needs Docker Desktop's host-networking option or a Linux host."
        ),
    )
    user: Literal["root"] | Annotated[StrictInt, Field(gt=0)] = Field(
        default=1000,
        description=(
            "Who the agent runs as inside the container: a numeric uid (it also becomes the group), or "
            "'root' as the escape hatch for an image that needs root at agent time. A uid owns the "
            "workspace and HOME; the framework's own commands run as the image USER, which must then be "
            "root: a uid on an image whose USER is not root is refused at start. An image whose HOME "
            "cannot be chowned fails the replicate at build (sandbox boundary). Docker driver only; "
            "ignored under driver:tempdir."
        ),
    )
    working_dir: str | None = Field(
        default=None,
        description=(
            "Run the agent at this absolute path inside the container instead of the default "
            "run_dir/artifacts workspace, and copy it out to run_dir/artifacts/<task> afterward. "
            "Use the exact WORKDIR the task's Dockerfile/inputs assume (e.g. '/root', '/app'). "
            "The sentinel 'auto' detects the image's WORKDIR at run time (falls back to /root). "
            "None (default) keeps the standard behavior. Docker driver only; ignored under driver:tempdir."
        ),
    )
    env_passthrough: list[str] = Field(
        default_factory=lambda: [
            "ANTHROPIC_API_KEY",
            # A macOS host keeps Claude Code's login in the Keychain, which no container can
            # reach; the token is the one subscription credential that travels.
            "CLAUDE_CODE_OAUTH_TOKEN",
            # A gateway's ANTHROPIC_AUTH_TOKEN reaches the agent only with its URL in the container.
            "ANTHROPIC_BASE_URL",
            # Selects routing: direct Anthropic vs. Bedrock.
            "API_BACKEND",
            "UIPATH_LLM_BACKEND",
            "UIPATH_ACCESS_TOKEN",
            "UIPATH_URL",
            "UIPATH_TENANT_ID",
            "UIPATH_ORGANIZATION_ID",
            # Disable uip CLI version-sync: on tempdir every task shares ~/.uipath, so one
            # task's post-login re-pin would downgrade later tasks' CLI/tools.
            "UIPATH_CLI_DISABLE_VERSION_SYNC",
            "AWS_BEARER_TOKEN_BEDROCK",
            "AWS_REGION",
            "BEDROCK_MODEL",
            # Required alongside AWS_BEARER_TOKEN_BEDROCK to route the in-container
            # SDK through Bedrock instead of ~/.claude OAuth.
            "CLAUDE_CODE_USE_BEDROCK",
            "ANTHROPIC_MODEL",
            # The proxy runs on the HOST, so LITELLM_BASE_URL is rewritten at the
            # container boundary; the rest forward verbatim.
            "LITELLM_BASE_URL",
            "LITELLM_AUTH_TOKEN",
            "LITELLM_MODEL",
            "LITELLM_SMALL_MODEL",
            # HAZARD: forwarding the var is necessary but not sufficient under
            # --driver docker -- the log file must also be bind-mounted.
            "LITELLM_COST_LOG",
            "CODEX_BASE_URL",
            "CODEX_MODEL",
            "ANTIGRAVITY_MODEL",
            "OPENROUTER_API_KEY",
        ],
        description=(
            "The host environment variables that a container may receive. Only vars that exist in the host "
            "environment are forwarded. Under coder-eval's own docker driver, the first set name of the task "
            "harness's credential_variables reaches its agent through the launch with no entry. A plain var is set "
            "on the container. "
            "A credential-named var (*_KEY, *_TOKEN, *_SECRET, *_PASSWORD or a coder-eval credential) is never set "
            "on the container: a model "
            "credential (a coder-eval credential, a name a harness declares in credential_variables, or a credential "
            "of a harness's own settings such as CODEX_API_KEY) reaches only the agent of the harness that declares "
            "it, through its launch; any other one is a task secret that "
            "every command in the container gets (the agent, pre_run, post_run and the grade commands). These two "
            "classes hold under coder-eval's own docker driver; a Harbor export forwards each name as Harbor's runner "
            "does. To extend the default with custom vars (e.g., MY_API_TOKEN), use env_passthrough_extra instead of "
            "replacing this field. HOME is never forwarded, even when listed: the container's HOME is /root; see "
            "docs/DOCKER_ISOLATION.md. An entry with *, ? or [ is an fnmatch pattern over the host names under the "
            "docker driver; a Harbor export refuses it, because Harbor's task.toml takes exact names."
        ),
    )
    env_passthrough_extra: list[str] = AppendField(
        default_factory=list,
        description=(
            "Additional environment variables to forward beyond the default allowlist. Merged with env_passthrough "
            "at runtime, with the same two credential classes (coder-eval's own docker driver; a Harbor export "
            "forwards each name as Harbor's runner does). Use this to add one or two custom vars (e.g., "
            "MY_API_TOKEN, a task secret) without replacing the defaults. "
            "Example: env_passthrough_extra: ['MY_CUSTOM_TOKEN', 'DEBUG_MODE']. Appended across config layers. "
            "An entry with *, ? or [ is an fnmatch pattern over the host names under the docker driver; a Harbor "
            "export refuses it, because Harbor's task.toml takes exact names."
        ),
    )
    extra_mounts: list[str] = Field(
        default_factory=list,
        description=(
            "Extra `-v src:dst[:ro]` mount specs forwarded to `docker run`. Validated for basic syntax; `plan` "
            "refuses a source that overlaps the grading material (it is, holds or sits inside the task directory, "
            "the reference, a dataset file or a file that a criterion grades against), so mount only the directory "
            "that the agent needs, not the repository that holds the tasks."
        ),
    )

    @field_validator("network", mode="before")
    @classmethod
    def _refuse_llm_only(cls, value: object) -> object:
        if value == "llm_only":
            raise ValueError("network: llm_only is not a value; use none (no network) or bridge (full network).")
        return value

    @field_validator("working_dir")
    @classmethod
    def _validate_working_dir(cls, v: str | None) -> str | None:
        """Reject a WORKDIR that collides with a framework-reserved container path.

        ``container_paths`` owns the set and the subtree rule, so a new framework path is
        refused here and at every other reader without an edit.
        """
        if v is None or v == "auto":
            return v
        if not v.startswith("/"):
            raise ValueError(f"working_dir {v!r} must be an absolute path or the sentinel 'auto'.")
        if is_reserved_container_path(v):
            raise ValueError(
                f"working_dir {v!r} collides with a framework-reserved container path "
                + "(/, /work and below, /opt/coder-eval and below). Choose the task image's own "
                + "WORKDIR (e.g. /root, /app)."
            )
        return v


class SandboxConfig(Input):
    """Configuration for the sandboxed execution environment.

    ``driver: tempdir`` (default) runs the agent in a plain temp directory on
    the host with no container isolation -- agent commands share the host's
    network, process table, and filesystem outside the temp dir.
    ``driver: docker`` runs each task inside its own container; see
    :class:`DockerDriverConfig` for knobs. ``ResourceLimits.timeout`` bounds nothing; under
    docker, ``max_memory_mb`` / ``max_cpus`` / ``max_pids`` map to ``--memory`` / ``--cpus`` /
    ``--pids-limit`` when set.
    """

    model_config = ConfigDict(populate_by_name=True)

    driver: SandboxDriverName = Field(
        default="tempdir",
        description=(
            "Sandbox driver: 'tempdir' = in-process on host; 'docker' = one container per task "
            "(needs a Linux or macOS host)."
        ),
    )
    docker: DockerDriverConfig = Field(
        default_factory=DockerDriverConfig,
        description="Docker-driver overrides; ignored unless driver == 'docker'.",
    )
    python: PythonEnvConfig | None = Field(
        default_factory=PythonEnvConfig,
        description=(
            "Python environment config. A venv is created whenever this block is present, with access to "
            "system site packages so criteria can import what the task image installed globally (an isolated "
            "venv shadows the interpreter while providing nothing). Set to null in YAML (or None in Python) "
            "to skip venv creation, and to opt out of adopting a venv the agent created itself."
        ),
    )
    node: NodeEnvConfig | None = Field(
        default=None,
        description="Node.js environment config; set to enable npm package installation in the sandbox",
    )
    limits: ResourceLimits = Field(default_factory=ResourceLimits, description="Resource limits for execution")

    # Multi-source template support
    template_sources: list[TemplateSource] | None = AppendField(
        default=None,
        description="Sequential list of template sources to apply. Appended across config layers.",
    )

    mock_path_dirs: list[str] | None = Field(
        default=None,
        description=(
            "Sandbox-relative directories whose contents act as PATH-prepended mock "
            "binaries for the agent and for the criteria; pre_run and post_run commands "
            "do not see them. After templates are applied, plain files in each listed "
            "directory are made executable (+x). Missing entries are skipped silently. Example: "
            '["mocks"] with a `mocks/uip` script placed via `template_sources`.'
        ),
    )

    record_cli: list[RecordedCli] | None = Field(
        default=None,
        description=(
            "Executables to shadow with a generated recording shim. The shims live outside the "
            "workspace, on the agent's PATH, and each call is appended to the recorder's own JSON "
            "Lines log -- which the run copies into stream.jsonl as 'src: recorder' lines and a "
            "'cli_called' criterion reads by default; the final grade also writes that log to "
            "cli_mocks/calls.jsonl in the workspace, for a criterion command that reads it; glob "
            "criteria skip cli_mocks. Use instead of hand-writing a mock under mock_path_dirs when the test needs "
            "a faithful record of what ran plus canned output -- one reply per entry, or a different "
            "one per invocation via that entry's 'responses'. It does NOT proxy the real executable "
            "(nothing is run, so no network, auth, or side effect); supply your own mock for that. "
            "Replaced (not merged) across config layers, like mock_path_dirs."
        ),
    )

    # Customizable ignore patterns
    ignore_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Pattern overrides applied during template setup. "
            "Plain entries add to the defaults; entries prefixed with '!' "
            "remove a default (gitignore-style negation). Use e.g. ['!dist', "
            "'!node_modules'] to let vendored JS build outputs survive the "
            "template copy. `additional_ignore_patterns` is the 0.12.7 spelling and is still read."
        ),
        validation_alias=AliasChoices("ignore_patterns", "additional_ignore_patterns"),
    )

    @field_validator("ignore_patterns")
    @classmethod
    def _validate_ignore_patterns(cls, values: list[str]) -> list[str]:
        return [normalize_ignore_pattern_entry(v) for v in values]

    @model_validator(mode="after")
    def validate_template_sources(self) -> SandboxConfig:
        """Validate template sources configuration."""
        if self.template_sources:
            validate_template_sources_list(self.template_sources)
        return self

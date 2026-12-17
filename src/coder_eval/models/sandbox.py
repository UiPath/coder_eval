"""Sandbox configuration models."""

from __future__ import annotations

import logging
import re
import warnings
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from coder_eval.models.cli_match import CliMatch
from coder_eval.models.container_paths import CONTAINER_WORK_DIR, RESERVED_CONTAINER_DIRS
from coder_eval.models.merge_strategy import MergeField
from coder_eval.models.templates import TemplateSource
from coder_eval.resources import normalize_ignore_pattern_entry
from coder_eval.utils import get_default_docker_image_tag


class ResourceLimits(BaseModel):
    """Resource limits for sandbox execution.

    Under ``driver: tempdir`` only ``timeout`` is actively enforced (via
    ``subprocess.run(timeout=...)``); other fields are accepted but not
    enforced -- the agent can consume arbitrary host memory/CPU/PIDs/disk.

    Under ``driver: docker`` ``max_memory_mb``, ``max_cpus``, and
    ``max_pids`` translate to ``--memory``, ``--cpus``, and ``--pids-limit``
    respectively. ``max_disk_mb`` remains reserved (no portable docker knob).
    Under ``driver: floo`` ``timeout`` bounds the sandbox lifetime and
    ``max_memory_mb`` / ``max_cpus`` map to the Floo sandbox size.
    """

    model_config = ConfigDict(extra="forbid")

    timeout: int = Field(default=300, description="Maximum execution time in seconds")
    max_memory_mb: int | None = Field(
        default=None,
        description="Maximum memory in MB. Mapped to `docker run --memory` under driver:docker; reserved otherwise.",
    )
    max_cpus: float | None = Field(
        default=None,
        gt=0,
        description="Max CPU shares (fractional). Mapped to `docker --cpus` under driver:docker; reserved otherwise.",
    )
    max_pids: int | None = Field(
        default=None,
        gt=0,
        description="Max PID count. Mapped to `docker run --pids-limit` under driver:docker; reserved otherwise.",
    )
    max_disk_mb: int | None = Field(
        default=None,
        description="Maximum disk usage in MB (reserved -- no portable docker knob).",
    )


class PythonEnvConfig(BaseModel):
    """Configuration for the Python virtual environment in the sandbox."""

    model_config = ConfigDict(extra="forbid")

    env_packages: list[str] = MergeField(strategy="replace", default_factory=list, description="Packages to install")


class NodeEnvConfig(BaseModel):
    """Configuration for Node.js environment in the sandbox."""

    model_config = ConfigDict(extra="forbid")

    env_packages: list[str] = MergeField(
        strategy="replace", default_factory=list, description="npm packages to install (e.g., '@uipath/cli@0.1.5')"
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
    from coder_eval.models.templates import RepoSource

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


_EGRESS_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")
_EGRESS_PORT = re.compile(r"[0-9]{1,5}")


def normalize_egress_target(entry: str) -> str:
    """Normalize one ``host`` or ``host:port`` egress entry to ``host:port``.

    The host is a DNS name or an IPv4 literal, lowercased; a bare host means port 443.

    Raises:
        ValueError: The entry carries a scheme, path, wildcard, IPv6 literal or an
            invalid port, or is empty.
    """
    raw = entry.strip()
    text = raw.lower()
    host, sep, port_text = text.rpartition(":")
    if not sep:
        host, port_text = text, "443"
    valid = raw.isascii() and _EGRESS_HOST.fullmatch(host) and _EGRESS_PORT.fullmatch(port_text)
    if not valid or not 1 <= int(port_text) <= 65535:
        raise ValueError(
            f"egress_allowlist entry {entry!r} must be 'host' or 'host:port' (a DNS name or IPv4 address, "
            + "port 1-65535), with no scheme, path, wildcard or IPv6 literal."
        )
    return f"{host}:{int(port_text)}"


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

logger = logging.getLogger(__name__)


def url_host_port(url: str) -> str:
    """``host:port`` of an ``http(s)`` URL with a host: the host lowercased, the port the scheme's default if absent.

    For any host ``normalize_egress_target`` accepts, the result is already normalized.
    """
    parts = urlsplit(url)
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return f"{parts.hostname}:{port}"


def url_egress_target(source: str, url: str) -> str | None:
    """Normalized ``host:port`` of an ``http(s)`` URL, or None when it has no host or another scheme.

    A loopback host is also None, with a warning: the egress sidecar cannot reach it.
    ``source`` names the URL in the warning and the error; the URL itself is never
    echoed, because it may carry credentials.

    Raises:
        ValueError: The URL's host or port cannot be allowlisted.
    """
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if parts.hostname in LOOPBACK_HOSTS:
            logger.warning("%s points at a loopback host, which the egress sidecar cannot reach.", source)
            return None
        return normalize_egress_target(url_host_port(url))
    except ValueError:
        raise ValueError(f"{source} has a host or port that network: llm_only cannot allowlist.") from None


class DockerBuildConfig(BaseModel):
    """``docker build`` customization for a ``dockerfile_path`` task image.

    Only consulted when ``DockerDriverConfig.dockerfile_path`` is set. BuildKit
    (required for ``secrets``) is inherited from the invoking environment by
    default; set ``buildkit`` to force it on or off.

    SECURITY: these fields are task-author-controlled and flow straight into the
    ``docker build`` argv. Task YAMLs are trusted infra; treat ``extra_args``
    like any other shell-adjacent config.
    """

    model_config = ConfigDict(extra="forbid")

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
    secrets: list[str] = MergeField(
        strategy="replace",
        default_factory=list,
        description=(
            "BuildKit secret specs -> `--secret <spec>`, e.g. 'id=mytoken,env=MY_TOKEN' (forward a "
            "host env var) or 'id=mytoken,src=/path/to/file'. Exposed only to RUN steps that mount "
            "them, never baked into image layers. Reference in the Dockerfile via "
            "`RUN --mount=type=secret,id=mytoken ...`."
        ),
    )
    extra_args: list[str] = MergeField(
        strategy="replace",
        default_factory=list,
        description=(
            "Additional raw `docker build` flags inserted before the build context, e.g. "
            "['--target', 'runtime'] or ['--network', 'host']. Escape hatch for options without a "
            "dedicated field."
        ),
    )


DEFAULT_ENV_PASSTHROUGH: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    # Selects routing: direct Anthropic vs. Bedrock.
    "API_BACKEND",
    "UIPATH_LLM_BACKEND",
    "UIPATH_ACCESS_TOKEN",
    "UIPATH_URL",
    "UIPATH_TENANT_ID",
    "UIPATH_ORGANIZATION_ID",
    # Disable uip CLI version-sync: the shared ~/.uipath mount lets one
    # task's post-login re-pin downgrade later tasks' CLI/tools.
    "UIPATH_CLI_DISABLE_VERSION_SYNC",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_REGION",
    "BEDROCK_MODEL",
    # Grading runs in the in-container orchestrator, and system_one_judge
    # calls TypeSafe directly rather than through API_BACKEND. Without
    # this, a docker task ERRORs on every row though the key is on the host.
    "TYPESAFE_API_KEY",
    # Required alongside AWS_BEARER_TOKEN_BEDROCK to route the in-container
    # SDK through Bedrock instead of ~/.claude OAuth.
    "CLAUDE_CODE_USE_BEDROCK",
    "ANTHROPIC_MODEL",
    # The proxy runs on the HOST, so LITELLM_BASE_URL is rewritten at the
    # container boundary; the rest forward verbatim.
    # Rationale: .claude/notes/isolation.md § Environment forwarding
    "LITELLM_BASE_URL",
    "LITELLM_AUTH_TOKEN",
    "LITELLM_MODEL",
    "LITELLM_SMALL_MODEL",
    # HAZARD: forwarding the var is necessary but not sufficient under
    # --driver docker -- the log file must also be bind-mounted.
    "LITELLM_COST_LOG",
    # Without these the in-container codex binary falls back to a ChatGPT
    # login that does not exist there. CODEX_MODEL applies when agent.model
    # is unset.
    "CODEX_API_KEY",
    "CODEX_BASE_URL",
    "CODEX_MODEL",
    # The Antigravity harness authenticates with GEMINI_API_KEY; without it
    # the in-container harness has no credential. ANTIGRAVITY_MODEL applies
    # when agent.model is unset.
    "GEMINI_API_KEY",
    "ANTIGRAVITY_MODEL",
    # Pi addresses models as `provider/id` and reads OpenRouter's key from
    # the env; without it every in-container turn fails auth.
    "OPENROUTER_API_KEY",
    # HAZARD: keeps ~/.claude resolution symmetric with the host, so
    # Path.home() in the container returns the host's HOME. Remove this
    # entry if you do not want that leakage. Contract:
    # docs/DOCKER_ISOLATION.md § `HOME` is forwarded by default
    "HOME",
)
"""The built-in ``DockerDriverConfig.env_passthrough`` default."""


class DockerDriverConfig(BaseModel):
    """Per-task overrides for ``driver: docker``.

    Only consulted when ``SandboxConfig.driver == "docker"``. Controls which
    host environment variables are forwarded to the container via an explicit
    allowlist. Use ``env_passthrough_extra`` to add vars to the default allowlist
    without replacing it.

    Default allowlist covers credentials the in-container Orchestrator needs
    (Anthropic API keys, Bedrock credentials, etc.).
    """

    model_config = ConfigDict(extra="forbid")

    image: str = Field(
        default_factory=get_default_docker_image_tag,
        description=(
            "Container image (default: coder-eval-agent:<pkg-version>). Override to use a custom image "
            "(e.g., for BYOD: Bring Your Own Docker)."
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
    network: Literal["bridge", "none", "llm_only"] = Field(
        default="bridge",
        description=(
            "Container network. 'bridge' (default): full network. 'llm_only': the container reaches only the "
            "model APIs and `egress_allowlist` through a proxy sidecar (see docs/DOCKER_ISOLATION.md § Network "
            "modes). 'none': no network at all, so only `agent: {type: none}` tasks can run."
        ),
    )
    egress_allowlist: list[str] = MergeField(
        strategy="append",
        default_factory=list,
        description=(
            "Extra `host` or `host:port` targets (default port 443) the container may reach under "
            "`network: llm_only`, beyond the derived model-API hosts. Appended across config layers. "
            "Ignored for other network modes. Example: ['pypi.org', 'files.pythonhosted.org']."
        ),
    )
    grading_network: Literal["bridge"] | None = Field(
        default=None,
        description=(
            "'bridge': the criteria reach any host through the proxy sidecar. Needs `network: llm_only`. "
            "None (default): grading uses the agent's network plus `grading_egress_allowlist`. The proxy "
            "switches once, when grading starts, so a criterion can install its test dependencies from hosts "
            "the agent's turn was refused. The switch is requested from inside the container, so an agent "
            "that writes the request file early, or a process it leaves running, gets the grading network "
            "too (see Egress limits in docs/DOCKER_ISOLATION.md). Not supported with an enabled `simulation`, "
            "whose criteria run between turns."
        ),
    )
    grading_egress_allowlist: list[str] = MergeField(
        strategy="append",
        default_factory=list,
        description=(
            "Extra `host` or `host:port` targets (default port 443) the criteria may reach under "
            "`network: llm_only`, on top of `egress_allowlist` and the derived model-API hosts. They are "
            "refused during the agent's turn, but an agent that writes the grading request file early, or a "
            "process it leaves running, can reach them (see Egress limits in docs/DOCKER_ISOLATION.md). "
            "Appended across config layers. Needs `network: llm_only`; ignored with `grading_network: bridge`. "
            "Example: ['pypi.org', 'files.pythonhosted.org', 'astral.sh']."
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
    env_passthrough: list[str] = MergeField(
        strategy="replace",
        default_factory=lambda: list(DEFAULT_ENV_PASSTHROUGH),
        description=(
            "Allowlist of host environment variables to forward to the container. Only vars that exist in the host "
            "environment are forwarded. To extend the default with custom vars (e.g., MY_API_TOKEN), use "
            "env_passthrough_extra instead of replacing this field. Note: HOME is intentional in default "
            "(keeps ~/.claude path symmetric with host); see docs/DOCKER_ISOLATION.md for details."
        ),
    )
    env_passthrough_extra: list[str] = MergeField(
        strategy="append",
        default_factory=list,
        description=(
            "Additional environment variables to forward beyond the default allowlist. Merged with env_passthrough "
            "at runtime. Use this to add one or two custom vars (e.g., MY_API_TOKEN) without replacing the defaults. "
            "Example: env_passthrough_extra: ['MY_CUSTOM_TOKEN', 'DEBUG_MODE']. Appended across config layers."
        ),
    )
    extra_mounts: list[str] = MergeField(
        strategy="replace",
        default_factory=list,
        description="Extra `-v src:dst[:ro]` mount specs forwarded to `docker run`. Validated for basic syntax.",
    )

    @field_validator("egress_allowlist", "grading_egress_allowlist")
    @classmethod
    def _normalize_egress_allowlist(cls, values: list[str]) -> list[str]:
        return [normalize_egress_target(v) for v in values]

    @model_validator(mode="after")
    def _check_grading_network(self) -> DockerDriverConfig:
        if self.network == "llm_only":
            return self
        if self.grading_egress_allowlist:
            raise ValueError(
                f"grading_egress_allowlist needs network: llm_only, not {self.network}: only the llm_only proxy "
                + "sidecar can add hosts when grading starts."
            )
        if self.grading_network is None or self.network == "bridge":
            return self
        raise ValueError(
            f"grading_network: {self.grading_network} needs network: llm_only, not {self.network}: the container "
            + "joins one network for its whole life, so grading can only widen an llm_only allowlist."
        )

    @property
    def grading_widens_egress(self) -> bool:
        """True when grading may reach hosts the agent could not, so the proxy switches when grading starts."""
        return self.network == "llm_only" and (self.grading_network == "bridge" or bool(self.grading_egress_allowlist))

    @field_validator("working_dir")
    @classmethod
    def _validate_working_dir(cls, v: str | None) -> str | None:
        """Reject a WORKDIR that collides with a framework-reserved container path.

        Reserved set is the single source of truth in ``models.container_paths``;
        ``docker_runner`` re-asserts against the same set host-side.
        """
        if v is None or v == "auto":
            return v
        if not v.startswith("/"):
            raise ValueError(f"working_dir {v!r} must be an absolute path or the sentinel 'auto'.")
        norm = v.rstrip("/") or "/"
        if norm in RESERVED_CONTAINER_DIRS or norm.startswith(CONTAINER_WORK_DIR + "/"):
            raise ValueError(
                f"working_dir {v!r} collides with a framework-reserved container path "
                + "(/, /work, /work/*). Choose the task image's own WORKDIR (e.g. /root, /app)."
            )
        return v



class FlooDriverConfig(BaseModel):
    """Per-task overrides for ``driver: floo``.

    Only consulted when ``SandboxConfig.driver == "floo"``. Each task runs in
    its own Floo sandbox (see docs/FLOO_SANDBOX.md), created through the
    optional ``floo-sandbox`` SDK (``pip install 'coder-eval[floo]'``) and
    authenticated with the Floo API key in ``api_key_env``. The sandbox image
    must be pullable from a registry by Floo and must carry the same runtime
    contract as a docker task image: ``coder-eval`` on PATH plus
    ``/usr/local/bin/coder_eval_entrypoint.sh``. There is no local-image or
    Dockerfile build path, so ``image`` has no default and is required under
    ``driver: floo`` (validated on :class:`SandboxConfig`).

    Environment forwarding reuses ``sandbox.docker.env_passthrough`` /
    ``env_passthrough_extra`` so a task keeps one allowlist across drivers.
    """

    model_config = ConfigDict(extra="forbid")

    image: str | None = Field(
        default=None,
        description=(
            "Registry image for the Floo sandbox, e.g. 'ghcr.io/acme/coder-eval-agent:0.12.19'. "
            "Must contain coder-eval and /usr/local/bin/coder_eval_entrypoint.sh. Required when "
            "driver is 'floo'; ignored otherwise."
        ),
    )
    app_name: str = Field(
        default="coder-eval",
        min_length=1,
        description="Floo app the per-task sandboxes are grouped under (created if missing).",
    )
    api_key_env: str = Field(
        default="FLOO_API_KEY",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description=(
            "Host environment variable holding the Floo API key. The floo-sandbox SDK reads "
            "FLOO_API_KEY itself; set this only to read the key from a differently named variable."
        ),
    )
    network: Literal["bridge", "none"] = Field(
        default="bridge",
        description=(
            "'bridge' (default): full outbound network. 'none': outbound network blocked, so only "
            "agent: {type: none} tasks can run. There is no llm_only equivalent; use "
            "egress_allowlist to restrict outbound domains instead."
        ),
    )
    egress_allowlist: list[str] = MergeField(
        strategy="append",
        default_factory=list,
        description=(
            "Outbound domains the sandbox may reach, e.g. ['api.anthropic.com', 'pypi.org']. "
            "Empty (default) leaves outbound access unrestricted under network: bridge. "
            "Appended across config layers."
        ),
    )

    @model_validator(mode="after")
    def _check_network(self) -> FlooDriverConfig:
        if self.network == "none" and self.egress_allowlist:
            raise ValueError("egress_allowlist needs network: bridge, not none: a blocked sandbox reaches nothing.")
        return self


# Not dot-prefixed on purpose: CI artifact upload skips hidden files, and the log is
# primary evidence for every `cli_called` criterion.
# Rationale: .claude/notes/contracts.md § What the shim is, and is not
RECORD_CLI_DIR = "cli_mocks"
RECORD_CLI_LOG_NAME = "calls.jsonl"
RECORD_CLI_LOG = f"{RECORD_CLI_DIR}/{RECORD_CLI_LOG_NAME}"

# Copied beside each shim that declares response rules and imported as siblings, so
# they must be stdlib-only (CE057) -- they run where coder_eval is not installed.
SIDECAR_MODULES: tuple[str, ...] = ("argv_match.py",)

# HAZARD: shadowing an interpreter breaks the harness rather than the tool under
# test -- `tool: python3` made the shim re-resolve its interpreter to itself.
# Rationale: .claude/notes/contracts.md § What the shim is, and is not
RECORD_CLI_RESERVED_TOOLS = frozenset(
    {"python", "python3", "py", "env", "sh", "bash", "zsh", "cmd", "node", "uv", "git"}
)


class CliResponse(BaseModel):
    """One canned response, served when an invocation matches ``when``.

    The reason a shadowed tool can answer `uip ixp dummy1` and `uip ixp dummy2`
    differently instead of returning one fixed pair of streams for everything an
    agent types. Rules are tried in declaration order and the FIRST match wins,
    so the specific rule goes above the general one; an invocation matching no
    rule falls back to the entry's own ``exit_code`` / ``stdout`` / ``stderr``.

    ``exit_code`` defaults to 0 here, the opposite of :class:`RecordedCli`: a rule
    exists because the author described this exact invocation, so the natural
    reading is "and this is what it answers", whereas an undescribed one should
    look like a tool that failed rather than a silent success.
    """

    model_config = ConfigDict(extra="forbid")

    when: CliMatch = Field(
        description=(
            'Pattern the invocation must match, e.g. {verb: "ixp dummy1"}. Always a mapping -- same '
            "facets and same matching semantics as the cli_called criterion, so the pattern that "
            "serves a response is the pattern that grades it"
        )
    )
    exit_code: int = Field(
        default=0,
        ge=0,
        le=255,
        description="Exit status the shim returns for a matching invocation. Defaults to 0 (success)",
    )
    stdout: str = Field(default="", description="Text the shim writes to stdout for a matching invocation")
    stderr: str = Field(default="", description="Text the shim writes to stderr for a matching invocation")


class RecordedCli(BaseModel):
    """One executable to shadow with a generated recording shim.

    The shim records the invocation, writes the configured output, and exits --
    nothing is executed, so there is no network, no auth and no side effect. Each
    invocation becomes a JSON Lines record in :data:`RECORD_CLI_LOG`, the log the
    ``cli_called`` criterion reads by default.

    The fields below are what every invocation gets; ``responses`` overrides them
    per invocation, so one shadowed ``uip`` can answer two verbs differently.

    It stubs a tool; it does not proxy one.

    Rationale: .claude/notes/contracts.md § What the shim is, and is not
    """

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(
        pattern=r"^[A-Za-z0-9._+-]+$",
        description=(
            "Executable name to shadow on PATH (e.g. 'uip', 'curl', 'git'). Constrained to "
            "executable-name characters: the value is interpolated into generated shim source, so a "
            "quote or newline would emit a broken script"
        ),
    )
    exit_code: int = Field(
        default=1,
        ge=0,
        le=255,
        description=(
            "Exit status the shim returns. Defaults to 1 so an unconfigured tool looks like a failing "
            "one rather than silently succeeding"
        ),
    )
    stdout: str = Field(default="", description="Text the shim writes to stdout")
    stderr: str = Field(
        default="",
        description=(
            "Text the shim writes to stderr. Use it to explain the failure the way the real tool "
            "would, so an agent reads a plausible error rather than silence"
        ),
    )
    # Plain Field, not MergeField: `RecordedCli` is never a merge root, so a
    # strategy annotation here would read as a knob and be inert.
    responses: list[CliResponse] = Field(
        default_factory=list,
        description=(
            "Per-invocation responses, tried in order until one matches; the fields above are the "
            "fallback for an invocation none of them claim. Use it when the agent's next step "
            "depends on what the tool answered -- `ixp projects list` returning a project the agent "
            "then acts on, say -- instead of one fixed reply to everything. A config layer that sets "
            "record_cli replaces the whole list of entries, this one included"
        ),
    )

    @model_validator(mode="after")
    def _validate_responses_are_reachable(self) -> RecordedCli:
        """Reject a rule an earlier rule already claims.

        First-match-wins means a rule below a more general one can never answer.
        Silence there would be out of step with the rest of this authoring
        surface, which hard-errors on every declaration that cannot take effect:
        a `verb_any_of` entry prefixed by another, a predicate on an ignored
        flag, an empty `positional`, two entries writing the same shim filename.

        Deliberately narrow, because "A matches everything B matches" is not
        decidable in general. Two sound cases only: an exact duplicate, and a
        verb-only A whose verb prefixes B's under the same flag parsing.
        """
        specs = [response.when.match_spec for response in self.responses]
        for later, spec in enumerate(specs):
            for earlier, prior in enumerate(specs[:later]):
                if prior == spec:
                    reason = "is an exact duplicate of"
                elif (
                    prior["positional"] is None
                    and prior["flags"] is None
                    # BOTH sides free of flag predicates: a predicate makes its
                    # flag known and value-bearing in that rule's parse only, so a
                    # later rule declaring one is genuinely reachable.
                    and spec["flags"] is None
                    and prior["value_flags"] == spec["value_flags"]
                    and prior["ignore_flags"] == spec["ignore_flags"]
                    and spec["verb_spellings"]
                    and all(
                        any(tokens[: len(prefix)] == prefix for prefix in prior["verb_spellings"])
                        for tokens in spec["verb_spellings"]
                    )
                ):
                    reason = "is already claimed by the more general"
                else:
                    continue
                msg = (
                    f"record_cli tool {self.tool!r}: responses[{later}] {reason} responses[{earlier}], "
                    "so it can never answer -- the first matching rule wins. Put the specific rule "
                    "above the general one, or drop the duplicate."
                )
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_responses_are_evaluable(self) -> RecordedCli:
        """Prove every rule can actually be MATCHED, not merely parsed.

        The shim catches a matcher fault so a broken rule cannot turn the stub into
        a crashing executable, and books ``rule_error`` on the record. But
        ``cli_called`` can only score that 0.0 -- the log lives in the sandbox the
        agent writes to, so a fault there cannot be attributed to the task author
        and must not escalate (see the comment in ``criteria/cli_called.py``).

        So the attribution has to happen HERE, before a sandbox exists and where
        nothing the agent does can participate: run the real matcher over each rule
        and let an unevaluable spec be a load-time ValidationError. Exercises both
        branches -- an argv rebuilt from the rule's own pattern (so the rule
        matches) and an empty argv (so it does not) -- because a predicate can raise
        on one path and not the other.
        """
        from coder_eval.argv_match import select_rule

        if not self.responses:
            return self
        # INSIDE the guard: building the probes reads the same spec the matcher
        # will, and a spec malformed enough to break it must surface as a clean
        # authoring error rather than a TypeError escaping a validator.
        try:
            rules = [
                {"when": response.when.match_spec, "exit": response.exit_code, "stdout": "", "stderr": ""}
                for response in self.responses
            ]
            probes: list[list[str]] = [[]]
            for spec in (rule["when"] for rule in rules):
                for spelling in spec["verb_spellings"] or [[]]:
                    probes.append([*spelling, *(spec["positional"] or [])])
            for argv in probes:
                select_rule(rules, argv)  # type: ignore[arg-type]
        except Exception as exc:
            msg = (
                f"record_cli tool {self.tool!r}: a response rule cannot be evaluated "
                f"({type(exc).__name__}: {exc}). The generated shim would swallow this and serve "
                "the entry fallback for every invocation, so the agent would never see the "
                "responses this task describes. Fix the `when:` pattern."
            )
            raise ValueError(msg) from exc
        return self

    @field_validator("tool")
    @classmethod
    def validate_tool_name(cls, v: str) -> str:
        """Reject names that are not a bare filename.

        The shim is written as ``<RECORD_CLI_DIR>/<tool>``; a separator or a
        traversal segment would place it outside the managed directory.
        """
        if not v or v != v.strip():
            raise ValueError("record_cli tool must be a non-empty name without surrounding whitespace")
        if "/" in v or "\\" in v or v in {".", ".."}:
            raise ValueError(f"record_cli tool {v!r} must be a bare executable name, not a path")
        stem = v.lower().removesuffix(".exe")
        if stem in RECORD_CLI_RESERVED_TOOLS:
            reserved = ", ".join(sorted(RECORD_CLI_RESERVED_TOOLS))
            msg = (
                f"record_cli tool {v!r} is reserved: shadowing it breaks the harness itself (the "
                + "shim's own interpreter, or the shell run_command criteria use). "
                + f"Reserved: {reserved}"
            )
            raise ValueError(msg)
        # Case-folded: on a case-insensitive filesystem `CALLS.JSONL` is the
        # seeded log.
        if v.lower() == RECORD_CLI_LOG_NAME:
            raise ValueError(f"record_cli tool {v!r} would overwrite the invocation log criteria read")
        # Case-folded: on APFS and NTFS `ARGV_MATCH.PY` names the sidecar's own
        # inode, so the sidecar write would clobber the agent's shim.
        if v.lower() in {module.lower() for module in SIDECAR_MODULES}:
            names = ", ".join(sorted(SIDECAR_MODULES))
            msg = (
                f"record_cli tool {v!r} collides with a module the recorder writes beside the shim "
                f"({names}); the shim imports it as a sibling, so shadowing it breaks response "
                "dispatch for every entry. Declare a different name."
            )
            raise ValueError(msg)
        if v.lower().endswith((".cmd", ".bat")):
            raise ValueError(f"record_cli tool {v!r} collides with the generated Windows twin; declare the bare name")
        return v


class SandboxConfig(BaseModel):
    """Configuration for the sandboxed execution environment.

    ``driver: tempdir`` (default) runs the agent in a plain temp directory on
    the host with no container isolation -- agent commands share the host's
    network, process table, and filesystem outside the temp dir.
    ``driver: docker`` runs each task inside its own container; see
    :class:`DockerDriverConfig` for knobs. ``driver: floo`` runs each task in
    its own Floo sandbox; see :class:`FlooDriverConfig`.
    ``ResourceLimits.timeout`` is the
    only limit enforced in tempdir mode; under docker, ``max_memory_mb`` /
    ``max_cpus`` / ``max_pids`` also map to ``--memory`` / ``--cpus`` /
    ``--pids-limit`` when set.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    driver: Literal["tempdir", "docker", "floo"] = Field(
        default="tempdir",
        description=(
            "Sandbox driver: 'tempdir' = in-process on host; 'docker' = one container per task; "
            "'floo' = one Floo sandbox per task."
        ),
    )
    docker: DockerDriverConfig = Field(
        default_factory=DockerDriverConfig,
        description="Docker-driver overrides; ignored unless driver == 'docker' (env allowlist shared with 'floo').",
    )
    floo: FlooDriverConfig = Field(
        default_factory=FlooDriverConfig,
        description="Floo-driver overrides; ignored unless driver == 'floo'.",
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
    template_sources: list[TemplateSource] | None = MergeField(
        strategy="append",
        default=None,
        description="Sequential list of template sources to apply. Appended across config layers.",
    )

    mock_path_dirs: list[str] | None = MergeField(
        strategy="replace",
        default=None,
        description=(
            "Sandbox-relative directories whose contents act as PATH-prepended mock "
            "binaries for the agent subprocess. After templates are applied, the "
            "sandbox marks plain files in each listed directory executable (+x) and "
            "returns absolute paths to the orchestrator, which forwards them to the "
            "agent. Missing entries are skipped silently. Example: "
            '["mocks"] with a `mocks/uip` script placed via `template_sources`.'
        ),
    )

    record_cli: list[RecordedCli] | None = MergeField(
        strategy="replace",
        default=None,
        description=(
            "Executables to shadow with a generated recording shim. The sandbox writes each shim "
            f"into '{RECORD_CLI_DIR}/' and PATH-prepends that directory, so the agent's calls are "
            f"recorded as JSON Lines in '{RECORD_CLI_LOG}' — the log a 'cli_called' criterion reads "
            "by default. Use instead of hand-writing a mock under mock_path_dirs when the test needs "
            "a faithful record of what ran plus canned output -- one reply per entry, or a different "
            "one per invocation via that entry's 'responses'. It does NOT proxy the real executable "
            "(nothing is run, so no network, auth, or side effect); supply your own mock for that. "
            "Replaced (not merged) across config layers, like mock_path_dirs."
        ),
    )

    # Customizable ignore patterns
    ignore_patterns: list[str] = MergeField(
        strategy="replace",
        default_factory=list,
        description=(
            "Pattern overrides applied during template setup. "
            "Plain entries add to the defaults; entries prefixed with '!' "
            "remove a default (gitignore-style negation). Use e.g. ['!dist', "
            "'!node_modules'] to let vendored JS build outputs survive the "
            "template copy."
        ),
        validation_alias=AliasChoices("ignore_patterns", "additional_ignore_patterns"),
    )

    @field_validator("ignore_patterns")
    @classmethod
    def _validate_ignore_patterns(cls, values: list[str]) -> list[str]:
        return [normalize_ignore_pattern_entry(v) for v in values]

    @model_validator(mode="after")
    def _check_floo_image(self) -> SandboxConfig:
        if self.driver == "floo" and not self.floo.image:
            raise ValueError(
                "driver: floo needs sandbox.floo.image: a registry image carrying coder-eval and "
                + "/usr/local/bin/coder_eval_entrypoint.sh (Floo pulls it; there is no local build path)."
            )
        return self

    @model_validator(mode="after")
    def validate_template_sources(self) -> SandboxConfig:
        """Validate template sources configuration."""
        if self.template_sources:
            validate_template_sources_list(self.template_sources)
        return self

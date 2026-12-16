"""Host side of ``network: llm_only``: the egress allowlist and the per-task proxy sidecar.

Imports only :mod:`coder_eval.isolation.errors`, :mod:`coder_eval.models` and
:mod:`coder_eval.path_utils`, so ``docker_runner`` can import it without a cycle.

Rationale: .claude/notes/isolation.md § The egress sidecar (network: llm_only)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from coder_eval.isolation.errors import EgressSetupError
from coder_eval.models import (
    LOOPBACK_HOSTS,
    AgentJudgeCriterion,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    LLMJudgeCriterion,
    SystemOneJudgeCriterion,
    normalize_egress_target,
    resolve_evaluation_route,
    resolve_route,
    url_egress_target,
)
from coder_eval.path_utils import write_text_atomic


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence
    from pathlib import Path

    from coder_eval.config import Settings
    from coder_eval.models import ApiRoute, TaskDefinition


logger = logging.getLogger(__name__)

# Docker Desktop's stable host alias from a bridge-network container. Auto-resolves
# on macOS/Windows; on Linux it must be published via `--add-host`.
DOCKER_HOST_ALIAS = "host.docker.internal"
_DIRECT_TARGETS = ("api.anthropic.com:443", "platform.claude.com:443")


def rewrite_loopback_for_container(url: str) -> str | None:
    """Rewrite a loopback URL to the docker host alias, preserving scheme/port/path.

    Returns the rewritten URL, or None if the host is not loopback (forward as-is).
    A LiteLLM proxy on the HOST is unreachable at localhost from inside a bridge
    container, so ``http://localhost:4000`` -> ``http://host.docker.internal:4000``.
    """
    parts = urlsplit(url)
    if parts.hostname not in LOOPBACK_HOSTS:
        return None
    netloc = DOCKER_HOST_ALIAS if parts.port is None else f"{DOCKER_HOST_ALIAS}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def forwarded_env_names(task: TaskDefinition, env: Mapping[str, str]) -> set[str]:
    """Names of the host variables the container receives, given the host environment ``env``.

    ``env_passthrough`` plus ``env_passthrough_extra`` plus the agent config's own
    ``required_env_names(env)`` (e.g. Grok Build's ``api_key_env`` when its key-to-host pair is allowed)
    and its ``container_env(env)`` names, which the docker driver passes with an explicit value.
    """
    docker = task.sandbox.docker
    agent = task.agent
    agent_names = {*agent.required_env_names(env), *agent.container_env(env)} if agent is not None else set()
    return set(docker.env_passthrough) | set(docker.env_passthrough_extra) | agent_names


def forwarded_env(task: TaskDefinition, env: Mapping[str, str]) -> dict[str, str]:
    """The forwarded variables that are set (non-empty) in ``env``, with their values."""
    return {name: env[name] for name in forwarded_env_names(task, env) if env.get(name)}


def agent_egress_hosts(task: TaskDefinition, env: Mapping[str, str]) -> tuple[list[str], str | None]:
    """The agent's model-API hosts as derived from ``env``, and the error when they cannot be.

    Returns ``(hosts, None)``, or ``([], reason)`` when the agent config names an
    endpoint that cannot be allowlisted. Never raises.
    """
    if task.agent is None:
        return [], None
    try:
        return list(task.agent.egress_hosts(forwarded_env(task, env))), None
    except ValueError as e:
        return [], str(e)


_LITELLM_BASE_KWARGS = ("api_base", "base_url")


def _bedrock_targets(region: str) -> list[str]:
    try:
        return [
            normalize_egress_target(f"bedrock-runtime.{region}.amazonaws.com"),
            normalize_egress_target(f"bedrock.{region}.amazonaws.com"),
        ]
    except ValueError:
        raise ValueError("AWS_REGION is not a valid region name for a Bedrock host.") from None


def _litellm_base_url(route: LiteLLMRoute, forwarded: Mapping[str, str]) -> tuple[str, str | None]:
    """``(source, url)`` of the endpoint a LiteLLM route calls; ``url`` is None when it is not known here."""
    if route.params is None and route.env_params is None:
        return "LITELLM_BASE_URL", forwarded.get("LITELLM_BASE_URL")
    for kwarg in _LITELLM_BASE_KWARGS:
        literal = (route.params or {}).get(kwarg)
        if isinstance(literal, str):
            return f"checker_context.api_route.params.{kwarg}", literal
        env_name = (route.env_params or {}).get(kwarg)
        if env_name:
            return env_name, forwarded.get(env_name)
    return "checker_context.api_route", None


def _route_targets(route: ApiRoute, forwarded: Mapping[str, str]) -> list[str]:
    if isinstance(route, DirectRoute):
        return list(_DIRECT_TARGETS)
    if isinstance(route, BedrockRoute):
        return _bedrock_targets(route.region)
    source, url = _litellm_base_url(route, forwarded)
    if not url:
        logger.warning("The LiteLLM endpoint of %s is not forwarded: add its host to egress_allowlist.", source)
        return []
    try:
        url = rewrite_loopback_for_container(url) or url
    except ValueError:
        raise ValueError(f"{source} has a host or port that network: llm_only cannot allowlist.") from None
    target = url_egress_target(source, url)
    return [target] if target is not None else []


def _model_routes(task: TaskDefinition, settings: Settings) -> list[ApiRoute]:
    """The routes the agent, the dialog simulator and the LLM judges call, resolved as the orchestrator does."""
    try:
        agent_route = resolve_route(settings)
    except (AssertionError, ValueError):
        logger.warning(
            "API_BACKEND=%s is not fully configured (AWS_REGION / AWS_BEARER_TOKEN_BEDROCK, or "
            + "LITELLM_BASE_URL / LITELLM_AUTH_TOKEN): no model-API host is allowlisted.",
            settings.api_backend,
        )
        return []
    routes: list[ApiRoute] = []
    if task.agent is not None and task.agent.uses_api_backend:
        routes.append(agent_route)
    if task.simulation is not None and task.simulation.enabled and not task.simulation.is_scripted:
        routes.append(resolve_evaluation_route(settings, agent_route))
    if any(isinstance(c, LLMJudgeCriterion | AgentJudgeCriterion) and c.enabled for c in task.success_criteria):
        api_route = task.checker_context.api_route if task.checker_context else None
        try:
            routes.append(
                resolve_evaluation_route(
                    settings,
                    agent_route,
                    backend_override=api_route.route.value if api_route and api_route.route else None,
                    model_override=api_route.model if api_route else None,
                    params_override=api_route.params if api_route else None,
                    env_params_override=api_route.env_params if api_route else None,
                )
            )
        except ValueError:
            logger.warning("checker_context.api_route is not fully configured: no judge host is allowlisted.")
    return routes


def resolve_egress_targets(task: TaskDefinition, *, env: Mapping[str, str], settings: Settings) -> list[str]:
    """Every ``host:port`` the task's container may reach under ``network: llm_only``.

    The union of the hosts of each model route the task calls (see
    ``_model_routes``), the agent config's ``egress_hosts``, each
    ``system_one_judge`` ``base_url``, and ``sandbox.docker.egress_allowlist``.
    ``env`` is the host environment; only the variables the container receives
    count. Pure: reads only its arguments. Sorted and de-duplicated.

    Raises:
        ValueError: A LiteLLM endpoint, ``CODEX_BASE_URL``, a judge ``base_url`` or
            ``AWS_REGION`` names a host that cannot be allowlisted.
    """
    forwarded = forwarded_env(task, env)
    targets: set[str] = set()
    for route in _model_routes(task, settings):
        targets.update(_route_targets(route, forwarded))
    if task.agent is not None:
        targets.update(task.agent.egress_hosts(forwarded))
    for criterion in task.success_criteria:
        if isinstance(criterion, SystemOneJudgeCriterion):
            target = url_egress_target("system_one_judge base_url", criterion.base_url)
            if target is not None:
                targets.add(target)
    targets.update(task.sandbox.docker.egress_allowlist)
    return sorted(targets)


EGRESS_PROXY_MODULE = "egress_proxy.py"
EGRESS_PROXY_ALIAS = "coder-eval-egress"
EGRESS_PROXY_PORT = 3128
# Loopback inside the sidecar's own netns: only a `docker exec` there can reach it, never the task container.
EGRESS_CONTROL = "127.0.0.1:3129"
EGRESS_LABEL = "org.coder-eval.egress"
SIDECAR_EGRESS_DIR = "/work/egress"
SIDECAR_HEARTBEAT = "/work/heartbeat"
PROXY_URL = f"http://{EGRESS_PROXY_ALIAS}:{EGRESS_PROXY_PORT}"
NO_PROXY_HOSTS = "localhost,127.0.0.1,::1"
# Never forwarded from the host under llm_only: a host value would shadow the sidecar's.
PROXY_ENV_NAMES = frozenset(
    {
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "https_proxy",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "NODE_USE_ENV_PROXY",
    }
)
# TEST-NET-1 (RFC 5737): never routed. As the task container's upstream resolver it keeps
# Docker's embedded DNS answering the sidecar alias while external lookups go nowhere, even on
# a daemon that forwards internal-network queries from the host namespace (CVE-2024-29018).
BLACKHOLE_DNS = "192.0.2.1"
PRUNE_HINT = (
    f"docker rm -f $(docker ps -aq --filter label={EGRESS_LABEL}); "
    + f"docker network prune -f --filter label={EGRESS_LABEL}"
)

# Old enough that no live setup is still between `network create` and `start`.
RECLAIM_MIN_AGE = "10m"
# Hosts the judge CLIs call and do not need (docs/DOCKER_ISOLATION.md § Expected DENY lines).
GRADING_DENIAL_NOISE = frozenset({"http-intake.logs.us5.datadoghq.com:443", "api.anthropic.com:443"})

_POOL_EXHAUSTED = "all predefined address pools have been fully subnetted"
_DOCKER_TIMEOUT_SECONDS = 30.0
_PROBE_TIMEOUT_SECONDS = 5
_NETWORK_RM_ATTEMPTS = 5
_NETWORK_RM_RETRY_SECONDS = 1.0


@dataclass(frozen=True)
class EgressPlan:
    """What one container's sidecar allows: ``targets`` from the start, and what grading adds.

    ``grading_phase`` means the container announces when grading starts, so the sidecar
    marks it in its log; ``grading_targets`` are the hosts grading adds, and
    ``grading_any`` lets grading reach any host.
    """

    targets: tuple[str, ...]
    grading_targets: tuple[str, ...] = ()
    grading_any: bool = False
    grading_phase: bool = False

    def __post_init__(self) -> None:
        if self.switches_for_grading and not self.grading_phase:
            raise ValueError("A grading allowlist needs a grading phase to switch at.")

    @property
    def switches_for_grading(self) -> bool:
        return self.grading_any or bool(self.grading_targets)


@dataclass(frozen=True)
class EgressHandle:
    """The per-task internal network and proxy sidecar a ``network: llm_only`` container joins."""

    network: str
    sidecar: str
    plan: EgressPlan


def task_container_egress_argv() -> list[str]:
    """``docker run`` arguments the task container gets under ``network: llm_only``.

    No raw sockets (no crafted frames onto the internal bridge), a black-hole upstream
    resolver, and explicit (non-secret) ``--env`` pairs: the proxy
    variables point every tool at the sidecar, and ``LITELLM_LOCAL_MODEL_COST_MAP`` stops
    litellm fetching its cost map from a host that is not allowlisted.
    """
    argv: list[str] = ["--cap-drop", "NET_RAW", "--dns", BLACKHOLE_DNS]
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        argv += ["--env", f"{name}={PROXY_URL}"]
    for name in ("NO_PROXY", "no_proxy"):
        argv += ["--env", f"{name}={NO_PROXY_HOSTS}"]
    return [*argv, "--env", "NODE_USE_ENV_PROXY=1", "--env", "LITELLM_LOCAL_MODEL_COST_MAP=True"]


def build_network_create_argv(network: str) -> list[str]:
    """``docker`` arguments that create the per-task internal network with no host-reachable gateway."""
    return [
        "network",
        "create",
        "--internal",
        "--ipv6=false",
        "-o",
        "com.docker.network.bridge.inhibit_ipv4=true",
        "--label",
        f"{EGRESS_LABEL}=1",
        network,
    ]


def build_sidecar_create_argv(
    *,
    sidecar: str,
    network: str,
    image: str,
    egress_dir: Path,
    heartbeat: Path,
    stale_seconds: float,
    plan: EgressPlan,
) -> list[str]:
    """``docker`` arguments that create (not start) the proxy sidecar. Pure."""
    argv = [
        "create",
        "--name",
        sidecar,
        "--label",
        f"{EGRESS_LABEL}=1",
        "--network",
        network,
        "--network-alias",
        EGRESS_PROXY_ALIAS,
        "--add-host",
        f"{DOCKER_HOST_ALIAS}:host-gateway",
        "--sysctl",
        "net.ipv4.ip_forward=0",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--memory",
        "256m",
        "--pids-limit",
        "256",
        "-v",
        f"{egress_dir}:{SIDECAR_EGRESS_DIR}:ro",
        "-v",
        f"{heartbeat}:{SIDECAR_HEARTBEAT}:ro",
        "--entrypoint",
        "python3",
        image,
        "-I",
        f"{SIDECAR_EGRESS_DIR}/{EGRESS_PROXY_MODULE}",
        "serve",
        "--listen",
        f"0.0.0.0:{EGRESS_PROXY_PORT}",
        "--heartbeat",
        SIDECAR_HEARTBEAT,
        "--stale",
        f"{stale_seconds:g}",
    ]
    for target in plan.targets:
        argv += ["--allow", target]
    if plan.grading_phase:
        argv += ["--control", EGRESS_CONTROL]
        if plan.grading_any:
            argv.append("--grading-allow-any")
        for target in plan.grading_targets:
            argv += ["--grading-allow", target]
    return argv


def build_probe_argv(sidecar: str, targets: Sequence[str], *, direct: bool = False) -> list[str]:
    """``docker`` arguments that CONNECT to every target through the running sidecar.

    ``direct`` dials each target from the sidecar instead, for hosts the proxy does not allow yet.
    """
    via = ["--direct"] if direct else ["--proxy", f"{EGRESS_PROXY_ALIAS}:{EGRESS_PROXY_PORT}"]
    return [
        "exec",
        sidecar,
        "python3",
        "-I",
        f"{SIDECAR_EGRESS_DIR}/{EGRESS_PROXY_MODULE}",
        "probe",
        *via,
        "--timeout",
        str(_PROBE_TIMEOUT_SECONDS),
        *targets,
    ]


def build_grading_argv(sidecar: str) -> list[str]:
    """``docker`` arguments that switch the running sidecar to its grading allowlist."""
    return [
        "exec",
        sidecar,
        "python3",
        "-I",
        f"{SIDECAR_EGRESS_DIR}/{EGRESS_PROXY_MODULE}",
        "grading",
        "--control",
        EGRESS_CONTROL,
    ]


def _docker_sync(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


async def _docker(*args: str, timeout: float = _DOCKER_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """Run one ``docker`` command to its end, even when the caller is cancelled meanwhile.

    A cancelled worker thread keeps running, so a cancel that did not wait for it
    would let teardown race a ``docker create`` still in flight and leak its container.
    """
    return await _run_to_completion(asyncio.to_thread(_docker_sync, args, timeout))


async def _checked(what: str, *args: str, timeout: float = _DOCKER_TIMEOUT_SECONDS) -> str:
    """Run one setup step; return stdout, or raise EgressSetupError naming the step."""
    try:
        result = await _docker(*args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EgressSetupError(f"network: llm_only could not {what}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if _POOL_EXHAUSTED in detail:
            raise EgressSetupError(
                "network: llm_only could not create its per-task network: Docker has no free address pool "
                + f"({_POOL_EXHAUSTED}). Lower --max-parallel, remove leaked networks with "
                + f"`docker network prune --filter label={EGRESS_LABEL}`, or widen the daemon's "
                + "`default-address-pools` setting."
            )
        raise EgressSetupError(f"network: llm_only could not {what}: {detail}")
    return result.stdout


async def _probe(sidecar: str, targets: Sequence[str], *, direct: bool = False) -> None:
    try:
        result = await _docker(*build_probe_argv(sidecar, targets, direct=direct))
    except (OSError, subprocess.SubprocessError) as exc:
        raise EgressSetupError(f"network: llm_only egress probe could not run: {exc}") from exc
    if result.returncode == 0:
        return
    failing = [line.removeprefix("FAIL ") for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    detail = "; ".join(failing) or (result.stderr or result.stdout).strip() or f"exit code {result.returncode}"
    if direct:
        raise EgressSetupError(
            f"network: llm_only could not reach a grading host from the egress sidecar: {detail}. Check that "
            + "this host can reach the hosts in sandbox.docker.grading_egress_allowlist."
        )
    raise EgressSetupError(
        f"network: llm_only egress probe failed: {detail}. Check that this host can reach these targets, add "
        + "a missing host with sandbox.docker.egress_allowlist, and note that chaining to an upstream "
        + "(corporate) proxy is not supported."
    )


async def enter_grading(handle: EgressHandle) -> None:
    """Switch the sidecar to its grading phase; returns once the proxy confirms.

    Raises:
        EgressSetupError: The sidecar has no grading phase, or did not confirm the switch.
    """
    if not handle.plan.grading_phase:
        raise EgressSetupError("network: llm_only has no grading phase to switch to.")
    try:
        result = await _docker(*build_grading_argv(handle.sidecar))
    except (OSError, subprocess.SubprocessError) as exc:
        raise EgressSetupError(f"network: llm_only could not switch to the grading allowlist: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stdout or result.stderr).strip() or f"exit code {result.returncode}"
        raise EgressSetupError(f"network: llm_only could not switch to the grading allowlist: {detail}")


async def read_proxy_log(handle: EgressHandle) -> str | None:
    """The sidecar's log so far, from Docker: the run directory's copy is one the container could write."""
    result = await _best_effort("logs", handle.sidecar)
    return result.stdout if result is not None and result.returncode == 0 else None


def grading_denials(proxy_log: str, *, whole_log: bool) -> list[str]:
    """The ``host:port`` targets the proxy refused once grading started, less ``GRADING_DENIAL_NOISE``.

    ``whole_log`` is for a container that only grades; otherwise grading starts at the
    ``PHASE grading`` line, and a log without one has no grading part.
    """
    lines = proxy_log.splitlines()
    if not whole_log:
        start = next((i for i, line in enumerate(lines) if line.startswith("PHASE grading")), None)
        if start is None:
            return []
        lines = lines[start + 1 :]
    denied = {line.split(" ")[1] for line in lines if line.startswith("DENY ") and line.count(" ") >= 2}
    return sorted(denied - GRADING_DENIAL_NOISE)


async def _best_effort(*args: str, during: str = "teardown") -> subprocess.CompletedProcess[str] | None:
    try:
        return await _docker(*args)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("docker %s failed during egress %s: %s", " ".join(args[:2]), during, exc)
        return None


async def _reclaim_leaked() -> None:
    """Remove the stopped sidecars and unused networks that a killed coder-eval left behind.

    Prune never removes a running container or a network a container still uses, so a
    concurrent run keeps its own; a daemon busy with another prune just skips this one.
    """
    for kind in ("container", "network"):
        await _best_effort(
            kind,
            "prune",
            "--force",
            "--filter",
            f"label={EGRESS_LABEL}",
            "--filter",
            f"until={RECLAIM_MIN_AGE}",
            during="reclaim",
        )


async def _teardown(*, network: str | None, sidecar: str | None, log_path: Path) -> None:
    if sidecar is not None:
        logs = await _best_effort("logs", sidecar)
        if logs is not None and logs.returncode == 0:
            try:
                await asyncio.to_thread(write_text_atomic, log_path, logs.stdout + logs.stderr)
            except OSError as exc:
                logger.warning("Could not write the egress proxy log to %s: %s", log_path, exc)
        await _best_effort("rm", "-f", sidecar)
    if network is None:
        return
    for attempt in range(1, _NETWORK_RM_ATTEMPTS + 1):
        removed = await _best_effort("network", "rm", network)
        if removed is not None and (removed.returncode == 0 or "not found" in removed.stderr.lower()):
            return
        if attempt < _NETWORK_RM_ATTEMPTS:
            await asyncio.sleep(_NETWORK_RM_RETRY_SECONDS)
    logger.warning("Could not remove egress network %s; remove leaked egress resources with: %s", network, PRUNE_HINT)


async def _run_to_completion[T](awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` to its end across any number of cancels of the caller, then re-raise the cancel."""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("A docker step failed while its caller was cancelled: %s", task.exception())
        raise asyncio.CancelledError
    return task.result()


@contextlib.asynccontextmanager
async def egress_scope(
    *,
    container_name: str,
    image: str,
    egress_dir: Path,
    heartbeat: Path,
    stale_seconds: float,
    plan: EgressPlan,
    log_path: Path,
) -> AsyncIterator[EgressHandle]:
    """Create the internal network and proxy sidecar, probe every target, yield, then tear both down.

    ``egress_dir`` holds the proxy module and ``heartbeat`` must already exist on the
    host. Setup first reclaims what a killed run leaked. Teardown runs on every exit path
    and writes the sidecar log to ``log_path`` (atomically, so a symlink planted at that
    path is replaced, never followed).

    Rationale: .claude/notes/isolation.md § Why the sidecar watches the heartbeat

    Raises:
        EgressSetupError: Any setup step (image, network, sidecar, probe) failed.
    """
    network = f"{container_name}-net"
    sidecar = f"{container_name}-egress"
    created_network: str | None = None
    created_sidecar: str | None = None
    try:
        await _checked(
            f"find the framework image {image} for its egress sidecar (run `make docker-image`)",
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            image,
        )
        await _reclaim_leaked()
        created_network = network
        await _checked("create its per-task network", *build_network_create_argv(network))
        created_sidecar = sidecar
        await _checked(
            "create the egress sidecar",
            *build_sidecar_create_argv(
                sidecar=sidecar,
                network=network,
                image=image,
                egress_dir=egress_dir,
                heartbeat=heartbeat,
                stale_seconds=stale_seconds,
                plan=plan,
            ),
        )
        await _checked("attach the egress sidecar to the bridge network", "network", "connect", "bridge", sidecar)
        await _checked("start the egress sidecar", "start", sidecar)
        if plan.targets:
            await _probe(sidecar, plan.targets)
        elif not plan.switches_for_grading:
            logger.warning("network: llm_only with an empty allowlist: the container can reach no host at all.")
        if plan.grading_targets:
            await _probe(sidecar, plan.grading_targets, direct=True)
        logger.info("Egress sidecar %s on %s allows: %s", sidecar, network, ", ".join(plan.targets) or "(nothing)")
        if plan.switches_for_grading:
            grading = "any host" if plan.grading_any else ", ".join(plan.grading_targets)
            logger.info("Egress sidecar %s also allows, once grading starts: %s", sidecar, grading)
        yield EgressHandle(network=network, sidecar=sidecar, plan=plan)
    finally:
        await _run_to_completion(_teardown(network=created_network, sidecar=created_sidecar, log_path=log_path))

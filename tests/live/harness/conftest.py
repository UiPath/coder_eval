"""One real turn, compiled from a task in `tasks/` and run on every driver, with a real model.

A scenario asks for `live_session`, which compiles the plan for one task with the overrides it
names, starts the environment, builds the workspace and opens a `TurnRunner` whose sink is a
`RunStore` under ``tmp_path``.

The kind under test comes from the module's own ``LIVE_KIND`` and reaches the runner through
`registry()`, so one set of fixtures serves every harness. `LIVE_KINDS` says what each kind needs
to run here.

The credential travels only in `EnvSpec.environ`: locally it is the child's base environment, and
under docker it is forwarded by NAME, so its value never reaches an argv or a stored line
(ADR 0009#no-credential-value-reaches). A stream is exported only through `record_stream`, which hands it to
`coder_eval.testing.scrub` — the gate that masks, reassembles and then refuses its own output.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from dotenv import dotenv_values, load_dotenv

from coder_eval.cli.task_files import expand_task_files
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.docker_owner import probe
from coder_eval.env.plugins import skill_trees
from coder_eval.env.protocol import Environment, EnvSpec
from coder_eval.env.workspace import build_workspace, require_contract
from coder_eval.grading.registry import armed_verdicts
from coder_eval.harness.attempt import AttemptResult, RunnerBudgets
from coder_eval.harness.base import Harness, adapter_files_of
from coder_eval.harness.launch import LaunchSpec, home_copies, launch_spec, requested_of
from coder_eval.harness.registry import registry
from coder_eval.harness.runner import TurnRunner
from coder_eval.pipeline.environments import launch_credentials, task_secrets
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import registered_harness_settings
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.overrides import build_overrides
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode
from coder_eval.schema.inputs.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD, RunLimits
from coder_eval.schema.inputs.routing import to_bedrock_inference_profile
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import ErrorCategory, Outcome
from coder_eval.schema.records.extension import TrajectoryExtension, extension_of
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.records.stream import HarnessLine, RunnerLine
from coder_eval.schema.settings import Settings
from coder_eval.testing.scrub import masked_paths, scrub_stream
from tests.contract.env.conftest import (
    DOCKER_USERS,
    DRIVERS,
    FRAMEWORK_IMAGE,
    build_environment,
    docker_is_usable,
    is_docker,
)
from tests.live.gates import skip_unmet
from tests.live.models import HAIKU, LIVE_MODELS, LiveModel


REPO = Path(__file__).resolve().parents[3]
CREDENTIALS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
"""What Claude Code accepts. A container is reached by name-only forwarding, never by value."""

AZURE = ("AZURE_API_KEY", "AZURE_RESOURCE_NAME")
"""What the Azure deployment Pi and OpenCode run on needs. Both names, or neither is usable."""

BEDROCK = ("AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION")
"""What the Bedrock route needs: the bearer token and the region its host and model prefix come from."""

OPENROUTER = ("OPENROUTER_API_KEY",)
"""What the LiteLLM proxy's ``openrouter/*`` models need, the gateway model among them."""

CODEX = ("CODEX_API_KEY",)
"""What the Codex app-server authenticates with, and what its custom provider's ``env_key`` names.
The adapter receives it on stdin and puts it in the app-server's environment only (arch#codex)."""

CODEX_ENDPOINT = "CODEX_BASE_URL"
"""The custom provider Codex runs on. It reaches the app-server in the thread options (arch#codex)."""

DELEGATE = (
    "DELEGATE_AUTH_TOKEN",
    "DELEGATE_TENANT_ID",
    "DELEGATE_ORG_ID",
    "DELEGATE_ORG_SLUG",
    "DELEGATE_TENANT_SLUG",
)
"""What the Delegate host builds the SDK ``auth`` from. All five names, or none is usable."""

UIP_LOGIN_FILE = ".uipath/.auth"
"""Where `uip login` writes its token and the organization and tenant it is for, under the user's HOME."""

UIP_LOGIN_NAMES = {
    "DELEGATE_AUTH_TOKEN": "UIPATH_ACCESS_TOKEN",
    "DELEGATE_ORG_ID": "UIPATH_ORGANIZATION_ID",
    "DELEGATE_TENANT_ID": "UIPATH_TENANT_ID",
    "DELEGATE_ORG_SLUG": "UIPATH_ORGANIZATION_NAME",
    "DELEGATE_TENANT_SLUG": "UIPATH_TENANT_NAME",
}
"""Each `DELEGATE` name, and the name `uip login` writes its value under (docs/agents/DELEGATE.md)."""

GEMINI = ("GEMINI_API_KEY",)
"""What the Antigravity harness authenticates with. The adapter receives it on stdin and
the SDK sends it in its own init event; no container environment holds it."""

RECORD_STREAMS = "RECORD_STREAMS"
"""Set it to export a scenario's own ``stream.jsonl`` as a committed fixture."""

CLAUDE_LOGIN_CHECK = ("claude", "auth", "status")
"""What says the host's Claude is logged in. On the local driver the HOME is the host's own,
so a keychain login counts as much as a credentials file."""

PI_PROVIDER_FILE = ".pi/agent/models.json"
"""Where Pi reads a custom provider from, relative to the agent HOME."""


def pi_provider_config(model: str, resource: str) -> str:
    """Pi's provider file for the Azure deployment ``model`` names.

    The key is the string ``$AZURE_API_KEY``, never its value: this file lands inside the
    environment, and a credential reaches a CLI only through `EnvSpec.environ`.
    """
    provider, _, model_id = model.partition("/")
    return json.dumps(
        {
            "providers": {
                provider: {
                    "baseUrl": f"https://{resource}.openai.azure.com/openai/v1",
                    "api": "openai-responses",
                    "apiKey": f"${AZURE[0]}",
                    "models": [{"id": model_id, "name": model_id, "reasoning": True}],
                }
            }
        },
        indent=2,
    )


def pi_provider_files() -> dict[str, str]:
    return {PI_PROVIDER_FILE: pi_provider_config(os.environ["PI_SPIKE_MODEL"], os.environ[AZURE[1]])}


@dataclass(frozen=True)
class LiveKind:
    """What one harness kind needs before a live turn of it can run here.

    ``credentials`` is a list of ALTERNATIVES, each of which is a complete set: Claude accepts
    either of two names, while the Azure deployment needs both of its own. ``model`` is the
    kind's entry in `tests.live.models.LIVE_MODELS`. ``endpoints`` names the variables whose
    provider URL the session hands the harness some other way than the environment: no container
    is told to forward one, and no recording may quote its host.

    ``in_environment`` is whether the credential travels in `EnvSpec.environ` at all. It is
    ``False`` for a kind whose plugin reads the key from `Settings` on the HOST and hands it to
    the agent over its own channel: the key is still needed and still a value no recording may
    quote, but the live suite keeps it from the agent's commands (arch#antigravity).
    """

    credentials: tuple[tuple[str, ...], ...]
    model: LiveModel
    login_check: tuple[str, ...] | None = None
    """The command whose exit 0 says the host's CLI is logged in; the local driver's alternative."""
    provider_files: Callable[[], Mapping[str, str]] = dict
    """Builds the text of each file the CLI reads its provider from, by its HOME-relative path."""
    endpoints: tuple[str, ...] = ()
    in_environment: bool = True
    plain: tuple[str, ...] = ()
    """Names the child's environment also carries that are no secret: forwarded, never masked."""
    image_arch: str | None = None
    """The framework image architecture the kind needs, or ``None`` for any; another image skips its
    docker drivers."""
    route_secrets: tuple[str, ...] = ()
    """Secrets the launch reads from `Settings` for its route, never from the child's environment:
    not forwarded, but a value no recording may quote (the Bedrock token)."""
    host_home_files: Mapping[str, str] = field(default_factory=dict)
    """The text of each file that the empty HOME of a credential run starts with, by its relative path."""

    @property
    def names(self) -> tuple[str, ...]:
        """Every credential name, deduplicated: what the session must find before it runs."""
        return tuple(dict.fromkeys(name for alternative in self.credentials for name in alternative))

    @property
    def secret_names(self) -> tuple[str, ...]:
        """Every name whose value a recording must mask: the credentials, then the route's secrets."""
        return (*self.names, *self.route_secrets)

    @property
    def forwarded(self) -> tuple[str, ...]:
        """What the child's environment carries: the credential names, then the plain names."""
        return (*self.names, *self.plain) if self.in_environment else self.plain


def opencode_plugin_placeholder() -> dict[str, str]:
    """The files that tell OpenCode its plugin package is installed, with no package behind them.

    OpenCode downloads the package into a HOME without it, and a model request of the turn waits until
    the download ends. The framework image has the real package. No live case loads a custom tool,
    which is what imports it.
    """
    package = {"dependencies": {"@opencode-ai/plugin": "*"}}
    lock = {"lockfileVersion": 3, "packages": {"": package}}
    return {
        ".config/opencode/package.json": json.dumps(package),
        ".config/opencode/package-lock.json": json.dumps(lock),
        ".config/opencode/node_modules/.keep": "",
    }


LIVE_KINDS: dict[str, LiveKind] = {
    "claude-code": LiveKind(
        credentials=tuple((name,) for name in CREDENTIALS),
        model=LIVE_MODELS["claude-code"],
        login_check=CLAUDE_LOGIN_CHECK,
        route_secrets=BEDROCK[:1],
    ),
    "pi": LiveKind(credentials=(AZURE,), model=LIVE_MODELS["pi"], provider_files=pi_provider_files),
    "opencode": LiveKind(
        credentials=(AZURE,), model=LIVE_MODELS["opencode"], host_home_files=opencode_plugin_placeholder()
    ),
    "codex": LiveKind(
        credentials=(CODEX,), model=LIVE_MODELS["codex"], endpoints=(CODEX_ENDPOINT,), in_environment=False
    ),
    "antigravity": LiveKind(credentials=(GEMINI,), model=LIVE_MODELS["antigravity"], in_environment=False),
    "grok-build": LiveKind(
        credentials=(("GROK_API_KEY",),),
        model=LIVE_MODELS["grok-build"],
        endpoints=("GROK_BASE_URL",),
        route_secrets=BEDROCK[:1],
    ),
    "freehand": LiveKind(
        credentials=(("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),),
        model=LIVE_MODELS["freehand"],
        endpoints=("FREEHAND_OPENAI_BASE_URL",),
        route_secrets=BEDROCK[:1],
    ),
    "delegate": LiveKind(
        credentials=(DELEGATE,),
        model=LIVE_MODELS["delegate"],
        in_environment=False,
        plain=("DELEGATE_SDK_PATH", "DELEGATE_SDK_NODE_MODULES"),
        image_arch="amd64",
    ),
}
"""Per kind, what it costs to run one live turn of it. A kind absent here has no live suite yet."""


def harness_for(kind: str) -> Harness:
    """The harness a live session drives: the one ``kind`` registered, never a named class.

    The one place this suite decides what it is testing. `tests/unit/live/test_live_kinds.py`
    is what holds it, because a session that built another kind's harness would fail on the
    first turn — at the cost of a real model call — rather than at collection.
    """
    return registry()[kind]()


def _complete(alternative: Sequence[str]) -> bool:
    return all(os.environ.get(name) for name in alternative)


def credential_present(alternatives: Sequence[Sequence[str]] = tuple((n,) for n in CREDENTIALS)) -> bool:
    """Whether one complete credential set is reachable, loading ``.env`` on the first ask.

    A module-level load would run during collection of every unit run — `tests/live` is inside
    ``testpaths`` and pytest deselects by marker only after it has imported the module — and put
    every key in `.env` into the whole suite's `os.environ`.
    """
    if any(_complete(alternative) for alternative in alternatives):
        return True
    load_local_credentials()
    return any(_complete(alternative) for alternative in alternatives)


def load_local_credentials() -> None:
    """Load the `uip login` file, then ``.env``. Neither replaces a name that is already set."""
    load_uip_login()
    load_dotenv(REPO / ".env")


def load_uip_login() -> None:
    """Export the Delegate credential from the last `uip login`, if the environment sets none of it.

    Its token lasts one hour, so a token copied into ``.env`` expires; the login file is the
    current one. It loads before ``.env``, so it wins over ``.env``, and a name the shell set
    wins over both. All five values come from one login, or none does.
    """
    __tracebackhide__ = True
    path = Path.home() / UIP_LOGIN_FILE
    if any(name in os.environ for name in UIP_LOGIN_NAMES) or not path.is_file():
        return
    login = dotenv_values(path)
    values = {name: value for name, source in UIP_LOGIN_NAMES.items() if (value := login.get(source))}
    if len(values) == len(UIP_LOGIN_NAMES):
        os.environ.update(values)


def host_login(live: LiveKind) -> bool:
    """Whether the host's CLI is logged in, for a local run whose HOME is the host's.

    A docker run cannot use it: a container reaches no keychain, so it needs a
    credential in the environment.
    """
    if live.login_check is None or (binary := shutil.which(live.login_check[0])) is None:
        return False
    done = subprocess.run(
        [binary, *live.login_check[1:]], stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False
    )
    return done.returncode == 0


def live_secrets(live: LiveKind) -> tuple[str, ...]:
    """Every value this kind's credential names carry right now, then each endpoint's host.

    What a recording may never quote. No pattern names an undelimited hex or base64 key, so the
    recorder tells the scrub what it handed the child instead of hoping a shape catches it. The
    leak gate refuses a URL by its scheme, and an error text can still quote a bare host, which
    names the account's own resource as `AZURE_RESOURCE_NAME` does for Pi and OpenCode.

    The frame is hidden from a pytest traceback: it holds the values themselves, and a run with
    ``--showlocals`` prints the locals of every frame.
    """
    __tracebackhide__ = True
    values = tuple(value for name in live.secret_names if (value := os.environ.get(name)))
    hosts = tuple(host for name in live.endpoints if (host := urlparse(os.environ.get(name, "")).hostname))
    return values + hosts


def every_live_secret() -> tuple[str, ...]:
    """Every credential value any kind could be holding in THIS process, for a gate's mask.

    `refuse_leaks_in` masks the excerpt it quotes, and the offline suite that re-reads every
    committed recording has no session to ask. This is what it asks instead: the same names
    `LIVE_KINDS` declares, read off `os.environ` without loading ``.env``, so a developer with
    a key exported sees it masked and a bare CI sees an empty tuple.
    """
    __tracebackhide__ = True
    return tuple(dict.fromkeys(value for live in LIVE_KINDS.values() for value in live_secrets(live)))


def on_bedrock(live: LiveKind) -> bool:
    """Whether this kind runs on the Bedrock route: ``API_BACKEND=bedrock``, as the CLI reads it
    (the environment, then ``.env``), and a kind Bedrock serves."""
    if not live.model.on_bedrock:
        return False
    load_local_credentials()
    return Settings().api_backend is ApiBackend.BEDROCK


BEDROCK_REGION = "us-east-1"
"""The region of the Bedrock cases: the region where `GROK_ON_BEDROCK` was measured. The cases set
it, so a shell or a ``.env`` that names another region does not change the endpoint."""


def use_bedrock(monkeypatch: pytest.MonkeyPatch, model: str) -> str | None:
    """Point the next session or run at the Bedrock route, and return the id the record must apply for ``model``.

    ``BEDROCK_MODEL`` gets `HAIKU` when it is unset: the route check needs a value, and the judge
    route reads it. The case skips when the Bedrock token is not reachable.
    """
    if not credential_present((BEDROCK[:1],)):
        skip_unmet(f"the Bedrock endpoint needs {BEDROCK[0]} in the environment or in .env")
    monkeypatch.setenv("API_BACKEND", "bedrock")
    monkeypatch.setenv(BEDROCK[1], BEDROCK_REGION)
    if not os.environ.get("BEDROCK_MODEL"):
        monkeypatch.setenv("BEDROCK_MODEL", HAIKU)
    return to_bedrock_inference_profile(model, BEDROCK_REGION)


def live_model(live: LiveKind) -> str | None:
    """The model id the session compiles with; the Bedrock route qualifies it."""
    if live.model.bedrock is not None and on_bedrock(live):
        return live.model.bedrock
    return live.model.resolve()


def missing_model(live: LiveKind) -> str | None:
    """Why this kind has no model to run, or ``None``. Asked after `.env` has been loaded."""
    if live_model(live) is not None:
        return None
    return f"{live.model.variable} names the model for this kind and is set neither in the environment nor in .env"


@pytest.fixture
def kind(request: pytest.FixtureRequest) -> str:
    """The harness kind under test, named by the module's own ``LIVE_KIND``."""
    found = getattr(request.module, "LIVE_KIND", None)
    assert found in LIVE_KINDS, f"{request.module.__name__} must set LIVE_KIND to one of {sorted(LIVE_KINDS)}"
    return str(found)


@pytest.fixture(params=DRIVERS)
def driver(request: pytest.FixtureRequest, kind: str) -> str:
    """The driver under test, skipped with its reason when this host cannot run it.

    A container is reached only by a forwarded name, so the docker half needs a credential in the
    environment; the local half may instead use the host's own login, where the kind has one.
    The credential check runs here rather than at import, so collecting this module reads nothing
    and changes nothing.
    """
    live = LIVE_KINDS[kind]
    name = str(request.param)
    if on_bedrock(live):
        if is_docker(name) and (why := docker_is_usable()) is not None:
            skip_unmet(why)
        if not credential_present((BEDROCK,)):
            skip_unmet(f"API_BACKEND=bedrock needs {' and '.join(BEDROCK)} in the environment or in .env")
    elif is_docker(name):
        if (why := docker_is_usable()) is not None:
            skip_unmet(why)
        if not credential_present(live.credentials):
            skip_unmet(f"docker needs {wanted(live)} in the environment or in .env")
    elif not (credential_present(live.credentials) or host_login(live)):
        skip_unmet(f"no {wanted(live)}{or_login(live)}")
    if is_docker(name) and (why := image_arch_unmet(live)) is not None:
        skip_unmet(why)
    if (why := missing_model(live)) is not None:
        skip_unmet(why)
    return name


@functools.cache
def _framework_image_arch() -> str:
    """The architecture of `FRAMEWORK_IMAGE`, or ``""`` when docker cannot name it. Asked once per session."""
    found = probe(
        shutil.which("docker") or "docker", "image", "inspect", FRAMEWORK_IMAGE, "--format", "{{.Architecture}}"
    )
    return found.stdout.decode().strip()


def image_arch_unmet(live: LiveKind) -> str | None:
    """Why the framework image cannot run ``live`` under docker, or ``None`` when it can.

    The image's architecture decides, not the daemon's: Rosetta runs an amd64 image on an arm64
    daemon (ADR 0023#delegate-runs-under-docker). A caller asks `docker_is_usable` first.
    """
    if live.image_arch is None or (found := _framework_image_arch()) == live.image_arch:
        return None
    return (
        f"this kind needs an {live.image_arch} {FRAMEWORK_IMAGE}, not {found or 'none'}; "
        f"run `make docker-image DOCKER_PLATFORM=linux/{live.image_arch}`"
    )


def wanted(live: LiveKind) -> str:
    return " or ".join(" and ".join(alternative) for alternative in live.credentials)


def or_login(live: LiveKind) -> str:
    return "" if live.login_check is None else f" and `{' '.join(live.login_check)}` fails"


def live_environ(home: Path, live: LiveKind, *, host_user: bool = False) -> dict[str, str]:
    """What the child's environment starts from: a PATH, a HOME under the test, the credential.

    The credential is read here and nowhere else; it reaches the CLI through `EnvSpec.environ`,
    which is the one channel that never becomes an argv token or a stored record. A kind whose
    plugin hands the key to the agent itself forwards none, and `LiveKind.forwarded` is empty
    for it: the run still needs the key, on the host. ``host_user`` also carries ``USER``, for a
    local run on the real HOME: the macOS keychain login is found by the login user.
    """
    __tracebackhide__ = True
    environ = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home)}
    if host_user and (user := os.environ.get("USER")):
        environ["USER"] = user
    for name in live.forwarded:
        value = os.environ.get(name)
        if value:
            environ[name] = value
    return environ


def compile_one(task: str, overrides: Mapping[str, Any], *, kind: str) -> tuple[Plan, TaskPlan]:
    """The compiled plan for one task file, for one kind, with the overrides a scenario names."""
    experiment, default_experiment = load_experiments(None, environ={})
    live = LIVE_KINDS[kind]
    model = live_model(live)
    assert model is not None, f"{kind} named no model to run"
    backend = ApiBackend.BEDROCK if on_bedrock(live) else None
    harness_settings = registered_harness_settings()
    result = compile_plan(
        expand_task_files([REPO / "tasks" / task]),
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(
            overrides={"agent.model": model, **build_overrides(set_overrides=live.model.overrides), **overrides},
            agent_type=kind,
            backend=backend,
            environ={},
            cwd=REPO,
        ),
        settings=Settings(),
        run_id=f"{kind}-live",
        harness_settings=harness_settings,
        created_at=datetime(2026, 3, 3, 12, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), f"{task} must compile: {result}"
    return result, result.tasks[0]


def env_spec(
    entry: TaskPlan, tmp_path: Path, driver: str, kind: str, live: LiveKind, *, skill_trees: Path | None = None
) -> EnvSpec:
    """The task's own sandbox, switched to the driver under test and told to carry the token.

    A docker scenario carries ``skill_trees``, the host directory its container mounts, and the
    task secrets each exec gets, as `coder_eval.pipeline.environments.env_spec` gives them.
    """
    assert entry.task is not None
    sandbox = entry.task.sandbox
    if is_docker(driver):
        docker = sandbox.docker.model_copy(
            update={
                "env_passthrough_extra": [*sandbox.docker.env_passthrough_extra, *live.forwarded],
                "user": DOCKER_USERS[driver],
            }
        )
        sandbox = sandbox.model_copy(update={"driver": "docker", "docker": docker})
    else:
        sandbox = sandbox.model_copy(update={"driver": "tempdir"})
    environ = live_environ(
        tmp_path / "home", live, host_user=not is_docker(driver) and host_home_for(tmp_path, live) == Path.home()
    )
    return EnvSpec(
        workspace=tmp_path / "workspace",
        preservation=PreservationMode.NONE,
        sandbox=sandbox,
        task_id=entry.key.task_id,
        capture_ignore=frozenset(),
        environ=environ,
        skill_trees=skill_trees if is_docker(driver) else None,
        adapter=adapter_files_of(registry()[kind]),
        vendor_dir=registry()[kind].vendor_dir(environ),
        secrets=task_secrets(sandbox.docker, environ) if is_docker(driver) else {},
    )


@dataclass
class LiveSession:
    """One opened replicate: the environment it runs in, and the turns a scenario asks of it."""

    env: Environment
    entry: TaskPlan
    build: WorkspaceBuild
    runner: TurnRunner
    store: RunStore
    lines: list[HarnessLine | RunnerLine]
    version: str | None
    tmp_path: Path
    kind: str
    harness: Harness
    provider_files: tuple[str, ...] = field(default_factory=tuple)

    def spec_for(self, prompt: str, session: str | None, turn: int = 1) -> LaunchSpec:
        """One turn's launch inputs: the prompt it opens with, and the session it continues.

        The `coder_eval.harness.driver.SpecFor` a `DialogDriver` is handed, and what `turn`
        builds for itself. The agent's model credential travels in the launch, as `execute` sends it.
        """
        return launch_spec(
            self.entry,
            self.build,
            prompt=prompt,
            settings=Settings(),
            harness_settings=registered_harness_settings().get(self.entry.harness.kind),
            isolation=self.env.capabilities.isolation,
            session=session,
            credentials=launch_credentials(self.entry, self.env.spec.environ),
        )

    async def turn(
        self, *, prompt: str | None = None, adapt: Callable[[LaunchSpec], LaunchSpec] | None = None
    ) -> AttemptResult:
        """Run one turn, optionally with another prompt and a spec a scenario reshaped."""
        assert self.entry.task is not None
        spec = self.spec_for(
            prompt if prompt is not None else (self.entry.task.initial_prompt or ""), self.runner.session
        )
        return await self.runner.run_turn(adapt(spec) if adapt is not None else spec)

    @property
    def trajectory(self) -> Trajectory:
        return self.runner.reducer.snapshot()

    @property
    def totals(self) -> TrajectoryExtension:
        found = extension_of(self.trajectory.extra, TrajectoryExtension)
        assert found is not None, "the fold always writes its own extension"
        return found

    @property
    def stream_path(self) -> Path:
        return self.store.stream_path(self.entry.key)

    def events(self) -> list[str]:
        """The runner's own events in order, with every teed harness line dropped."""
        return [line.event for line in self.lines if not isinstance(line, HarnessLine)]

    def stdout_lines(self) -> list[str]:
        return [line.line for line in self.lines if isinstance(line, HarnessLine) and line.src == "stdout"]


BACKEND_FAULT = "An unexpected error occurred on the server. Please try again later."
"""The whole message of the Delegate backend for a fault of its own."""


class ProviderFaultError(Exception):
    """A live turn that a rate limit or a backend fault ended: it measured nothing about the harness."""


def raise_for_provider_fault(attempted: AttemptResult) -> None:
    """Raise when a rate limit or a `BACKEND_FAULT` crashed the turn.

    A case calls it after the checks that hold for a crashed turn too, so a rerun hides no violation.

    Raises:
        ProviderFaultError: the provider ended the turn.
    """
    if attempted.line.outcome is Outcome.CRASHED and (
        attempted.error_kind is ErrorCategory.AGENT_RATE_LIMIT or BACKEND_FAULT in (attempted.line.error or "")
    ):
        raise ProviderFaultError(attempted.line.error)


@contextlib.asynccontextmanager
async def live_session(
    task: str,
    *,
    kind: str,
    driver: str,
    tmp_path: Path,
    overrides: Mapping[str, Any] | None = None,
    budgets: RunnerBudgets | None = None,
    limits: RunLimits | None = None,
    home_files: Mapping[str, str] | None = None,
) -> AsyncGenerator[LiveSession]:
    """Compile, start, build and open — and stop the environment however the scenario ends.

    The monitor is armed with whatever the task arms (`armed_verdicts`, empty for every task
    that declares no ``stop_early`` block) under the task's own gate threshold, so an early-stop
    scenario runs the way the pipeline will run it. The harness is the one ``kind`` registers, so
    a scenario cannot run one kind's task against another's decoder. The runner is built with
    ``retries=False``: a live rate limit is `RunLimits`-sized minutes of backoff (agent_rate_limit is
    five attempts, the first after 60 s), so a retrying live suite would stall rather than report;
    here the attempt crashes, and a `cli_live` body runs once more (`raise_for_provider_fault`,
    ADR 0020#rate-limited-live-case-reruns). ``home_files`` is the text of each extra file to stage
    in the agent HOME, by its HOME-relative path.
    """
    live = LIVE_KINDS[kind]
    plan, entry = compile_one(task, overrides or {}, kind=kind)
    assert entry.task is not None
    assert entry.task.agent is not None
    contract = require_contract(entry)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan)
    with skill_trees() as trees:
        environment = build_environment(driver, env_spec(entry, tmp_path, driver, kind, live, skill_trees=trees))
        await environment.start()
        try:
            build = await build_workspace(
                environment,
                entry,
                host_home=host_home_for(tmp_path, live),
                home_files=home_copies(
                    contract,
                    entry.routes.agent,
                    launch_credentials(entry, environment.spec.environ),
                    no_mount=False,
                ),
            )
            provider_files = await _stage_provider_files(environment, build, live, tmp_path, home_files or {})
            lines: list[HarnessLine | RunnerLine] = []

            def sink(line: HarnessLine | RunnerLine) -> None:
                lines.append(line)
                store.append_stream_line(entry.key, line)

            harness = harness_for(kind)
            run_limits = entry.task.run_limits
            runner = TurnRunner(
                harness,
                environment,
                requested=requested_of(
                    entry.task.agent,
                    entry.staged_plugins,
                    model=harness.effective_model(
                        entry.task.agent, entry.routes.agent, registered_harness_settings().get(kind)
                    ),
                ),
                contract=contract,
                limits=limits if limits is not None else run_limits,
                armed=armed_verdicts(entry.task),
                stream=sink,
                budgets=budgets if budgets is not None else _budgets_for(run_limits),
                path_prepend=tuple(build.path_prepend),
                gate_threshold=run_limits.stop_early_gate_threshold
                if run_limits
                else DEFAULT_STOP_EARLY_GATE_THRESHOLD,
                retries=False,
            )
            version = await runner.open()
            # After the probe, as the pipeline's order has it: a CLI's `--version` writes its own
            # state into HOME (Codex's `.codex`), which the uid agent must own.
            await environment.hand_over(build)
            try:
                yield LiveSession(
                    environment, entry, build, runner, store, lines, version, tmp_path, kind, harness, provider_files
                )
            finally:
                await runner.close()
        finally:
            await environment.stop()


def write_files(root: Path, files: Mapping[str, str]) -> None:
    """Write the text of each file under ``root``, by its relative path."""
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


async def _stage_provider_files(
    env: Environment, build: WorkspaceBuild, live: LiveKind, tmp_path: Path, extra: Mapping[str, str]
) -> tuple[str, ...]:
    """Put the kind's own provider configuration and the ``extra`` files in the agent HOME, and say where it landed.

    `HomeStep` gives no other dotfile (under docker it copies only the kind's `home_copies`),
    so a CLI that reads its providers from another dotfile gets it
    here — built from the environment's own variables rather than copied from the host, so the
    file is the suite's and carries no value of the host's.

    A kind that declares `provider_files` and finds no HOME to stage them in has nowhere to put its
    provider, so this raises rather than answering the empty tuple a caller cannot tell apart
    from "this kind needs none".

    Raises:
        RuntimeError: the HOME is the real one (`refuse_the_real_home`).
    """
    files = {**live.provider_files(), **extra}
    if not files:
        return ()
    assert build.home is not None, f"{live} has HOME files and the workspace built no HOME to stage them in"
    refuse_the_real_home(env, build)
    staged = tmp_path / "provider-home"
    write_files(staged, files)
    await env.upload(staged, build.home)
    return tuple(f"{build.home}/{relative}" for relative in files)


def refuse_the_real_home(env: Environment, build: WorkspaceBuild) -> None:
    """Refuse to stage a provider file into ``Path.home()``: a live test never writes there.

    On a local environment the HOME is the host HOME itself, so a scenario without a
    credential, whose `host_home_for` is the real HOME, must not upload into it.

    Raises:
        RuntimeError: the environment is local and the build's HOME is ``Path.home()``.
    """
    if env.capabilities.isolation == "none" and build.home == str(Path.home()):
        raise RuntimeError(f"a live test must not write provider files into the real HOME {build.home}")


def host_home_for(tmp_path: Path, live: LiveKind) -> Path:
    """The agent's host HOME: a directory with the kind's `host_home_files` only, unless the login is what pays.

    Under docker the kind's `home_copies` are copied from it; on the local driver it
    *is* the HOME.
    A run with a token needs nothing of the host's, so it gets its own empty directory, made here
    because nothing copies a HOME into it on the local driver.
    """
    if not credential_present(live.credentials):
        return Path.home()
    home = tmp_path / "host-home"
    home.mkdir(exist_ok=True)
    write_files(home, live.host_home_files)
    return home


def _budgets_for(limits: RunLimits | None) -> RunnerBudgets:
    """The turn deadline the task asked for. The pipeline always passes one."""
    return RunnerBudgets(turn_timeout_s=None if limits is None else limits.turn_timeout)


async def cli_version(session: LiveSession) -> str | None:
    """The kind's own version probe inside the environment, reduced the way the harness does."""
    return await session.harness.probe(session.env, path_prepend=tuple(session.build.path_prepend))


def fixtures_dir(kind: str) -> Path:
    """Where this kind's committed streams live, recorded ones beside converted ones."""
    return REPO / "tests" / "contract" / "harness" / kind


def record_stream(session: LiveSession, name: str, *, secrets: Sequence[str] = ()) -> Path | None:
    """Export this scenario's stream as a committed fixture, scrubbed, when the run asked for it.

    The run store redacts only credentials, so `coder_eval.testing.scrub` masks the
    host state too and refuses its own output when anything host-shaped survived. The session's
    own credential values go with it: they are the one class of secret no pattern can name.

    ``secrets`` is what a scenario spent BESIDE the kind's own — a dialog also pays a second
    model, on the host, to play the user, and no kind's row in `LIVE_KINDS` names that one.

    The frame is hidden from a pytest traceback for the reason `scrub._refuse_leaks` states: it
    holds credential values, and a run with ``--showlocals`` prints them.
    """
    __tracebackhide__ = True
    if not os.environ.get(RECORD_STREAMS):
        return None
    destination = fixtures_dir(session.kind) / f"live_{name}.jsonl"
    roots = (session.tmp_path, session.build.root, session.build.scratch)
    return scrub_stream(
        session.stream_path,
        destination,
        paths=masked_paths(*(str(root) for root in roots)),
        secrets=(*live_secrets(LIVE_KINDS[session.kind]), *secrets),
    )


PROXY_START_SECONDS = 180.0
"""How long the proxy may take to answer its liveness probe; a cold start installs its packages."""

PROXY_STOP_SECONDS = 10.0
"""How long the proxy may take to stop after SIGTERM, before it gets SIGKILL."""

PROXY_LOG_TAIL = 40
"""How many lines of the proxy log a failed start shows."""

GATEWAY_VARIABLES = ("LITELLM_BASE_URL", "LITELLM_AUTH_TOKEN", "LITELLM_MODEL", "LITELLM_COST_LOG")
"""What the gateway case sets for its own proxy. ``coder-eval run`` loads ``.env`` over the
environment, so a ``.env`` that sets one of them would send the run to another proxy."""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _live(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/health/liveliness", timeout=2) as answer:  # noqa: S310 — a local URL
            return answer.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _stop(proc: subprocess.Popen[bytes]) -> None:
    """End the proxy and its children: the script runs ``uv``, which runs ``litellm``.

    On POSIX the whole process group gets SIGTERM and then SIGKILL, so a ``litellm`` child that
    outlives ``uv`` stops too.
    """
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=PROXY_STOP_SECONDS)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    elif proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=PROXY_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.fixture(scope="module")
def gateway(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str, Path]]:
    """A LiteLLM proxy of `tools/litellm_proxy` on a free port: ``(base URL, master key, cost log)``.

    The proxy does not start without the Bedrock token, and it calls the gateway model through
    OpenRouter, so the case skips when either key is not reachable. A proxy that does not start
    fails the case with the end of its log.
    """
    for needed in (BEDROCK[0], OPENROUTER[0]):
        if not credential_present(((needed,),)):
            skip_unmet(f"the LiteLLM proxy needs {needed} in the environment or in .env")
    folder = tmp_path_factory.mktemp("gateway")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    master_key = f"sk-live-{secrets.token_hex(12)}"
    cost_log = folder / "costs.jsonl"
    log_path = folder / "proxy.log"
    env = {**os.environ, "LITELLM_PORT": str(port), "LITELLM_MASTER_KEY": master_key, "LITELLM_COST_LOG": str(cost_log)}
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            [str(REPO / "tools/litellm_proxy/start-litellm.sh")],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    try:
        deadline = time.monotonic() + PROXY_START_SECONDS
        while not _live(base_url):
            if proc.poll() is not None or time.monotonic() > deadline:
                tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-PROXY_LOG_TAIL:]
                pytest.fail("the LiteLLM proxy did not start:\n" + "\n".join(tail))
            time.sleep(1)
        yield base_url, master_key, cost_log
    finally:
        _stop(proc)

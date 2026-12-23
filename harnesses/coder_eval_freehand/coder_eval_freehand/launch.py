"""The argv one Freehand turn runs as, its env, and the ``config.json`` that it reads.

The builder does no I/O: the runner uploads ``config.json`` from `config_files` into the replicate's
own ``FREEHAND_HOME`` (ADR 0025#freehand-home-per-replicate), writes the prompt on stdin, and follows
each session journal under that home (ADR 0025#freehand-usage-from-journal). The key
reaches Freehand from the exec env, under the variable that ``--api-key-env`` names: from the runner
on the direct route, and from the settings on the launch env on the Bedrock and the LiteLLM routes
(ADR 0025#freehand-key-by-provider). On the direct route the OpenAI provider calls the endpoint that
`FreehandSettings` names, when it names one (ADR 0025#freehand-openai-endpoint-setting).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from coder_eval.spi import (
    ApiRoute,
    BedrockRoute,
    CliLaunch,
    FollowedFile,
    HarnessSettings,
    LaunchSpec,
    LiteLLMRoute,
    to_bedrock_inference_profile,
)
from coder_eval_freehand.config import FreehandAgentConfig
from coder_eval_freehand.contract import (
    BEARER_VAR,
    BEDROCK_BASE_URL,
    BEDROCK_KEY_VAR,
    CONFIG_JSON,
    EXECUTABLE,
    GATEWAY_KEY_VAR,
    HOME_SUBPATH,
    HOME_VAR,
    JOURNAL_GLOB,
    JOURNAL_STREAM,
    PROVIDERS,
    ZDOTDIR_VAR,
)
from coder_eval_freehand.settings import FreehandSettings


SKILLS_SCRIPT = (
    'dest=$1; shift; mkdir -p "$dest" || exit; '
    + 'put() { s=${1%/}; n=${s##*/}; rm -rf "$dest/$n" && mkdir "$dest/$n" && cp -RP "$s/." "$dest/$n"; }; '
    + 'while [ "$1" != -- ]; do if [ -f "$1/SKILL.md" ]; then put "$1" || exit; else for d in "$1"/*/; do '
    + 'if [ -f "${d}SKILL.md" ]; then put "$d" || exit; fi; done; fi; shift; done; shift; exec "$@"'
)
"""The ``/bin/sh -c`` script that copies each skill folder of each root into its first argument, then
starts the command after ``--`` in its place (ADR 0025#freehand-skills-copied). A root that holds a
``SKILL.md`` is one skill folder. A copy replaces an earlier one of its name; a link inside a skill
stays a link. A copy that fails stops the script with a non-zero exit, and the command does not run.
Its arguments are the destination, the roots, ``--`` and the command; no path is part
of the text."""


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where one turn's model calls go: the ``--api-base`` value (``None`` for Freehand's default), the
    variable that ``--api-key-env`` names, and the key the launch env sets (``None`` on the direct route,
    whose key the runner passes)."""

    base_url: str | None
    key_variable: str
    key: str | None


def build_launch(spec: LaunchSpec, *, home_id: str) -> CliLaunch:
    """One turn's process: the argv, the env, the prompt on stdin, the uploaded ``config.json`` and the
    followed session journals.

    With a login-shell folder, ``HOME`` and ``ZDOTDIR`` point at it: Freehand runs each ``bash`` call in
    a login shell, which resets PATH, and that folder's profiles restore the real HOME and the mocks.
    ``FREEHAND_HOME`` stays under the agent HOME.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME.
    """
    config = spec.config_as(FreehandAgentConfig)
    freehand_home = spec.under_home(f"{HOME_SUBPATH}/{home_id}")
    found = endpoint(spec, config)
    env = {"FREEHAND_HOME": freehand_home, BEARER_VAR: ""}
    if spec.login_shell_home is not None:
        env |= {HOME_VAR: spec.login_shell_home, ZDOTDIR_VAR: spec.login_shell_home}
    if found.key is not None:
        env[found.key_variable] = found.key
    return CliLaunch(
        argv=argv(spec, config, found, freehand_home),
        env=env,
        stdin=spec.prompt.encode(),
        config_files=((f"{freehand_home}/config.json", json.dumps(CONFIG_JSON).encode()),),
        follow=(FollowedFile(JOURNAL_STREAM, f"{freehand_home}/{JOURNAL_GLOB}"),),
    )


def argv(spec: LaunchSpec, config: FreehandAgentConfig, found: Endpoint, freehand_home: str) -> tuple[str, ...]:
    """`freehand_argv`, inside the skills wrapper when the run offers a skill root."""
    command = freehand_argv(spec, config, found)
    if not spec.skill_roots:
        return command
    return (
        "/bin/sh",
        "-c",
        SKILLS_SCRIPT,
        "freehand-skills",
        f"{freehand_home}/skills",
        *spec.skill_roots,
        "--",
        *command,
    )


def freehand_argv(spec: LaunchSpec, config: FreehandAgentConfig, found: Endpoint) -> tuple[str, ...]:
    """``freehand -p - --json --provider=…``; each value from the task or the stream is one ``--name=value``
    element (ADR 0025#freehand-print-json-transport). The provider flags go on a resumed turn too, where
    Freehand ignores them and writes one stderr line about it."""
    built = [EXECUTABLE, "-p", "-", "--json", f"--provider={PROVIDERS[config.provider].flag}"]
    if model := model_id(config.model, spec.route):
        built.append(f"--model={model}")
    if found.base_url is not None:
        built.append(f"--api-base={found.base_url}")
    built.append(f"--api-key-env={found.key_variable}")
    if spec.session:
        built.append(f"--resume={spec.session}")
    return tuple(built)


def endpoint(spec: LaunchSpec, config: FreehandAgentConfig) -> Endpoint:
    """The endpoint of the spec's route: the proxy under ``LITELLM_BASE_URL``, the regional Bedrock
    Anthropic endpoint, or on the direct route the provider's key variable, and the endpoint that
    `openai_base_url` gives."""
    route = spec.route
    settings = spec.settings
    provider = PROVIDERS[config.provider]
    if isinstance(route, LiteLLMRoute):
        base_url = f"{(settings.litellm_base_url or '').rstrip('/')}{provider.gateway_path}"
        return Endpoint(base_url, GATEWAY_KEY_VAR, settings.litellm_auth_token or "")
    if isinstance(route, BedrockRoute):
        return Endpoint(
            BEDROCK_BASE_URL.format(region=route.region), BEDROCK_KEY_VAR, settings.aws_bearer_token_bedrock or ""
        )
    return Endpoint(openai_base_url(config, spec.harness_settings), provider.key_variable, None)


def openai_base_url(config: FreehandAgentConfig, harness_settings: HarnessSettings | None) -> str | None:
    """The endpoint of the OpenAI provider on the direct route, or ``None`` for Freehand's own default
    (ADR 0025#freehand-openai-endpoint-setting)."""
    if config.provider != "openai":
        return None
    return FreehandSettings.of(harness_settings).freehand_openai_base_url


def model_id(model: str | None, route: ApiRoute | None) -> str | None:
    """The id Freehand sends: ``model``, else the model of a Bedrock or a LiteLLM route; ``None`` when
    neither is set. On Bedrock the id becomes the region's inference profile; a qualified id stays."""
    chosen = model or (route.model if isinstance(route, BedrockRoute | LiteLLMRoute) else None)
    if isinstance(route, BedrockRoute):
        return to_bedrock_inference_profile(chosen, route.region) or chosen
    return chosen

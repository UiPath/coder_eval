"""The argv one grok turn runs as, and the ``config.toml`` and prompt file that it reads.

The builder does no I/O: the runner uploads the two files from `config_files` into the replicate's
own ``GROK_HOME`` (ADR 0024#grok-home-per-replicate). The key reaches grok from the exec env:
``GROK_API_KEY`` from the runner on the direct route, and on the Bedrock and the LiteLLM routes the
key from the settings on the launch env (ADR 0024#grok-key-in-exec-env). Every string in
``config.toml`` goes through `toml_string`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from coder_eval.spi import (
    BEDROCK_REGION_PREFIXES,
    ApiRoute,
    BedrockRoute,
    CliLaunch,
    LaunchSpec,
    LiteLLMRoute,
    PermissionMode,
    to_bedrock_inference_profile,
    toml_string,
)
from coder_eval_grok.config import GrokAgentConfig
from coder_eval_grok.contract import (
    BEDROCK_BASE_URL,
    BEDROCK_KEY_VAR,
    CREDENTIAL,
    EDIT_CLASS,
    EXECUTABLE,
    GATEWAY_KEY_VAR,
    GATEWAY_PATH,
    HOME_SUBPATH,
    TOOL_NAMES,
    XAI_PREFIX,
)
from coder_eval_grok.settings import GrokSettings


FIXED_CONFIG = """[cli]
auto_update = false

[features]
telemetry = false
turn_summary = false
session_recap = false
title_refresh = false
image_gen = false
video_gen = false
backend_tools = false
remote_fetch = false
managed_config = false
campaigns = false
feedback = false
voice_mode = false

[compat.claude]
agents = false
hooks = false
mcps = false
rules = false
skills = false

[compat.cursor]
agents = false
hooks = false
mcps = false
rules = false
skills = false

[compat.codex]
hooks = false
skills = false
"""
"""The part of ``config.toml`` that no run changes: no update, no xAI backend tool or telemetry,
and no agent, hook, MCP server, rule or skill read from another CLI's folders."""


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where one turn's model calls go: the base URL, the variable grok reads its key from, the key the
    launch env sets (``None`` on the direct route, whose key the runner passes), and the wire API."""

    base_url: str
    key_variable: str
    key: str | None
    api_backend: str


def mint_home_id() -> str:
    """A new name for the ``GROK_HOME`` folder of one harness instance."""
    return uuid.uuid4().hex


def build_launch(spec: LaunchSpec, *, home_id: str) -> CliLaunch:
    """One turn's process: the argv, the env, and the uploaded ``config.toml`` and prompt file.

    Raises:
        TypeError: the plan resolved another kind's config.
        ValueError: the build recorded no agent HOME, or `CostTag.header` refused the cost tag.
    """
    config = spec.config_as(GrokAgentConfig)
    grok_home = spec.under_home(f"{HOME_SUBPATH}/{home_id}")
    prompt_file = f"{grok_home}/prompt.md"
    env = {"GROK_HOME": grok_home, "GROK_DISABLE_AUTOUPDATER": "1", "GROK_MEMORY": "0"}
    found = endpoint(spec)
    if found.key is not None:
        env[found.key_variable] = found.key
    return CliLaunch(
        argv=argv(spec, config, prompt_file),
        env=env,
        config_files=(
            (f"{grok_home}/config.toml", config_toml(spec, config).encode()),
            (prompt_file, spec.prompt.encode()),
        ),
    )


def argv(spec: LaunchSpec, config: GrokAgentConfig, prompt_file: str) -> tuple[str, ...]:
    """``grok --prompt-file … --output-format streaming-json …``; each value is its own element.

    A value from the task or the stream (the model, the system prompt, the session) is attached
    as ``--name=value``: grok's parser reads a separate value that starts with '-' as a flag and
    exits 2.
    """
    built = [EXECUTABLE, "--prompt-file", prompt_file, "--verbatim", "--output-format", "streaming-json"]
    built += ["--cwd", spec.workspace_cwd, "--trust"]
    if model := model_id(spec, config):
        built.append(f"--model={model}")
    if config.effort:
        built += ["--reasoning-effort", config.effort]
    if config.system_prompt:
        built.append(f"--rules={config.system_prompt}")
    built += tool_flags(config)
    built += ["--permission-mode", "plan"] if config.permission_mode is PermissionMode.PLAN else ["--always-approve"]
    if spec.session:
        built.append(f"--resume={spec.session}")
    return tuple(built)


def endpoint(spec: LaunchSpec) -> Endpoint:
    """The endpoint of the spec's route: the proxy's Chat Completions under ``LITELLM_BASE_URL``, the
    regional Bedrock Responses API, or on the direct route the Chat Completions endpoint that
    ``GROK_BASE_URL`` names."""
    route = spec.route
    settings = spec.settings
    if isinstance(route, LiteLLMRoute):
        base_url = f"{(settings.litellm_base_url or '').rstrip('/')}{GATEWAY_PATH}"
        return Endpoint(base_url, GATEWAY_KEY_VAR, settings.litellm_auth_token or "", "chat_completions")
    if isinstance(route, BedrockRoute):
        base_url = BEDROCK_BASE_URL.format(region=route.region)
        return Endpoint(base_url, BEDROCK_KEY_VAR, settings.aws_bearer_token_bedrock or "", "responses")
    return Endpoint(GrokSettings.of(spec.harness_settings).grok_base_url, CREDENTIAL, None, "chat_completions")


def model_id(spec: LaunchSpec, config: GrokAgentConfig) -> str | None:
    """The id grok sends on the spec's route (`qualified_model`), or ``None`` when no model is set."""
    return qualified_model(config.model, spec.route)


def qualified_model(model: str | None, route: ApiRoute | None) -> str | None:
    """The id grok sends: ``model``, else on the LiteLLM route the route's model (``LITELLM_MODEL``);
    ``None`` when neither is set.

    On Bedrock the id gets the ``xai.`` qualifier, then the region's inference profile; an id with
    either prefix is not qualified again. On any other route it goes as written.
    """
    model = model or (route.model if isinstance(route, LiteLLMRoute) else None)
    if not model or not isinstance(route, BedrockRoute):
        return model
    qualified = model if model.startswith((XAI_PREFIX, *BEDROCK_REGION_PREFIXES)) else f"{XAI_PREFIX}{model}"
    return to_bedrock_inference_profile(qualified, route.region) or qualified


def config_toml(spec: LaunchSpec, config: GrokAgentConfig) -> str:
    """The ``config.toml`` of one turn: `FIXED_CONFIG`, the model entry and the skills folders.

    With no model there is no ``[models]`` table and no entry: `plan` refuses such a config (off the
    LiteLLM backend the preflight, on it the route check of an unset ``LITELLM_MODEL``), so only a
    launch that no run makes has none. A cost tag goes into the entry's ``extra_headers``, which grok
    sends with each model call.

    Raises:
        ValueError: `CostTag.header` refused the cost tag.
    """
    sections = [FIXED_CONFIG]
    if model := model_id(spec, config):
        found = endpoint(spec)
        entry = [f"model = {toml_string(model)}", f"base_url = {toml_string(found.base_url)}"]
        entry += [f"env_key = {toml_string(found.key_variable)}", f"api_backend = {toml_string(found.api_backend)}"]
        if isinstance(spec.route, BedrockRoute):
            entry.append('reasoning_summary = "none"')
        if spec.cost_tag is not None:
            header, value = spec.cost_tag.header()
            entry.append(f"extra_headers = {{ {toml_string(header)} = {toml_string(value)} }}")
        if config.effort:
            tier = toml_string(config.effort)
            entry += ["supports_reasoning_effort = true", f"reasoning_efforts = [{{ value = {tier}, label = {tier} }}]"]
        sections.append(f"[models]\ndefault = {toml_string(model)}\n")
        sections.append(f"[model.{toml_string(model)}]\n" + "\n".join(entry) + "\n")
    if spec.skill_roots:
        sections.append(f"[skills]\npaths = [{', '.join(toml_string(root) for root in spec.skill_roots)}]\n")
    return "\n".join(sections)


def tool_sets(config: GrokAgentConfig) -> tuple[frozenset[str] | None, frozenset[str]]:
    """``(allowlist less the denied names, or None when no allowlist is set; the denied names)``, native.

    An empty allowlist is an allowlist, not "no allowlist": ``--tools ""`` grants every tool, so
    preflight refuses an allowlist that leaves no native tool.
    """
    denied = TOOL_NAMES.native(config.denied_tools)
    if config.allowed_tools is None:
        return None, denied
    return TOOL_NAMES.native(config.allowed_tools) - denied, denied


def tool_flags(config: GrokAgentConfig) -> list[str]:
    """The allowlist, the denied tools and grok's class deny rules (ADR 0024#grok-deny-by-class)."""
    allowed, denied = tool_sets(config)
    flags: list[str] = []
    if allowed is not None:
        flags += ["--tools", ",".join(sorted(allowed))]
    if denied:
        flags += ["--disallowed-tools", ",".join(sorted(denied))]
    if "Bash" in config.denied_tools:
        flags += ["--deny", "Bash"]
    if set(config.denied_tools) >= EDIT_CLASS:
        flags += ["--deny", "Edit"]
    return flags

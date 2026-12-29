"""Where each of a task's three kinds of LLM call goes, whether its backend is complete, and
whether the judge takes its temperature and the simulator its effort.

A route is checked only for a call the task actually makes: the agent's, unless the kind is
``none``; the judge's, when a judge criterion exists; the simulator's, when a model plays the
simulated user (a scripted user has none).
Credentials never travel on a route — each consumer reads the settings itself.
"""

from __future__ import annotations

import re

from coder_eval.grading.judge import judge_model
from coder_eval.kernel.base_url import url_shape_problem
from coder_eval.kernel.llm.transport import takes_a_temperature, takes_a_thinking_budget
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.schema.inputs.criteria.judges import LLMJudgeCriterion
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.judge_defaults import DEFAULT_JUDGE_MODEL
from coder_eval.schema.inputs.routing import (
    AWS_REGION_PATTERN,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    to_bedrock_inference_profile,
)
from coder_eval.schema.inputs.task import ApiRouteContext, TaskDefinition
from coder_eval.schema.records.plan import Routes, TaskPlan
from coder_eval.schema.settings import Settings


class RouteError(TaskResolutionError):
    """A backend a task needs is not configured, or is configured incompletely."""


def _bedrock_model_pair(model: str | None, small_model: str | None, region: str) -> tuple[str | None, str | None]:
    """``(model, small_model)`` as Bedrock inference-profile ids, defaulting the small model.

    Every ``BedrockRoute`` construction goes through here, so the qualification cannot drift
    between them. Defaulting the small model is load-bearing: leaving it unset made every
    ``WebFetch`` fail.
    """
    resolved_small = small_model or model
    return to_bedrock_inference_profile(model, region), to_bedrock_inference_profile(resolved_small, region)


def _aws_region(region: str) -> str:
    """``region``, once it is an AWS region: the judge's Bedrock host is built from it.

    Raises:
        RouteError: it is not; the message names ``AWS_REGION``.
    """
    if not re.fullmatch(AWS_REGION_PATTERN, region):
        raise RouteError(f"AWS_REGION must be an AWS region such as eu-north-1, got {region!r}")
    return region


def validate_bedrock_settings(settings: Settings) -> None:
    """Require every Bedrock setting a route needs, and an ``AWS_REGION`` that is an AWS region.

    Raises:
        RouteError: one or more are missing, or the region is not a region; the message names them.
    """
    missing = [
        name
        for name, value in (
            ("AWS_BEARER_TOKEN_BEDROCK", settings.aws_bearer_token_bedrock),
            ("AWS_REGION", settings.aws_region),
            # Without it an invocation that overrides nothing sends model=None and Bedrock
            # answers with an opaque 400.
            ("BEDROCK_MODEL", settings.bedrock_model),
        )
        if not value
    ]
    if missing:
        raise RouteError(
            f"Bedrock routing is enabled but missing required settings: {', '.join(missing)}."
            + " Please set them in your .env file."
        )
    _aws_region(settings.aws_region or "")


def validate_litellm_settings(settings: Settings) -> None:
    """Require every LiteLLM setting a route needs, and a well-formed base URL.

    Raises:
        RouteError: one or more are missing, or the base URL is not an http(s) URL with a host and
            a valid port; the message does not repeat the URL.
    """
    missing = [
        name
        for name, value in (
            ("LITELLM_BASE_URL", settings.litellm_base_url),
            ("LITELLM_AUTH_TOKEN", settings.litellm_auth_token),
            ("LITELLM_MODEL", settings.litellm_model),
        )
        if not value
    ]
    if missing:
        raise RouteError(
            f"LiteLLM-endpoint routing is enabled but missing required settings: {', '.join(missing)}."
            + " Please set them in your .env file."
        )
    if (problem := url_shape_problem(settings.litellm_base_url or "", variable="LITELLM_BASE_URL")) is not None:
        raise RouteError(f"{problem}. Set it to e.g. http://localhost:4000 in your .env file.")


def resolve_route(settings: Settings) -> ApiRoute:
    """The agent's route, fully determined by the settings.

    The API key must not reach the plan's digest.

    Raises:
        RouteError: the configured backend is incomplete.
    """
    match settings.api_backend:
        case ApiBackend.BEDROCK:
            validate_bedrock_settings(settings)
            region = settings.aws_region or ""
            model, small_model = _bedrock_model_pair(settings.bedrock_model, settings.bedrock_small_model, region)
            return BedrockRoute(region=region, model=model, small_model=small_model)
        case ApiBackend.DIRECT:
            return DirectRoute()
        case ApiBackend.LITELLM:
            validate_litellm_settings(settings)
            # No inference-profile qualification: the id passes to the gateway verbatim.
            return LiteLLMRoute(
                model=settings.litellm_model, small_model=settings.litellm_small_model or settings.litellm_model
            )


def _bedrock_configured(settings: Settings) -> bool:
    """Whether the Bedrock bearer token and the region are both set."""
    return bool(settings.aws_bearer_token_bedrock and settings.aws_region)


def _resolve_backend_route(settings: Settings, backend: ApiBackend, api_route: ApiRouteContext) -> ApiRoute:
    """The route for an explicitly requested backend.

    It refuses rather than falling back: an override the run cannot honour must fail loudly, not
    degrade to a backend the task author never asked for. A checker-side LiteLLM route is built
    entirely from the overrides, never from the settings, so there is no default gateway model.

    Raises:
        RouteError: the requested backend is not configured, or LiteLLM has no model.
    """
    match backend:
        case ApiBackend.BEDROCK:
            if not _bedrock_configured(settings):
                raise RouteError(
                    "checker_context route 'bedrock' requires AWS_BEARER_TOKEN_BEDROCK and AWS_REGION to be set",
                    path="checker_context.api_route.route",
                )
            region = _aws_region(settings.aws_region or "")
            model_id = api_route.model or settings.bedrock_model or DEFAULT_JUDGE_MODEL
            model, small_model = _bedrock_model_pair(model_id, settings.bedrock_small_model, region)
            return BedrockRoute(region=region, model=model, small_model=small_model)
        case ApiBackend.DIRECT:
            if not settings.anthropic_api_key:
                raise RouteError(
                    "checker_context route 'direct' requires ANTHROPIC_API_KEY to be set",
                    path="checker_context.api_route.route",
                )
            return DirectRoute(model=api_route.model)
        case ApiBackend.LITELLM:
            if not api_route.model:
                raise RouteError(
                    "checker_context route 'litellm' requires an explicit `checker_context.api_route.model`"
                    + " — there is no default open-weight/gateway model to fall back to",
                    path="checker_context.api_route.model",
                )
            return LiteLLMRoute(model=api_route.model, params=api_route.params, env_params=api_route.env_params)


def resolve_evaluation_route(
    settings: Settings, backend_route: ApiRoute, model_override: str | None = None
) -> ApiRoute:
    """The route of a judge or the simulator, resolved from the evaluation base route.

    A Bedrock or Direct base route is reused with ``model_override`` applied, but a LiteLLM one is
    not: evaluation pins to a constant Claude backend instead — Bedrock when its credentials are
    present, else Direct. A backend that a task's ``checker_context.api_route.route`` names is
    resolved by `route_for_task`, not here.

    Raises:
        RouteError: the Bedrock region is not an AWS region.
    """
    if isinstance(backend_route, DirectRoute):
        return DirectRoute(model=model_override)
    if isinstance(backend_route, BedrockRoute):
        if model_override:
            # A Bedrock id must be region-qualified; reusing the agent's route verbatim would
            # ship a bare alias straight to the API.
            qualified_model, _ = _bedrock_model_pair(model_override, None, backend_route.region)
            return backend_route.model_copy(update={"model": qualified_model})
        return backend_route.model_copy(update={"model": model_override})
    if _bedrock_configured(settings):
        region = _aws_region(settings.aws_region or "")
        model, small_model = _bedrock_model_pair(model_override, None, region) if model_override else (None, None)
        return BedrockRoute(region=region, model=model, small_model=small_model)
    return DirectRoute(model=model_override)


def _evaluation_backend_route(settings: Settings, agent_route: ApiRoute | None) -> ApiRoute:
    """The backend route the judge and the simulator resolve from: ``evaluation_backend``'s when it is set,
    else the agent's backend route (ADR 0031#evaluation-backend-set-apart).

    Raises:
        RouteError: that backend is not configured; for ``evaluation_backend`` the message names it.
    """
    backend = settings.evaluation_backend
    if backend is None:
        return agent_route if agent_route is not None else resolve_route(settings)
    try:
        return resolve_route(settings.model_copy(update={"api_backend": backend}))
    except RouteError as error:
        raise RouteError(f"EVALUATION_BACKEND={backend.value}: {error}") from error


def route_for_task(task: TaskDefinition, settings: Settings, *, honours_route: bool) -> Routes:
    """The three routes one resolved task needs, each ``None`` when coder-eval routes no such call.

    The agent route is ``None`` when the harness reads no route (``honours_route`` is its contract's).
    The judge and simulator routes resolve from ``EVALUATION_BACKEND`` when it is set, else from the
    agent's backend; a task's ``checker_context.api_route.route`` still names its judge's,
    and ``api_route.model`` still applies to it. A backend is resolved only when a call reads it.

    Raises:
        RouteError: a backend the task uses is not configured.
    """
    needs_judge = task.has_enabled_judge
    simulating = task.simulated and task.simulation is not None and not task.simulation.scripted

    if not (needs_judge or simulating or honours_route):
        return Routes()

    agent_route = resolve_route(settings) if honours_route else None
    api_route = task.checker_context.api_route if task.checker_context is not None else None
    named = api_route.route if api_route is not None else None
    reads_base = simulating or (needs_judge and named is None)
    evaluation_base = _evaluation_backend_route(settings, agent_route) if reads_base else None

    judge_route = None
    if needs_judge:
        if named is not None and api_route is not None:
            judge_route = _resolve_backend_route(settings, named, api_route)
        elif evaluation_base is not None:
            judge_route = resolve_evaluation_route(settings, evaluation_base, api_route.model if api_route else None)

    simulator_route = None
    if simulating and evaluation_base is not None:
        simulator_route = resolve_evaluation_route(settings, evaluation_base)
    return Routes(agent=agent_route, judge=judge_route, simulator=simulator_route)


def validate_simulator_effort(task: TaskDefinition) -> None:
    """Refuse a ``simulation.effort`` whose model takes a fixed thinking budget
    (ADR 0015#simulator-effort-adaptive-only). The provider refuses the call of some of these models.

    Raises:
        TaskResolutionError: the enabled simulation sets ``effort`` for such a model.
    """
    simulation = task.simulation
    if simulation is None or not simulation.enabled or simulation.scripted or simulation.effort is None:
        return
    if takes_a_thinking_budget(simulation.model):
        raise TaskResolutionError(
            f"simulation.effort needs a model that takes only adaptive thinking, and {simulation.model!r} has a "
            + "fixed thinking budget. Remove effort, or set simulation.model to a newer Claude model",
            path="simulation.effort",
        )


def validate_judge_temperature(task: TaskDefinition, *, route: ApiRoute | None) -> None:
    """Refuse an enabled ``llm_judge`` temperature that its judge would not send
    (ADR 0031#adaptive-only-judge-no-temperature).

    The Messages API judge sends no temperature to a model that takes only adaptive thinking, so a
    value other than the default 0.0 would be dropped. A LiteLLM judge sends it, so ``route`` of
    that kind is not checked.

    Raises:
        TaskResolutionError: the first such criterion; its ``path`` names its ``temperature``.
    """
    if isinstance(route, LiteLLMRoute):
        return
    for index, criterion in enumerate(task.success_criteria):
        if not isinstance(criterion, LLMJudgeCriterion) or not criterion.enabled or criterion.temperature == 0.0:
            continue
        model = judge_model(criterion, route)
        if not takes_a_temperature(model):
            path = f"success_criteria[{index}].temperature"
            raise TaskResolutionError(
                f"{path} {criterion.temperature} cannot reach the judge: {model!r} takes only adaptive thinking "
                + "and refuses a temperature. Remove temperature, or judge on a model that takes one",
                path=path,
            )


def direct_evaluation_calls(entry: TaskPlan) -> tuple[str, ...]:
    """The evaluation calls of ``entry`` that `transport_for` sends to the Anthropic API with this
    host's ``ANTHROPIC_API_KEY``: ``"judge"`` for an enabled ``llm_judge`` on a direct judge route,
    ``"simulator"`` for a direct simulator route. An ``agent_judge`` runs on its CLI's own login."""
    if entry.task is None:
        return ()
    llm_judged = any(isinstance(c, LLMJudgeCriterion) and c.enabled for c in entry.task.success_criteria)
    routes = entry.routes
    return tuple(
        name
        for name, route in (("judge", routes.judge if llm_judged else None), ("simulator", routes.simulator))
        if isinstance(route, DirectRoute)
    )

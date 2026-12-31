"""Which route each of a task's three calls takes, and which backends must be complete."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from coder_eval.resolve.checks import validate_resolved_task
from coder_eval.resolve.contract import TaskResolutionError
from coder_eval.resolve.plan import harness_class_of
from coder_eval.resolve.routes import (
    RouteError,
    direct_evaluation_calls,
    resolve_evaluation_route,
    resolve_route,
    route_for_task,
    validate_bedrock_settings,
    validate_litellm_settings,
    validate_simulator_effort,
)
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute, to_bedrock_inference_profile
from coder_eval.schema.inputs.simulation import DEFAULT_SIMULATOR_MODEL, SimulationConfig
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import Routes
from coder_eval.schema.settings import Settings
from tests import factories


def _bedrock(**kwargs: object) -> Settings:
    base = {
        "api_backend": ApiBackend.BEDROCK,
        "aws_bearer_token_bedrock": "tok",
        "aws_region": "eu-north-1",
        "bedrock_model": "claude-sonnet-4-6",
    }
    return Settings(**(base | kwargs))  # type: ignore[arg-type]


def _litellm(**kwargs: object) -> Settings:
    base = {
        "api_backend": ApiBackend.LITELLM,
        "litellm_base_url": "http://localhost:4000",
        "litellm_auth_token": "tok",
        "litellm_model": "gw/model",
    }
    return Settings(**(base | kwargs))  # type: ignore[arg-type]


def _task(kind: str = "claude-code", **kwargs: object) -> TaskDefinition:
    prompt = None if kind == "none" else "do it"
    return factories.task(**{"initial_prompt": prompt, "agent": parse_agent_config(type=kind)} | kwargs)


_JUDGE = {"type": "llm_judge", "description": "j", "prompt": "Is it good?"}
_OWN_DIRECT_JUDGE = {"api_route": {"route": "direct"}}


class TestResolveRoute:
    def test_a_judge_reusing_a_direct_agent_route_carries_its_model(self) -> None:
        settings = Settings(anthropic_api_key="k")
        agent = resolve_route(settings)
        judge = resolve_evaluation_route(settings, agent, "claude-haiku-4-5-20251001")
        assert isinstance(agent, DirectRoute)
        assert judge == DirectRoute(model="claude-haiku-4-5-20251001")

    def test_a_direct_route_is_the_same_with_and_without_a_key(self) -> None:
        """The key must not reach the plan's digest: the host that calls the judge reads it."""
        for settings in (Settings(anthropic_api_key="k"), Settings(anthropic_api_key=None)):
            agent = resolve_route(settings)
            assert agent == DirectRoute()
            assert resolve_evaluation_route(settings, agent) == DirectRoute()

    def test_bedrock_qualifies_the_model_for_its_region(self) -> None:
        route = resolve_route(_bedrock())
        assert isinstance(route, BedrockRoute)
        assert route.region == "eu-north-1"
        assert route.model == "eu.anthropic.claude-sonnet-4-6"

    def test_bedrock_defaults_the_small_model_to_the_main_one(self) -> None:
        """Leaving it unset made every WebFetch fail, so the fallback is load-bearing."""
        route = resolve_route(_bedrock())
        assert isinstance(route, BedrockRoute)
        assert route.small_model == route.model

    def test_bedrock_keeps_an_explicit_small_model(self) -> None:
        route = resolve_route(_bedrock(bedrock_small_model="claude-haiku-4-5-20251001"))
        assert isinstance(route, BedrockRoute)
        assert route.small_model == "eu.anthropic.claude-haiku-4-5-20251001-v1:0"

    @pytest.mark.parametrize(
        ("missing", "name"),
        [
            ("aws_bearer_token_bedrock", "AWS_BEARER_TOKEN_BEDROCK"),
            ("aws_region", "AWS_REGION"),
            ("bedrock_model", "BEDROCK_MODEL"),
        ],
    )
    def test_an_incomplete_bedrock_is_refused_naming_the_variable(self, missing: str, name: str) -> None:
        with pytest.raises(RouteError, match=name):
            resolve_route(_bedrock(**{missing: None}))

    def test_the_bedrock_error_names_the_variable_not_its_value(self) -> None:
        """A route error must never print a credential."""
        with pytest.raises(RouteError) as exc:
            resolve_route(_bedrock(aws_region=None, aws_bearer_token_bedrock="super-secret-token"))  # noqa: S106 — the point of the test
        assert "super-secret-token" not in str(exc.value)

    def test_a_bedrock_agent_route_on_a_hostile_region_is_refused_naming_the_variable(self) -> None:
        with pytest.raises(RouteError, match="AWS_REGION must be an AWS region"):
            resolve_route(_bedrock(aws_region="us-east-1.amazonaws.com@evil.example/"))

    def test_litellm_passes_the_model_through_verbatim(self) -> None:
        route = resolve_route(_litellm())
        assert isinstance(route, LiteLLMRoute)
        assert route.model == "gw/model"
        assert route.small_model == "gw/model"

    @pytest.mark.parametrize(
        ("missing", "name"),
        [
            ("litellm_base_url", "LITELLM_BASE_URL"),
            ("litellm_auth_token", "LITELLM_AUTH_TOKEN"),
            ("litellm_model", "LITELLM_MODEL"),
        ],
    )
    def test_an_incomplete_litellm_is_refused_naming_the_variable(self, missing: str, name: str) -> None:
        with pytest.raises(RouteError, match=name):
            resolve_route(_litellm(**{missing: None}))

    def test_a_malformed_base_url_is_refused(self) -> None:
        with pytest.raises(RouteError, match=r"must be an http\(s\) URL with a host"):
            resolve_route(_litellm(litellm_base_url="not-a-url"))

    @pytest.mark.parametrize("base", ["http://localhost:abc", "http://localhost:99999"])
    def test_a_base_url_with_a_bad_port_is_refused_without_repeating_it(self, base: str) -> None:
        with pytest.raises(RouteError, match="malformed host or port") as error:
            resolve_route(_litellm(litellm_base_url=base))
        assert base.removeprefix("http://") not in str(error.value)

    def test_direct_skips_the_bedrock_validation(self) -> None:
        resolve_route(Settings(api_backend=ApiBackend.DIRECT))


class TestValidateSettings:
    def test_a_complete_bedrock_passes(self) -> None:
        validate_bedrock_settings(_bedrock())

    def test_a_complete_litellm_passes(self) -> None:
        validate_litellm_settings(_litellm())

    def test_an_aws_region_that_is_not_a_region_is_refused_naming_the_variable(self) -> None:
        with pytest.raises(RouteError, match="AWS_REGION must be an AWS region"):
            validate_bedrock_settings(_bedrock(aws_region="evil.example/"))

    def test_every_missing_bedrock_setting_is_named_at_once(self) -> None:
        with pytest.raises(RouteError) as exc:
            validate_bedrock_settings(Settings(api_backend=ApiBackend.BEDROCK))
        for name in ("AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION", "BEDROCK_MODEL"):
            assert name in str(exc.value)


def _named_judge_route(settings: Settings, **api_route: object) -> object:
    """The judge route that a task's ``checker_context.api_route`` names, through `route_for_task`."""
    task = _task("codex", success_criteria=[_JUDGE], checker_context={"api_route": api_route})
    return route_for_task(task, settings, honours_route=False).judge


class TestResolveEvaluationRoute:
    def test_a_named_backend_wins(self) -> None:
        settings = _bedrock(api_backend=ApiBackend.DIRECT, anthropic_api_key="k")
        assert isinstance(_named_judge_route(settings, route="bedrock"), BedrockRoute)

    def test_a_direct_agent_route_is_reused_with_the_model_override(self) -> None:
        route = resolve_evaluation_route(Settings(anthropic_api_key="k"), DirectRoute(), "judge-model")
        assert isinstance(route, DirectRoute)
        assert route.model == "judge-model"

    def test_a_bedrock_override_model_is_region_qualified(self) -> None:
        """Reusing the agent route verbatim would ship a bare alias to the Bedrock API."""
        agent = BedrockRoute(region="eu-north-1", model="eu.anthropic.claude-sonnet-4-6")
        route = resolve_evaluation_route(_bedrock(), agent, "claude-haiku-4-5-20251001")
        assert isinstance(route, BedrockRoute)
        assert route.model == "eu.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_a_litellm_agent_route_pins_evaluation_to_bedrock_when_it_is_configured(self) -> None:
        route = resolve_evaluation_route(_bedrock(), LiteLLMRoute(model="gw/model"))
        assert isinstance(route, BedrockRoute)

    def test_a_litellm_agent_route_pins_evaluation_to_direct_otherwise(self) -> None:
        route = resolve_evaluation_route(Settings(anthropic_api_key="k"), LiteLLMRoute(model="gw/model"))
        assert isinstance(route, DirectRoute)

    def test_a_litellm_override_without_a_model_is_refused(self) -> None:
        with pytest.raises(RouteError, match="requires an explicit"):
            _named_judge_route(Settings(), route="litellm")

    def test_a_litellm_override_carries_its_params_verbatim(self) -> None:
        route = _named_judge_route(
            Settings(),
            route="litellm",
            model="gw/m",
            params={"api_base": "https://gw/v1"},
            env_params={"api_key": "MY_TOKEN"},
        )
        assert isinstance(route, LiteLLMRoute)
        assert route.params == {"api_base": "https://gw/v1"}
        assert route.env_params == {"api_key": "MY_TOKEN"}

    def test_a_direct_override_without_a_key_is_refused(self) -> None:
        with pytest.raises(RouteError, match="requires ANTHROPIC_API_KEY"):
            _named_judge_route(Settings(), route="direct")

    def test_a_bedrock_judge_on_a_hostile_region_is_refused(self) -> None:
        """Both paths that build a judge route from the settings check the region."""
        hostile = _bedrock(api_backend=ApiBackend.DIRECT, aws_region="evil.example/")
        with pytest.raises(RouteError, match="AWS_REGION must be an AWS region"):
            _named_judge_route(hostile, route="bedrock")
        with pytest.raises(RouteError, match="AWS_REGION must be an AWS region"):
            resolve_evaluation_route(hostile, LiteLLMRoute(model="gw/m"))

    def test_a_bedrock_override_without_credentials_is_refused(self) -> None:
        with pytest.raises(RouteError, match="requires AWS_BEARER_TOKEN_BEDROCK"):
            _named_judge_route(Settings(), route="bedrock")


class TestRouteForTask:
    def test_a_plain_task_gets_an_agent_route_only(self) -> None:
        routes = route_for_task(_task(), Settings(anthropic_api_key="k"), honours_route=True)
        assert routes.agent is not None
        assert routes.judge is None
        assert routes.simulator is None

    def test_a_none_task_gets_no_agent_route(self) -> None:
        routes = route_for_task(_task("none"), Settings(anthropic_api_key="k"), honours_route=False)
        assert routes.agent is None

    def test_a_judge_criterion_resolves_the_judge_route(self) -> None:
        routes = route_for_task(_task(success_criteria=[_JUDGE]), Settings(anthropic_api_key="k"), honours_route=True)
        assert routes.judge is not None

    def test_simulation_resolves_the_simulator_route(self) -> None:
        task = _task(simulation=SimulationConfig(enabled=True, persona="u", goal="g"), initial_prompt=None)
        routes = route_for_task(task, Settings(anthropic_api_key="k"), honours_route=True)
        assert routes.simulator is not None

    def test_a_scripted_task_resolves_no_simulator_route(self) -> None:
        task = _task(simulation=SimulationConfig(enabled=True, turns=["a", "b"]), initial_prompt=None)
        routes = route_for_task(task, Settings(anthropic_api_key="k"), honours_route=True)
        assert routes.simulator is None
        entry = factories.task_plan(load_error=None, task=task, routes=routes)
        assert "simulator" not in direct_evaluation_calls(entry)

    def test_a_none_task_needs_no_backend_at_all(self) -> None:
        """An incomplete Bedrock does not refuse a task that makes no model call."""
        routes = route_for_task(_task("none"), Settings(api_backend=ApiBackend.BEDROCK), honours_route=False)
        assert routes.agent is None
        assert routes.judge is None

    def test_a_none_task_with_a_judge_still_needs_the_backend(self) -> None:
        task = _task("none", success_criteria=[_JUDGE])
        with pytest.raises(RouteError, match="AWS_BEARER_TOKEN_BEDROCK"):
            route_for_task(task, Settings(api_backend=ApiBackend.BEDROCK), honours_route=False)

    def test_a_harness_that_reads_no_route_needs_no_backend_at_all(self) -> None:
        """An incomplete Bedrock does not refuse a codex task with no judge and no simulation."""
        routes = route_for_task(_task("codex"), Settings(api_backend=ApiBackend.BEDROCK), honours_route=False)
        assert routes == Routes()

    def test_a_harness_that_reads_no_route_still_gets_its_judge_route(self) -> None:
        task = _task("codex", success_criteria=[_JUDGE])
        routes = route_for_task(task, _bedrock(), honours_route=False)
        assert routes.agent is None
        assert isinstance(routes.judge, BedrockRoute)

    @pytest.mark.parametrize(
        "judge",
        [
            {**_JUDGE, "enabled": False},
            {"type": "agent_judge", "description": "j", "prompt": "grade", "enabled": False},
        ],
    )
    def test_a_disabled_judge_needs_no_judge_route(self, judge: dict[str, object]) -> None:
        task = _task("none", success_criteria=[judge])
        routes = route_for_task(task, Settings(api_backend=ApiBackend.BEDROCK), honours_route=False)
        assert routes.judge is None

    def test_the_checker_context_route_selects_the_judge_backend(self) -> None:
        task = _task(
            success_criteria=[_JUDGE],
            checker_context={"api_route": {"route": "bedrock", "model": "claude-haiku-4-5-20251001"}},
        )
        routes = route_for_task(task, _bedrock(anthropic_api_key="k"), honours_route=True)
        assert isinstance(routes.judge, BedrockRoute)
        assert routes.judge.model == "eu.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_an_unconfigured_checker_context_route_is_refused(self) -> None:
        task = _task(success_criteria=[_JUDGE], checker_context={"api_route": {"route": "direct"}})
        with pytest.raises(RouteError, match="requires ANTHROPIC_API_KEY"):
            route_for_task(task, Settings(), honours_route=True)

    def test_no_route_carries_a_credential(self) -> None:
        """A route travels through a record; a token must never ride along."""
        settings = _bedrock(aws_bearer_token_bedrock="secret-token")  # noqa: S106 — the point of the test
        routes = route_for_task(_task(success_criteria=[_JUDGE]), settings, honours_route=True)
        assert "secret-token" not in routes.model_dump_json()


class TestTheSimulatorEffort:
    @staticmethod
    def _simulated(**simulation: Any) -> TaskDefinition:
        fields = {"enabled": True, "persona": "u", "goal": "g", "effort": "low", **simulation}
        return _task(simulation=SimulationConfig.model_validate(fields), initial_prompt=None)

    @pytest.mark.parametrize("model", ["claude-haiku-4-5", DEFAULT_SIMULATOR_MODEL])
    def test_a_model_with_a_fixed_thinking_budget_is_refused(self, model: str) -> None:
        with pytest.raises(TaskResolutionError, match="takes only adaptive thinking") as refused:
            validate_simulator_effort(self._simulated(model=model))
        assert refused.value.path == "simulation.effort"

    @pytest.mark.parametrize(
        "simulation",
        [
            {"model": "claude-haiku-5-5"},
            {"model": "us.anthropic.claude-sonnet-5-6"},
            {"model": "claude-haiku-4-5", "effort": None},
            {"model": "claude-haiku-4-5", "enabled": False},
        ],
        ids=["adaptive", "adaptive on Bedrock", "no effort", "disabled"],
    )
    def test_another_simulation_passes(self, simulation: dict[str, Any]) -> None:
        validate_simulator_effort(self._simulated(**simulation))

    def test_the_plan_pass_runs_the_check(self) -> None:
        task = self._simulated(model="claude-haiku-4-5")
        with pytest.raises(TaskResolutionError, match=r"simulation\.effort needs a model"):
            validate_resolved_task(
                task,
                task_dir=Path(),
                environ={},
                settings=Settings(anthropic_api_key="k"),
                harness_cls=harness_class_of(task),
                contract=factories.class_contract(task),
            )


class TestTheEvaluationBackend:
    """``EVALUATION_BACKEND`` sends the judge and the simulator apart from the agent's backend."""

    SIM = SimulationConfig(enabled=True, persona="u", goal="g")

    def _judged_dialog(self, **kwargs: object) -> TaskDefinition:
        return _task(success_criteria=[_JUDGE], simulation=self.SIM, initial_prompt=None, **kwargs)

    def test_the_agent_takes_its_backend_and_the_evaluation_calls_take_theirs(self) -> None:
        settings = _bedrock(api_backend=ApiBackend.DIRECT, evaluation_backend=ApiBackend.BEDROCK)
        routes = route_for_task(self._judged_dialog(), settings, honours_route=True)
        assert routes.agent == DirectRoute()
        for route in (routes.judge, routes.simulator):
            assert isinstance(route, BedrockRoute)
            assert route.region == "eu-north-1"
            assert route.model is None

    @pytest.mark.parametrize("backend", [ApiBackend.BEDROCK, ApiBackend.DIRECT])
    def test_the_same_backend_twice_gives_the_routes_of_an_unset_run(self, backend: ApiBackend) -> None:
        settings = _bedrock() if backend is ApiBackend.BEDROCK else Settings(anthropic_api_key="k")
        task = self._judged_dialog()
        pinned = settings.model_copy(update={"evaluation_backend": backend})
        assert route_for_task(task, pinned, honours_route=True) == route_for_task(task, settings, honours_route=True)

    def test_an_incomplete_evaluation_backend_is_refused_naming_the_setting(self) -> None:
        settings = Settings(evaluation_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        with pytest.raises(RouteError, match=r"^EVALUATION_BACKEND=bedrock: .*AWS_BEARER_TOKEN_BEDROCK"):
            route_for_task(_task(success_criteria=[_JUDGE]), settings, honours_route=True)

    @pytest.mark.parametrize(
        ("criteria", "context", "expected"),
        [
            ([], None, Routes(agent=DirectRoute())),
            ([_JUDGE], _OWN_DIRECT_JUDGE, Routes(agent=DirectRoute(), judge=DirectRoute())),
        ],
        ids=["no-evaluation-call", "judge-names-its-own-backend"],
    )
    def test_an_incomplete_evaluation_backend_does_not_refuse_a_task_that_never_reads_it(
        self, criteria: list[dict[str, object]], context: dict[str, object] | None, expected: Routes
    ) -> None:
        settings = Settings(evaluation_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        task = _task(success_criteria=criteria, checker_context=context)
        assert route_for_task(task, settings, honours_route=True) == expected

    def test_a_simulator_reads_the_evaluation_backend_when_the_judge_names_its_own(self) -> None:
        settings = Settings(evaluation_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        task = self._judged_dialog(checker_context=_OWN_DIRECT_JUDGE)
        with pytest.raises(RouteError, match=r"^EVALUATION_BACKEND=bedrock: "):
            route_for_task(task, settings, honours_route=True)

    def test_a_harness_that_reads_no_route_needs_no_agent_backend_when_the_evaluation_backend_is_set(self) -> None:
        settings = Settings(api_backend=ApiBackend.BEDROCK, evaluation_backend=ApiBackend.DIRECT, anthropic_api_key="k")
        routes = route_for_task(_task("codex", success_criteria=[_JUDGE]), settings, honours_route=False)
        assert routes.agent is None
        assert routes.judge == DirectRoute()

    def test_a_judge_that_names_its_backend_needs_no_other_backend(self) -> None:
        task = _task("codex", checker_context=_OWN_DIRECT_JUDGE, success_criteria=[_JUDGE])
        settings = Settings(api_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        assert route_for_task(task, settings, honours_route=False).judge == DirectRoute()

    def test_a_task_route_still_wins_over_the_evaluation_backend(self) -> None:
        settings = _bedrock(api_backend=ApiBackend.DIRECT, evaluation_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        routes = route_for_task(self._judged_dialog(checker_context=_OWN_DIRECT_JUDGE), settings, honours_route=True)
        assert routes.judge == DirectRoute()
        assert isinstance(routes.simulator, BedrockRoute)

    @pytest.mark.parametrize(
        ("backend", "kind"), [(ApiBackend.DIRECT, DirectRoute), (ApiBackend.BEDROCK, BedrockRoute)]
    )
    def test_a_litellm_agent_keeps_its_route_and_the_evaluation_calls_take_the_setting(
        self, backend: ApiBackend, kind: type[DirectRoute | BedrockRoute]
    ) -> None:
        bedrock = _bedrock().model_dump(include={"aws_bearer_token_bedrock", "aws_region", "bedrock_model"})
        settings = _litellm(evaluation_backend=backend, anthropic_api_key="k", **bedrock)
        routes = route_for_task(self._judged_dialog(), settings, honours_route=True)
        assert isinstance(routes.agent, LiteLLMRoute)
        for route in (routes.judge, routes.simulator):
            assert isinstance(route, kind)
            assert route.model is None

    def test_a_task_model_applies_on_the_evaluation_backend(self) -> None:
        settings = _bedrock(api_backend=ApiBackend.DIRECT, evaluation_backend=ApiBackend.BEDROCK, anthropic_api_key="k")
        model = "claude-haiku-4-5-20251001"
        task = _task(success_criteria=[_JUDGE], checker_context={"api_route": {"model": model}})
        judge = route_for_task(task, settings, honours_route=True).judge
        assert isinstance(judge, BedrockRoute)
        assert judge.model == to_bedrock_inference_profile(model, "eu-north-1")


class TestTheDirectEvaluationCalls:
    """The judge and simulator calls that `transport_for` sends with this host's ANTHROPIC_API_KEY."""

    _BEDROCK = BedrockRoute(region="eu-north-1", model="m")

    def test_a_direct_simulator_is_named(self) -> None:
        entry = factories.task_plan(load_error=None, task=_task(), routes=Routes(simulator=DirectRoute()))
        assert direct_evaluation_calls(entry) == ("simulator",)

    def test_a_direct_judge_of_an_enabled_llm_judge_is_named(self) -> None:
        entry = factories.task_plan(
            load_error=None, task=_task(success_criteria=[_JUDGE]), routes=Routes(judge=DirectRoute())
        )
        assert direct_evaluation_calls(entry) == ("judge",)

    def test_a_disabled_llm_judge_names_nothing(self) -> None:
        entry = factories.task_plan(
            load_error=None,
            task=_task(success_criteria=[{**_JUDGE, "enabled": False}]),
            routes=Routes(judge=DirectRoute()),
        )
        assert direct_evaluation_calls(entry) == ()

    def test_bedrock_routes_name_nothing(self) -> None:
        entry = factories.task_plan(
            load_error=None,
            task=_task(success_criteria=[_JUDGE]),
            routes=Routes(judge=self._BEDROCK, simulator=self._BEDROCK),
        )
        assert direct_evaluation_calls(entry) == ()

    def test_an_unresolved_entry_names_nothing(self) -> None:
        assert direct_evaluation_calls(factories.task_plan(routes=Routes(simulator=DirectRoute()))) == ()

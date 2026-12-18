"""The legacy reader over the keys and routes a 0.12.7 record carries that the current records have no field for."""

from __future__ import annotations

import copy
import json
import logging
import shutil
from pathlib import Path
from typing import Any

import pytest

from coder_eval.pipeline.legacy.reader import normalise_legacy, records_from_legacy
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import Redactor
from coder_eval.schema.inputs.routing import BedrockRoute, DirectRoute, LiteLLMRoute
from coder_eval.schema.records.common import ReplicateKey


SMOKE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "legacy"
    / "runs"
    / "2026-02-27_20-16-41"
    / "default"
    / "agentless_smoke_test"
    / "00"
)
KEY = ReplicateKey(variant_id="default", task_id="agentless_smoke_test", replicate=0)
RUN_COMMAND: dict[str, Any] = {
    "type": "run_command",
    "description": "The proof is there.",
    "weight": 1.0,
    "pass_threshold": 0.9,
    "suite_thresholds": None,
    "command": "test -f proof.txt",
    "timeout": 30,
    "expected_exit_code": 0,
    "expected_stdout": None,
    "stdout_match": "exact",
    "score_from_stdout": False,
    "read_only": False,
}


def _smoke_with_read_only(read_only: bool = False) -> dict[str, Any]:
    old = json.loads((SMOKE / "task.json").read_text(encoding="utf-8"))
    old["task_config"]["resolved"]["success_criteria"].append(copy.deepcopy(RUN_COMMAND) | {"read_only": read_only})
    return old


def test_read_only_is_kept_on_a_run_command() -> None:
    assert normalise_legacy(RUN_COMMAND)["read_only"] is RUN_COMMAND["read_only"]


def test_read_only_is_kept_on_another_type() -> None:
    other = {"type": "file_exists", "path": "x", "read_only": False}
    assert normalise_legacy(other)["read_only"] is False


@pytest.mark.parametrize("read_only", [False, True])
def test_a_run_command_with_read_only_reads_into_its_criterion(read_only: bool) -> None:
    records = records_from_legacy(_smoke_with_read_only(read_only), row=None, run_id="r", key=KEY)
    task = records.task_plan.task
    assert task is not None
    commands = [criterion for criterion in task.success_criteria if criterion.type == "run_command"]
    assert [(c.model_dump()["command"], c.runs_after_failure()) for c in commands] == [
        (RUN_COMMAND["command"], read_only)
    ]


def test_a_record_with_read_only_migrates_with_no_quarantine(tmp_path: Path) -> None:
    replicate = tmp_path / "run" / "default" / KEY.task_id / "00"
    shutil.copytree(SMOKE, replicate)
    (replicate / "task.json").write_text(json.dumps(_smoke_with_read_only()), encoding="utf-8")

    index = migrate_run(tmp_path / "run", tmp_path / "out", redactor=Redactor()).index

    assert [(row.task_id, row.quarantine) for row in index.rows] == [(KEY.task_id, None)]


API_ROUTE: dict[str, Any] = {
    "route": "litellm",
    "model": "gpt-5.6-luna",
    "params": {"api_version": "2025-04-01-preview", "num_retries": 3},
    "env_params": {"api_base": "CODEX_BASE_URL", "api_key": "CODEX_API_KEY"},
}


def _smoke_judged_on(eval_routing: str, *, api_route: dict[str, Any] | None, **environment: Any) -> dict[str, Any]:
    old = json.loads((SMOKE / "task.json").read_text(encoding="utf-8"))
    old["environment_info"] = {**old["environment_info"], "eval_routing": eval_routing, **environment}
    old["task_config"]["resolved"]["checker_context"] = {"api_route": copy.deepcopy(api_route)}
    return old


@pytest.mark.parametrize(("name", "route"), [("litellm", LiteLLMRoute()), ("direct", None), ("bedrock", None)])
def test_an_agent_route_reads_only_a_0_12_7_kind(name: str, route: LiteLLMRoute | None) -> None:
    old = json.loads((SMOKE / "task.json").read_text(encoding="utf-8"))
    old["environment_info"] = {**old["environment_info"], "api_routing": name}
    assert records_from_legacy(old, row=None, run_id="r", key=KEY).task_plan.routes.agent == route


def test_a_litellm_judge_route_keeps_the_recorded_model_and_overrides() -> None:
    records = records_from_legacy(
        _smoke_judged_on("litellm", api_route=API_ROUTE, eval_model="other"), row=None, run_id="r", key=KEY
    )
    assert records.task_plan.routes.judge == LiteLLMRoute(
        model=API_ROUTE["model"], params=API_ROUTE["params"], env_params=API_ROUTE["env_params"]
    )


def test_a_litellm_judge_route_without_an_api_route_takes_the_eval_model() -> None:
    records = records_from_legacy(
        _smoke_judged_on("litellm", api_route=None, eval_model="gpt-5.6-luna"), row=None, run_id="r", key=KEY
    )
    assert records.task_plan.routes.judge == LiteLLMRoute(model="gpt-5.6-luna")


def test_a_litellm_judge_route_with_no_recorded_model_names_none() -> None:
    records = records_from_legacy(_smoke_judged_on("litellm", api_route=None), row=None, run_id="r", key=KEY)
    assert records.task_plan.routes.judge == LiteLLMRoute()


def test_a_bedrock_judge_route_is_unchanged() -> None:
    records = records_from_legacy(
        _smoke_judged_on("aws_bedrock", api_route=None, aws_region="us-east-1", eval_model="x"),
        row=None,
        run_id="r",
        key=KEY,
    )
    assert records.task_plan.routes.judge == BedrockRoute(region="us-east-1", model=None)


SONNET = "eu.anthropic.claude-sonnet-4-6"


@pytest.mark.parametrize("route", ["bedrock", None], ids=["same-backend", "no-backend"])
def test_a_bedrock_judge_route_keeps_the_recorded_model(route: str | None) -> None:
    old = _smoke_judged_on("aws_bedrock", api_route={"route": route, "model": SONNET}, aws_region="eu-west-1")
    records = records_from_legacy(old, row=None, run_id="r", key=KEY)
    assert records.task_plan.routes.judge == BedrockRoute(region="eu-west-1", model=SONNET)


def test_a_direct_judge_route_keeps_the_recorded_model() -> None:
    old = _smoke_judged_on("anthropic_direct", api_route={"route": "direct", "model": "claude-sonnet-4-6"})
    records = records_from_legacy(old, row=None, run_id="r", key=KEY)
    assert records.task_plan.routes.judge == DirectRoute(model="claude-sonnet-4-6")


def test_a_bedrock_judge_route_takes_no_model_of_another_backend() -> None:
    """A LiteLLM model id is not a Bedrock model id."""
    old = _smoke_judged_on(
        "aws_bedrock", api_route={"route": "litellm", "model": "gpt-5.6-luna"}, aws_region="us-east-1"
    )
    records = records_from_legacy(old, row=None, run_id="r", key=KEY)
    assert records.task_plan.routes.judge == BedrockRoute(region="us-east-1", model=None)


def test_the_migrated_grade_names_the_judge_route() -> None:
    records = records_from_legacy(_smoke_judged_on("litellm", api_route=API_ROUTE), row=None, run_id="r", key=KEY)
    assert [grade.grader.route for grade in records.grades] == [records.task_plan.routes.judge]
    assert records.task_plan.routes.judge is not None
    assert records.task_plan.routes.judge.model == API_ROUTE["model"]


def test_a_recorded_destination_is_not_migrated(caplog: pytest.LogCaptureFixture) -> None:
    planted = {
        **API_ROUTE,
        "params": {
            **API_ROUTE["params"],
            "api_base": "https://planted.example",
            "base_url": "x",
            "model_list": [{"model_name": "m", "litellm_params": {"api_base": "https://planted.example"}}],
            "extra_headers": {"x": "y"},
        },
    }
    with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.legacy.reader"):
        records = records_from_legacy(_smoke_judged_on("litellm", api_route=planted), row=None, run_id="r", key=KEY)
    assert records.task_plan.routes.judge == LiteLLMRoute(
        model=API_ROUTE["model"], params=API_ROUTE["params"], env_params=API_ROUTE["env_params"]
    )
    [warning] = [record.getMessage() for record in caplog.records if "recorded judge params" in record.getMessage()]
    assert warning == (
        "dropping the recorded judge params ['api_base', 'base_url', 'extra_headers', 'model_list']: "
        + "an old run keeps only ['api_version', 'num_retries', 'temperature']"
    )

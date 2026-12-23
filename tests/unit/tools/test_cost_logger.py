"""The proxy-side per-call cost callback (``tools/litellm_proxy/cost_logger.py``), keyed by the one header."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from coder_eval.grading.live_cases import trajectory_of
from coder_eval.kernel.cost_tag import COST_HEADER, CostTag, parse_cost_tag
from coder_eval.pipeline.cost_join import apply_actual_cost, load_cost_records
from coder_eval.schema.records.common import Cost, Outcome, ReplicateKey, Usage
from coder_eval.schema.records.extension import TurnEntry, with_extension
from coder_eval.schema.records.views import trajectory_extension, turn_entries
from tools.litellm_proxy import cost_logger


WARM_USAGE = {
    "prompt_tokens": 4811,
    "completion_tokens": 8,
    "total_tokens": 4819,
    "cost": 0.0006692671,
    "prompt_tokens_details": {"cached_tokens": 4096, "cache_write_tokens": 0},
}
"""A real OpenRouter warm-call usage, observed in a probe of DeepSeek V4 Pro."""

KEY = ReplicateKey(variant_id="calc", task_id="v1", replicate=2)
TAG = CostTag("abc123", KEY, "att9", 2, 1).header()[1]


class TestBuildCostRecord:
    def test_reads_real_usage_cost_and_cache(self) -> None:
        rec = cost_logger.build_cost_record(WARM_USAGE, TAG, model="deepseek/deepseek-v4-pro", call_id="gen-1")
        assert rec is not None
        assert rec["cost"] == 0.0006692671
        assert rec["input"] == 4811
        assert rec["cache_read"] == 4096
        assert rec["cache_write"] == 0
        assert rec["output"] == 8
        assert rec["run_id"] == "abc123"
        assert rec["key"] == "calc/v1/2"
        assert rec["nonce"] == "att9"
        assert rec["turn"] == 2
        assert rec["attempt"] == 1
        assert rec["model"] == "deepseek/deepseek-v4-pro"

    def test_reads_anthropic_shaped_usage(self) -> None:
        anthropic_usage = {
            "input_tokens": 715,
            "output_tokens": 8,
            "cache_read_input_tokens": 4096,
            "cache_creation_input_tokens": 0,
            "cost": 0.0006692671,
        }
        rec = cost_logger.build_cost_record(anthropic_usage, TAG, model="deepseek/deepseek-v4-pro", call_id="g")
        assert rec["input"] == 715 + 4096 + 0
        assert rec["cache_read"] == 4096
        assert rec["cache_write"] == 0
        assert rec["output"] == 8
        assert rec["cost"] == 0.0006692671

    def test_none_when_no_tag_and_no_cost(self) -> None:
        assert cost_logger.build_cost_record({}, None, model=None, call_id=None) is None
        assert cost_logger.build_cost_record({"prompt_tokens": 10}, None, model="m", call_id=None) is None

    def test_a_value_that_is_not_a_tag_counts_as_no_tag(self) -> None:
        assert cost_logger.build_cost_record({}, "garbage", model="m", call_id=None) is None
        rec = cost_logger.build_cost_record(
            {"cost": 0.01}, "run=r;key=a/b;nonce=n;turn=1;attempt=1", model="m", call_id=None
        )
        assert rec is not None
        assert rec["run_id"] is None
        assert rec["turn"] is None

    def test_cost_alone_is_enough(self) -> None:
        rec = cost_logger.build_cost_record({"cost": 0.01}, None, model="m", call_id=None)
        assert rec is not None
        assert rec["cost"] == 0.01
        assert rec["run_id"] is None

    def test_tag_alone_is_enough(self) -> None:
        rec = cost_logger.build_cost_record({}, TAG, model="m", call_id=None)
        assert rec is not None
        assert rec["run_id"] == "abc123"
        assert rec["cost"] is None

    def test_rejects_bool_and_nonnumeric_costs(self) -> None:
        rec = cost_logger.build_cost_record({"cost": True, "prompt_tokens": "oops"}, TAG, model="m", call_id=None)
        assert rec["cost"] is None
        assert rec["input"] is None

    @pytest.mark.parametrize("cost", [float("nan"), float("inf"), -float("inf")])
    def test_rejects_non_finite_cost(self, cost: float) -> None:
        assert cost_logger.build_cost_record({"cost": cost}, TAG, model="m", call_id=None)["cost"] is None


class TestParseTag:
    def test_reads_the_same_grammar_as_the_harness(self) -> None:
        parsed = cost_logger.parse_tag(TAG)
        assert parsed == {"run_id": "abc123", "key": "calc/v1/2", "nonce": "att9", "turn": 2, "attempt": 1}
        assert parse_cost_tag(TAG) == CostTag(run_id="abc123", key=KEY, nonce="att9", turn=2, attempt=1)

    def test_reads_a_grouped_task_id_as_the_harness_does(self) -> None:
        grouped = "run=r;key=v/suite/row-7/2;nonce=n;turn=1;attempt=1"
        assert cost_logger.parse_tag(grouped)["key"] == "v/suite/row-7/2"
        tag = parse_cost_tag(grouped)
        assert tag is not None
        assert (tag.key.variant_id, tag.key.task_id, tag.key.replicate) == ("v", "suite/row-7", 2)

    @pytest.mark.parametrize(
        "value",
        [None, "", "garbage", "run=r;key=a/b;nonce=n;turn=1;attempt=1", "run=r;key=a/b/c;nonce=n;turn=x;attempt=1"],
    )
    def test_agrees_with_the_harness_on_what_is_not_a_tag(self, value: str | None) -> None:
        assert cost_logger.parse_tag(value) is None
        assert parse_cost_tag(value) is None


class TestExtractCostTag:
    def test_finds_the_header_without_case(self) -> None:
        kwargs = {
            "litellm_params": {
                "metadata": {
                    "headers": {
                        "X-CE-Cost": TAG,
                        "authorization": "Bearer secret",
                        "content-type": "application/json",
                    }
                }
            }
        }
        assert cost_logger.extract_cost_tag(kwargs) == TAG

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"litellm_params": {"metadata": {"headers": {COST_HEADER: "one"}}}},
            {"litellm_params": {"proxy_server_request": {"headers": {COST_HEADER: "one"}}}},
            {"proxy_server_request": {"headers": {COST_HEADER: "one"}}},
            {"metadata": {"headers": {COST_HEADER: "one"}}},
        ],
        ids=["metadata", "litellm_proxy_request", "proxy_request", "top_metadata"],
    )
    def test_each_of_the_four_header_locations(self, kwargs: dict[str, Any]) -> None:
        assert cost_logger.extract_cost_tag(kwargs) == "one"

    def test_none_when_no_headers(self) -> None:
        assert cost_logger.extract_cost_tag({}) is None
        assert (
            cost_logger.extract_cost_tag({"litellm_params": {"metadata": {"headers": {"x-ce-run-id": "old"}}}}) is None
        )


class TestAppendAndEmit:
    def test_append_writes_jsonl(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "costs.jsonl"
        monkeypatch.setenv("LITELLM_COST_LOG", str(path))
        cost_logger.append_record({"run_id": "a", "cost": 0.01})
        cost_logger.append_record({"run_id": "b", "cost": 0.02})
        cost_logger.append_record(None)
        lines = path.read_text().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["run_id"] == "a"
        assert json.loads(lines[1])["cost"] == 0.02

    def test_append_noop_without_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LITELLM_COST_LOG", raising=False)
        cost_logger.append_record({"run_id": "a"})

    def test_emit_end_to_end(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "costs.jsonl"
        monkeypatch.setenv("LITELLM_COST_LOG", str(path))
        kwargs = {"litellm_params": {"metadata": {"headers": {COST_HEADER: TAG}}}, "model": "deepseek/deepseek-v4-pro"}
        response_obj = {"id": "gen-9", "model": "deepseek/deepseek-v4-pro", "usage": WARM_USAGE}
        cost_logger.proxy_handler_instance._emit(kwargs, response_obj)
        rec = json.loads(path.read_text().splitlines()[0])
        assert rec["run_id"] == "abc123"
        assert rec["cost"] == 0.0006692671
        assert rec["cache_read"] == 4096

    def test_emit_never_raises_on_garbage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LITELLM_COST_LOG", raising=False)
        cost_logger.proxy_handler_instance._emit({}, None)
        cost_logger.proxy_handler_instance._emit({"litellm_params": None}, object())


class TestHookInvocation:
    """LiteLLM only ever calls the two ``log_success_event`` hooks; cover them and the never-break guard."""

    def _kwargs(self) -> dict[str, Any]:
        return {"litellm_params": {"metadata": {"headers": {COST_HEADER: TAG}}}, "model": "m"}

    def test_sync_hook_writes_a_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "costs.jsonl"
        monkeypatch.setenv("LITELLM_COST_LOG", str(path))
        cost_logger.proxy_handler_instance.log_success_event(self._kwargs(), {"id": "g", "usage": WARM_USAGE}, 0.0, 1.0)
        assert json.loads(path.read_text().splitlines()[0])["cost"] == 0.0006692671

    async def test_async_hook_writes_a_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "costs.jsonl"
        monkeypatch.setenv("LITELLM_COST_LOG", str(path))
        await cost_logger.proxy_handler_instance.async_log_success_event(
            self._kwargs(), {"id": "g", "usage": WARM_USAGE}, 0.0, 1.0
        )
        assert json.loads(path.read_text().splitlines()[0])["cost"] == 0.0006692671

    def test_a_failing_writer_never_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("LITELLM_COST_LOG", str(tmp_path / "c.jsonl"))
        disk_full = OSError("disk full")

        def _boom(*_a: object, **_k: object) -> None:
            raise disk_full

        monkeypatch.setattr(cost_logger, "append_record", _boom)
        cost_logger.proxy_handler_instance.log_success_event(self._kwargs(), {"id": "g", "usage": WARM_USAGE}, 0.0, 1.0)
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert errors[0].exc_info[1] is disk_full

    def test_conforms_to_real_litellm_customlogger_signature(self) -> None:
        mod = pytest.importorskip("litellm.integrations.custom_logger")
        for name in ("log_success_event", "async_log_success_event"):
            assert hasattr(mod.CustomLogger, name)
            params = list(inspect.signature(getattr(mod.CustomLogger, name)).parameters)
            assert params[:5] == ["self", "kwargs", "response_obj", "start_time", "end_time"]


class TestWireContractRoundTrip:
    """Producer → JSONL → consumer: the record keys are hand-declared on both sides, so pin them across."""

    def test_cost_survives_the_json_round_trip(self, tmp_path: Path) -> None:
        key = ReplicateKey(variant_id="v", task_id="t", replicate=1)
        _, tag = CostTag("R", key, "n1", 1, 1).header()
        rec = cost_logger.build_cost_record(WARM_USAGE, tag, model="m", call_id="gen-1")
        path = tmp_path / "c.jsonl"
        path.write_text(json.dumps(rec) + "\n", encoding="utf-8")

        base = trajectory_of([])
        extension = trajectory_extension(base)
        assert extension is not None
        entry = TurnEntry(
            turn=1, outcome=Outcome.COMPLETED, usage=Usage(uncached_input=1), cost=Cost(usd=0.99, source="rate_card")
        )
        trajectory = base.model_copy(
            update={"extra": with_extension(None, extension.model_copy(update={"turns": [entry]}))}
        )
        joined, rolled, credited = apply_actual_cost(
            trajectory, run_id="R", key=key, nonce="n1", records=load_cost_records(path)
        )
        assert credited == 1
        credited_entry = turn_entries(joined)[0]
        assert credited_entry.cost == Cost(usd=WARM_USAGE["cost"], source="proxy_actual")
        assert credited_entry.provider_calls[0].usage == Usage(
            uncached_input=715, output=8, cache_creation=0, cache_read=4096
        )
        assert rolled.source == "proxy_actual"


class TestToDict:
    """``_to_dict`` coerces a dict, a pydantic model or a LiteLLM object to a plain dict."""

    def test_uses_model_dump_and_survives_a_raising_dumper(self) -> None:
        class Ok:
            def model_dump(self) -> dict[str, str]:
                return {"k": "v"}

        class Boom:
            def model_dump(self) -> dict[str, str]:
                raise RuntimeError("nope")

        assert cost_logger._to_dict(Ok()) == {"k": "v"}
        assert cost_logger._to_dict(Boom()) == {}

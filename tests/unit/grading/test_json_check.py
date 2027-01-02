"""`json_check`, with its expected scores and text, and the host-schema loader.

Each case grades the real `EnvWorkspace` the conftest builds.
"""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import pytest

from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.checkers import CheckerMisuseError, Evidence
from coder_eval.grading.json_check import _OPERATORS, HostSchemaError, JsonCheck, load_host_schema
from coder_eval.schema.inputs.criteria import (
    JMESPathAssertion,
    JsonCheckCriterion,
)
from coder_eval.schema.inputs.criteria.files import JsonOperator
from coder_eval.schema.records.grade import CriterionResult
from tests.factories import score_of
from tests.unit.grading.conftest import Plant


FLOW_BODY = '{"nodes": [{"type": "uipath.human-in-the-loop.quick-form"}]}'


async def check(checker: Any, criterion: Any, workspace: EnvWorkspace) -> CriterionResult:
    return await checker.check(criterion, Evidence(workspace=workspace))


class TestJsonCheckScoring:
    """`json_check` scoring and its integration cases."""

    async def test_file_not_found(self, workspace: EnvWorkspace) -> None:
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 0.0
        assert "does not exist" in (result.error or "")

    async def test_invalid_json(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": "not json{"})
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 0.0
        assert "Invalid JSON" in (result.error or "")

    async def test_json_nested_past_the_parsers_depth_is_invalid(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": "[" * 100_000})
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 0.0
        assert "Invalid JSON" in (result.error or "")

    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    async def test_a_number_json_does_not_have_is_invalid(
        self, token: str, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"x.json": f'{{"runs": [{{"accuracy": {token}}}]}}'})
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 0.0
        assert result.error == f"Invalid JSON in 'x.json': {token} is not a JSON value"

    async def test_those_tokens_inside_a_string_are_text(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": '{"note": "NaN, Infinity and -Infinity"}'})
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 1.0

    async def test_valid_json_no_checks(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": '{"key": "value"}'})
        result = await check(JsonCheck(), JsonCheckCriterion(description="d", path="x.json"), workspace)
        assert score_of(result) == 1.0
        assert "valid JSON" in (result.details or "")

    async def test_assertions_all_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": '{"status": "success", "count": 10}'})
        criterion = JsonCheckCriterion(
            description="d",
            path="x.json",
            assertions=[
                JMESPathAssertion(expression="status", expected="success"),
                JMESPathAssertion(expression="count", operator="gte", expected=5),
            ],
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 1.0

    async def test_assertions_partial(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": '{"status": "success"}'})
        criterion = JsonCheckCriterion(
            description="d",
            path="x.json",
            assertions=[
                JMESPathAssertion(expression="status", expected="success"),
                JMESPathAssertion(expression="status", expected="failure"),
            ],
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == pytest.approx(0.5)

    async def test_assertions_none_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": '{"status": "pending"}'})
        criterion = JsonCheckCriterion(
            description="d", path="x.json", assertions=[JMESPathAssertion(expression="status", expected="done")]
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 0.0

    async def test_assertions_over_a_real_report(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "report.json": json.dumps(
                    {"status": "success", "items": [{"name": "a"}, {"name": "b"}], "version": "v2.1.0"}
                )
            }
        )
        criterion = JsonCheckCriterion(
            description="report check",
            path="report.json",
            assertions=[
                JMESPathAssertion(expression="status", expected="success"),
                JMESPathAssertion(expression="length(items)", operator="gte", expected=2),
                JMESPathAssertion(expression="version", operator="regex", expected=r"^v\d+\.\d+"),
            ],
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 1.0


class TestJsonCheckOperators:
    """One case per operator branch."""

    @staticmethod
    async def score(
        workspace: EnvWorkspace,
        plant: Plant,
        data: dict[str, Any],
        expression: str,
        operator: Any,
        expected: Any = None,
    ) -> float:
        plant(**{"x.json": json.dumps(data)})
        kwargs: dict[str, Any] = {"expression": expression, "operator": operator}
        if operator != "exists":
            kwargs["expected"] = expected
        criterion = JsonCheckCriterion(description="d", path="x.json", assertions=[JMESPathAssertion(**kwargs)])
        return score_of(await check(JsonCheck(), criterion, workspace))

    async def test_equals_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "ok"}, "s", "equals", "ok") == 1.0

    async def test_equals_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "ok"}, "s", "equals", "no") == 0.0

    async def test_not_equals_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "ok"}, "s", "not_equals", "no") == 1.0

    async def test_not_equals_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "ok"}, "s", "not_equals", "ok") == 0.0

    async def test_contains_string(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "hello distant world"}, "s", "contains", "distant world") == 1.0

    async def test_contains_list(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"items": [1, 2, 3]}, "items", "contains", 2) == 1.0

    async def test_contains_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "hello"}, "s", "contains", "absent-token") == 0.0

    async def test_contains_non_iterable_scores_zero(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 42}, "n", "contains", "absent-token") == 0.0

    async def test_gt_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 10}, "n", "gt", 5) == 1.0

    async def test_gt_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 3}, "n", "gt", 5) == 0.0

    async def test_gte_pass_equal(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 5}, "n", "gte", 5) == 1.0

    async def test_lt_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 3}, "n", "lt", 5) == 1.0

    async def test_lte_pass_equal(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 5}, "n", "lte", 5) == 1.0

    async def test_numeric_op_type_mismatch_scores_zero(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "abc"}, "s", "gt", 5) == 0.0

    async def test_type_string(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "hi"}, "s", "type", "string") == 1.0

    async def test_type_number_int(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 42}, "n", "type", "number") == 1.0

    async def test_type_number_float(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 3.14}, "n", "type", "number") == 1.0

    async def test_type_boolean(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"b": True}, "b", "type", "boolean") == 1.0

    async def test_type_array(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"a": [1, 2]}, "a", "type", "array") == 1.0

    async def test_type_object(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"o": {"k": "v"}}, "o", "type", "object") == 1.0

    async def test_type_null(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": None}, "n", "type", "null") == 1.0

    async def test_type_mismatch(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"s": "hi"}, "s", "type", "number") == 0.0

    async def test_type_bool_is_not_a_number(self, workspace: EnvWorkspace, plant: Plant) -> None:
        """``bool`` subclasses ``int``, so a naive isinstance would call True a number."""
        assert await self.score(workspace, plant, {"b": True}, "b", "type", "number") == 0.0
        assert await self.score(workspace, plant, {"b": False}, "b", "type", "number") == 0.0

    async def test_an_unfilled_row_placeholder_type_scores_zero(self, workspace: EnvWorkspace, plant: Plant) -> None:
        """A task with no ``dataset:`` keeps ``${row.t}`` literal; load lets it through and nothing fills it."""
        assert await self.score(workspace, plant, {"n": None}, "n", "type", "${row.t}") == 0.0

    @pytest.mark.parametrize(
        ("data", "expression", "operator", "expected", "score"),
        [
            ({"b": 1}, "b", "equals", True, 0.0),
            ({"b": False}, "b", "equals", 0, 0.0),
            ({"b": [1, 0]}, "b", "equals", [True, False], 0.0),
            ({"b": {"x": True}}, "b", "equals", {"x": 1}, 0.0),
            ({"b": [{"x": 1}]}, "b", "equals", [{"x": True}], 0.0),
            ({"b": 1}, "b", "not_equals", True, 1.0),
            ({"items": [1, 2]}, "items", "contains", True, 0.0),
            ({"items": [[1, 0]]}, "items", "contains", [True, False], 0.0),
            ({"n": True}, "n", "gt", 0, 0.0),
            ({"n": True}, "n", "lte", 1, 0.0),
        ],
    )
    async def test_a_boolean_is_never_a_number(
        self,
        workspace: EnvWorkspace,
        plant: Plant,
        data: dict[str, Any],
        expression: str,
        operator: JsonOperator,
        expected: Any,
        score: float,
    ) -> None:
        """Python's ``True == 1`` would let ``{"enabled": 1}`` pass ``expected: true``."""
        assert await self.score(workspace, plant, data, expression, operator, expected) == score

    @pytest.mark.parametrize(
        ("data", "expression", "operator", "expected", "score"),
        [
            ({"n": 1.0}, "n", "equals", 1, 1.0),
            ({"b": True}, "b", "equals", True, 1.0),
            ({"items": [True]}, "items", "contains", True, 1.0),
            ({"b": [1]}, "b", "equals", [1, 2], 0.0),
            ({"b": {"a": 1}}, "b", "equals", {"a": 1, "b": 2}, 0.0),
            ({"items": [[True]]}, "items", "contains", [True], 1.0),
        ],
    )
    async def test_json_values_of_one_kind_compare_by_value(
        self,
        workspace: EnvWorkspace,
        plant: Plant,
        data: dict[str, Any],
        expression: str,
        operator: JsonOperator,
        expected: Any,
        score: float,
    ) -> None:
        assert await self.score(workspace, plant, data, expression, operator, expected) == score

    def test_every_operator_has_a_comparison(self) -> None:
        assert set(_OPERATORS) == set(get_args(JsonOperator))

    async def test_equals_null_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"key": None}, "key", "equals", None) == 1.0

    async def test_equals_null_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"key": "value"}, "key", "equals", None) == 0.0

    async def test_regex_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"v": "v1.2.3"}, "v", "regex", r"^v\d+\.\d+\.\d+$") == 1.0

    async def test_regex_fail(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"v": "latest"}, "v", "regex", r"^v\d+") == 0.0

    async def test_regex_non_string_scores_zero(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"n": 42}, "n", "regex", r"\d+") == 0.0

    async def test_exists_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"key": "value"}, "key", "exists") == 1.0

    async def test_exists_fail_missing_key(self, workspace: EnvWorkspace, plant: Plant) -> None:
        assert await self.score(workspace, plant, {"other": "value"}, "key", "exists") == 0.0

    async def test_exists_null_value_fails(self, workspace: EnvWorkspace, plant: Plant) -> None:
        """JMESPath answers ``None`` for a missing key and for an explicit null alike."""
        assert await self.score(workspace, plant, {"key": None}, "key", "exists") == 0.0

    async def test_a_comparison_that_raises_scores_zero(self, workspace: EnvWorkspace, plant: Plant) -> None:
        """An expression that does not parse is refused at load; one that fails on this
        document's types fails its own assertion."""
        assert await self.score(workspace, plant, {"k": "text"}, "k", "gt", 1) == 0.0


@pytest.fixture
def schema_host() -> Iterator[tuple[str, list[str]]]:
    """A local HTTP server that serves one schema, and the paths it was asked for."""
    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"type": "string"}')

        def log_message(self, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/schema.json", asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class TestJsonCheckSchema:
    """The JSON Schema check of a file."""

    async def test_schema_valid(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "schema.json": json.dumps(
                    {
                        "type": "object",
                        "required": ["name", "age"],
                        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                    }
                ),
                "x.json": json.dumps({"name": "Alice", "age": 30}),
            }
        )
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 1.0
        assert "Schema: valid" in (result.details or "")

    async def test_schema_invalid(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "schema.json": json.dumps(
                    {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
                ),
                "x.json": json.dumps({"age": 30}),
            }
        )
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "Schema: invalid" in (result.details or "")

    async def test_a_workspace_schema_with_a_remote_ref_is_not_fetched(
        self, workspace: EnvWorkspace, plant: Plant, schema_host: tuple[str, list[str]]
    ) -> None:
        """The agent writes this schema, so a remote ``$ref`` would make the grader host send a request."""
        url, asked = schema_host
        plant(**{"schema.json": json.dumps({"$ref": url}), "x.json": json.dumps(1)})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert asked == []
        assert score_of(result) == 0.0
        assert "$ref that does not resolve" in (result.details or "")

    async def test_nan_does_not_meet_a_schema_minimum(self, workspace: EnvWorkspace, plant: Plant) -> None:
        schema = {"properties": {"accuracy": {"type": "number", "minimum": 0.9}}, "required": ["accuracy"]}
        plant(**{"x.json": json.dumps({"accuracy": float("nan")}), "schema.json": json.dumps(schema)})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert result.passed is False

    async def test_schema_file_missing(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": json.dumps({"key": "value"})})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="missing.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "not found" in (result.details or "")

    async def test_schema_file_invalid_json(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": json.dumps({"key": "value"}), "schema.json": "not json{"})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "Invalid JSON in schema" in (result.details or "")

    async def test_a_schema_file_nested_past_the_parsers_depth_is_invalid(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"x.json": json.dumps({"key": "value"}), "schema.json": "[" * 100_000})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "Invalid JSON in schema" in (result.details or "")

    async def test_data_nested_past_the_validators_depth_scores_zero(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        recursive = {"$defs": {"n": {"type": "array", "items": {"$ref": "#/$defs/n"}}}, "$ref": "#/$defs/n"}
        plant(**{"schema.json": json.dumps(recursive), "x.json": "[" * 1500 + "]" * 1500})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "Schema: the data or the schema nests too deep to check" in (result.details or "")

    async def test_a_schema_nested_past_the_validators_depth_scores_zero(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"schema.json": '{"not": ' * 1500 + "{}" + "}" * 1500, "x.json": json.dumps([])})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "Schema: the data or the schema nests too deep to check" in (result.details or "")

    async def test_malformed_schema(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": json.dumps({"key": "value"}), "schema.json": json.dumps({"type": "invalid_type"})})
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema="schema.json")
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 0.0

    async def test_schema_and_assertions_both_pass(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "schema.json": json.dumps({"type": "object", "required": ["status"]}),
                "x.json": json.dumps({"status": "ok", "count": 5}),
            }
        )
        criterion = JsonCheckCriterion(
            description="d",
            path="x.json",
            json_schema="schema.json",
            assertions=[JMESPathAssertion(expression="status", expected="ok")],
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 1.0

    async def test_schema_pass_assertions_partial(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"schema.json": json.dumps({"type": "object"}), "x.json": json.dumps({"status": "ok"})})
        criterion = JsonCheckCriterion(
            description="d",
            path="x.json",
            json_schema="schema.json",
            assertions=[
                JMESPathAssertion(expression="status", expected="ok"),
                JMESPathAssertion(expression="status", expected="fail"),
            ],
        )
        assert score_of(await check(JsonCheck(), criterion, workspace)) == pytest.approx(0.75)

    async def test_schema_fail_gates_assertions(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "schema.json": json.dumps({"type": "object", "required": ["missing_key"]}),
                "x.json": json.dumps({"status": "ok"}),
            }
        )
        criterion = JsonCheckCriterion(
            description="d",
            path="x.json",
            json_schema="schema.json",
            assertions=[JMESPathAssertion(expression="status", expected="ok")],
        )
        result = await check(JsonCheck(), criterion, workspace)
        assert score_of(result) == 0.0
        assert "skipped" in (result.details or "")

    async def test_schema_over_a_real_pair(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(
            **{
                "schema.json": json.dumps({"type": "object", "required": ["id", "name"]}),
                "data.json": json.dumps({"id": 1, "name": "test"}),
            }
        )
        criterion = JsonCheckCriterion(description="schema check", path="data.json", json_schema="schema.json")
        assert score_of(await check(JsonCheck(), criterion, workspace)) == 1.0


class TestJsonCheckHostSchema:
    """A ``$REFERENCE_DIR`` schema is read on the host; one that will not load escalates."""

    SCHEMA = json.dumps({"type": "object", "required": ["name"]})

    async def grade(self, json_schema: str, ev: Evidence) -> CriterionResult:
        criterion = JsonCheckCriterion(description="d", path="x.json", json_schema=json_schema)
        return await JsonCheck().check(criterion, ev)

    async def test_a_reference_schema_is_read_on_the_host_and_the_workspace_copy_is_ignored(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        (tmp_path / "schema.json").write_text(self.SCHEMA, encoding="utf-8")
        plant(**{"x.json": json.dumps({"age": 30}), "schema.json": "{}"})
        result = await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))
        assert score_of(result) == 0.0
        assert "Schema: invalid" in (result.details or "")

    async def test_a_reference_dir_schema_reads_from_the_reference(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref" / "schema.json").write_text(self.SCHEMA, encoding="utf-8")
        plant(**{"x.json": json.dumps({"name": "Alice"})})
        ev = Evidence(workspace=workspace, reference_dir=tmp_path / "ref")
        result = await self.grade("$REFERENCE_DIR/schema.json", ev)
        assert score_of(result) == 1.0
        assert "Schema: valid" in (result.details or "")

    async def test_a_missing_host_schema_escalates(self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path) -> None:
        plant(**{"x.json": json.dumps({"name": "Alice"}), "schema.json": self.SCHEMA})
        with pytest.raises(CheckerMisuseError, match=r"'\$REFERENCE_DIR/schema.json' is not readable"):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))

    async def test_a_host_schema_that_is_not_utf8_escalates(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        (tmp_path / "schema.json").write_bytes(b"\xff\xfe")
        plant(**{"x.json": json.dumps({"name": "Alice"})})
        with pytest.raises(CheckerMisuseError, match="is not readable"):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))

    async def test_a_reference_token_with_no_reference_escalates(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"x.json": json.dumps({"name": "Alice"}), "schema.json": self.SCHEMA})
        with pytest.raises(CheckerMisuseError, match="the reference directory is unknown for this plan"):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace))

    @pytest.mark.parametrize(("content", "expected"), [("true", 1.0), ("false", 0.0)])
    async def test_a_boolean_host_schema_is_a_schema(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, content: str, expected: float
    ) -> None:
        (tmp_path / "schema.json").write_text(content, encoding="utf-8")
        plant(**{"x.json": json.dumps({"name": "Alice"})})
        result = await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))
        assert score_of(result) == expected

    async def test_a_host_schema_with_a_remote_ref_escalates_without_a_fetch(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, schema_host: tuple[str, list[str]]
    ) -> None:
        url, asked = schema_host
        (tmp_path / "schema.json").write_text(json.dumps({"$ref": url}), encoding="utf-8")
        plant(**{"x.json": json.dumps(1)})
        with pytest.raises(CheckerMisuseError, match="has a \\$ref that does not resolve"):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))
        assert asked == []

    async def test_a_host_schema_whose_ref_will_not_resolve_escalates(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path
    ) -> None:
        (tmp_path / "schema.json").write_text(json.dumps({"$ref": "common.json"}), encoding="utf-8")
        plant(**{"x.json": json.dumps({"name": "Alice"})})
        with pytest.raises(CheckerMisuseError, match="has a \\$ref that does not resolve"):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            ("not json{", "is not JSON"),
            (json.dumps({"type": 12}), "is not a valid JSON Schema"),
            ("5", "is not a valid JSON Schema"),
            (json.dumps({"$ref": "#"}), "refers to itself too deep to check"),
        ],
    )
    async def test_a_host_schema_that_will_not_load_escalates(
        self, workspace: EnvWorkspace, plant: Plant, tmp_path: Path, content: str, reason: str
    ) -> None:
        (tmp_path / "schema.json").write_text(content, encoding="utf-8")
        plant(**{"x.json": json.dumps({"name": "Alice"})})
        with pytest.raises(CheckerMisuseError, match=reason):
            await self.grade("$REFERENCE_DIR/schema.json", Evidence(workspace=workspace, reference_dir=tmp_path))


class TestLoadHostSchema:
    def _write(self, tmp_path: Path, text: str) -> Path:
        path = tmp_path / "schema.json"
        path.write_text(text, encoding="utf-8")
        return path

    def test_an_array_is_not_an_object_or_a_boolean(self, tmp_path: Path) -> None:
        host = self._write(tmp_path, "[1, 2]")
        with pytest.raises(
            HostSchemaError, match=r"is not a valid JSON Schema: \[1, 2\] is not an object or a boolean$"
        ):
            load_host_schema("$REFERENCE_DIR/schema.json", host)

    def test_an_unreadable_file(self, tmp_path: Path) -> None:
        with pytest.raises(HostSchemaError, match="is not readable at"):
            load_host_schema("$REFERENCE_DIR/schema.json", tmp_path / "absent.json")

    def test_a_file_that_is_not_json(self, tmp_path: Path) -> None:
        with pytest.raises(HostSchemaError, match="is not JSON"):
            load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, "{"))

    def test_a_file_nested_past_the_parsers_depth_is_not_json(self, tmp_path: Path) -> None:
        with pytest.raises(HostSchemaError, match="is not JSON"):
            load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, "[" * 100_000))

    @pytest.mark.parametrize(
        "text", ['{"not": ' * 1500 + "{}" + "}" * 1500, json.dumps({"$ref": "#"})], ids=["deep", "self-reference"]
    )
    def test_a_schema_that_recurses_past_the_validators_depth(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(HostSchemaError, match="is not a valid JSON Schema: it nests or refers to itself too deep"):
            load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, text))

    def test_an_invalid_schema(self, tmp_path: Path) -> None:
        with pytest.raises(HostSchemaError, match="is not a valid JSON Schema: 3 is not valid under"):
            load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, '{"type": 3}'))

    @pytest.mark.parametrize("text", ["true", "false"])
    def test_a_boolean_schema_returns_as_is(self, tmp_path: Path, text: str) -> None:
        assert load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, text)) is json.loads(text)

    def test_an_object_schema_returns_parsed(self, tmp_path: Path) -> None:
        assert load_host_schema("$REFERENCE_DIR/schema.json", self._write(tmp_path, '{"type": "object"}')) == {
            "type": "object"
        }

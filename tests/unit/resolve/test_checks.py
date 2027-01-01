"""The one list of resolution checks: its raise order, the checker refusal, and the warnings."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env import host
from coder_eval.env.docker_args import validate_extra_mount
from coder_eval.harness.base import Harness
from coder_eval.harness.protocol import PreflightProblem
from coder_eval.harness.registry import registry
from coder_eval.resolve import checks, material
from coder_eval.resolve.checks import (
    ADVISORY_THRESHOLD_WARNING,
    DOCKER_ONLY_LIMIT_WARNING,
    INEFFECTIVE_TASK_TIMEOUT_WARNING,
    JSON_SCHEMA_IN_WORKSPACE_WARNING,
    LIMITS_TIMEOUT_WARNING,
    TASK_DIR_NOT_STAGED,
    UNBOUNDED_ZERO_WARNING,
    UNWEIGHED_GATING_WARNING,
    EarlyStopConfigError,
    advisory_threshold_warnings,
    json_schema_warnings,
    limits_warnings,
    real_path,
    reference_reach_warnings,
    run_limit_warnings,
    stop_gate_warnings,
    task_warnings,
    unbounded_zero_warnings,
    validate_between_turn_checks,
    validate_host_json_schemas,
    validate_no_task_dir,
    validate_reference_files,
    validate_resolved_task,
)
from coder_eval.resolve.contract import HarnessContractError, TaskResolutionError
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import PlanErrors, compile_plan, harness_class_of
from coder_eval.resolve.plugins import PluginStagingError
from coder_eval.resolve.routes import RouteError
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.criteria import JsonCheckCriterion, LLMJudgeCriterion
from coder_eval.schema.inputs.criteria.judges import ReferenceLimits
from coder_eval.schema.inputs.dataset import Dataset
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.inputs.simulation import SimulationConfig
from coder_eval.schema.inputs.task import ReferenceSource, TaskDefinition
from coder_eval.schema.settings import Settings
from tests import factories


POSIX_MOUNT_SOURCE = pytest.mark.skipif(
    os.name == "nt", reason="a docker extra mount source is a POSIX path (ADR 0010#docker-needs-a-posix)"
)


@pytest.fixture
def posix_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan a docker task as a POSIX host does; nothing in these cases spawns."""
    monkeypatch.setattr(host, "POSIX", True)


def _validate(task: TaskDefinition, *, environ: Mapping[str, str]) -> None:
    validate_resolved_task(
        task,
        task_dir=Path(),
        environ=environ,
        settings=Settings(anthropic_api_key="test-key"),
        harness_cls=harness_class_of(task),
        contract=factories.class_contract(task),
    )


def _armed_criterion() -> dict[str, Any]:
    return {
        "type": "skill_triggered",
        "description": "activation",
        "skill_name": "alpha",
        "expected_skill": "alpha",
        "stop_early": {"on_pass": "stop"},
    }


def _offending_task(tmp_path: Path, *, armed: bool, permission_mode: str | None, simulation: bool) -> TaskDefinition:
    """A task that breaks several checks at once, so the raise order is observable.

    ``codex`` supports no ``permission_mode``, the plugin path holds no skill, and the task can
    be armed under a simulation — three refusals, one task.
    """
    agent_fields: dict[str, Any] = {"plugins": [{"type": "local", "path": str(tmp_path)}]}
    if permission_mode is not None:
        agent_fields["permission_mode"] = permission_mode
    return TaskDefinition(
        task_id="offender",
        description="d",
        initial_prompt="do it",
        agent=parse_agent_config(type="codex", **agent_fields),
        sandbox=SandboxConfig(driver="tempdir"),
        success_criteria=[_armed_criterion() if armed else {"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        simulation=SimulationConfig(enabled=True, persona="u", goal="g") if simulation else None,
        run_limits=RunLimits(max_tool_calls=5),
    )


def _refusals(
    task: TaskDefinition, *, settings: Settings | None = None, for_this_host: bool = True
) -> list[tuple[type[Exception], str | None]]:
    """Every refusal the pass reports for ``task``, as ``(class, path)`` in report order."""
    with pytest.raises(TaskResolutionError) as raised:
        validate_resolved_task(
            task,
            task_dir=Path(),
            environ={},
            settings=settings or Settings(anthropic_api_key="test-key"),
            harness_cls=harness_class_of(task),
            contract=factories.class_contract(task),
            for_this_host=for_this_host,
        )
    return [(type(e), getattr(e, "path", None)) for e in raised.value.errors or (raised.value,)]


class TestRaiseOrder:
    """Every check runs; the refusals keep the check order: early stop, the contract, plugins."""

    def test_every_failing_check_is_reported_in_order(self, tmp_path: Path) -> None:
        task = _offending_task(tmp_path, armed=True, permission_mode="plan", simulation=True)
        assert [cls for cls, _ in _refusals(task)] == [EarlyStopConfigError, HarnessContractError, PluginStagingError]

    def test_with_the_arming_removed_the_contract_and_the_plugins_report(self, tmp_path: Path) -> None:
        task = _offending_task(tmp_path, armed=False, permission_mode="plan", simulation=True)
        assert [cls for cls, _ in _refusals(task)] == [HarnessContractError, PluginStagingError]

    def test_one_failing_check_is_raised_as_it_is(self, tmp_path: Path) -> None:
        task = _offending_task(tmp_path, armed=False, permission_mode=None, simulation=True)
        with pytest.raises(PluginStagingError) as raised:
            _validate(task, environ={})
        assert raised.value.errors == ()

    def test_a_contract_refusal_keeps_the_preflight_from_running(self, tmp_path: Path) -> None:
        """A harness ``preflight`` reads a contract-valid config; Pi's maps each tool name it is given."""
        skill = tmp_path / "plugin" / "skills" / "alpha"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n", encoding="utf-8")
        task = TaskDefinition(
            task_id="pi-typo",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(
                type="pi",
                allowed_tools=["Read", "Bassh"],
                plugins=[{"type": "local", "path": str(tmp_path / "plugin")}],
            ),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        )
        assert _refusals(task) == [(HarnessContractError, "agent.allowed_tools")]

    def test_a_clean_task_passes_every_check(self, tmp_path: Path) -> None:
        skill = tmp_path / "plugin" / "skills" / "alpha"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n", encoding="utf-8")
        task = TaskDefinition(
            task_id="clean",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code", plugins=[{"type": "local", "path": str(tmp_path / "plugin")}]),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        )
        _validate(task, environ={})

    def test_the_environ_reaches_the_plugin_check(self, tmp_path: Path) -> None:
        skill = tmp_path / "plugin" / "skills" / "alpha"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n", encoding="utf-8")
        task = TaskDefinition(
            task_id="env",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code", plugins=[{"type": "local", "path": "$PLUG"}]),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        )
        _validate(task, environ={"PLUG": str(tmp_path / "plugin")})
        with pytest.raises(PluginStagingError, match="env var likely unset"):
            _validate(task, environ={})


@pytest.mark.usefixtures("posix_host")
class TestTheLateChecksKeepTheirOrder:
    """The three groups of checks run in order: no corpus task raises an early-stop or a
    route refusal, so the gate cannot see these."""

    def _task(self, kind: str, *, armed: bool = False) -> TaskDefinition:
        return TaskDefinition(
            task_id="late",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type=kind),
            sandbox=SandboxConfig(driver="docker"),
            success_criteria=[
                _armed_criterion() if armed else {"type": "file_exists", "path": "x", "description": "x"}
            ],  # type: ignore[list-item]
            run_limits=RunLimits(stop_early_gate_threshold=0.0) if armed else None,
        )

    @pytest.fixture
    def preflight_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(cls: type[Harness], config: object, settings: Settings, harness: object) -> list[PreflightProblem]:
            del cls, config, settings, harness
            return [PreflightProblem("the harness refuses", path="agent.model")]

        for harness_cls in registry().values():
            monkeypatch.setattr(harness_cls, "preflight", classmethod(refuse))

    @pytest.mark.usefixtures("preflight_refuses")
    def test_early_stop_and_the_preflight_are_both_reported(self) -> None:
        assert _refusals(self._task("claude-code", armed=True)) == [
            (EarlyStopConfigError, "run_limits.stop_early_gate_threshold"),
            (HarnessContractError, "agent.model"),
        ]

    @pytest.mark.usefixtures("preflight_refuses")
    def test_the_route_reports_before_the_preflight(self) -> None:
        bedrock = Settings(_env_file=None, api_backend="bedrock")  # type: ignore[call-arg]
        assert [cls for cls, _ in _refusals(self._task("claude-code"), settings=bedrock)] == [
            RouteError,
            HarnessContractError,
        ]

    @pytest.mark.usefixtures("preflight_refuses")
    def test_with_the_others_clear_the_preflight_reports(self) -> None:
        with pytest.raises(HarnessContractError, match="the harness refuses") as caught:
            _validate(self._task("claude-code"), environ={})
        assert caught.value.path == "agent.model"


def _judged(driver: str) -> TaskDefinition:
    return TaskDefinition(
        task_id="judged",
        description="d",
        initial_prompt="do it",
        sandbox=SandboxConfig.model_validate({"driver": driver}),
        success_criteria=[
            {"type": "file_exists", "path": "x", "description": "x"},
            {"type": "agent_judge", "description": "j", "prompt": "p"},
        ],  # type: ignore[list-item]
    )


class TestTheAgentJudgeIsNotWarnedAbout:
    """Under docker the agent judge runs in its own container, so plan prints nothing about it."""

    @pytest.mark.parametrize("driver", ["docker", "tempdir"])
    def test_an_agent_judge_task_has_no_warning(self, driver: str) -> None:
        assert task_warnings(_judged(driver)) == ()


def _schema_checked(*schemas: str | None) -> TaskDefinition:
    return TaskDefinition(
        task_id="schema-checked",
        description="d",
        initial_prompt="do it",
        reference=ReferenceSource(directory="ref"),
        success_criteria=[
            {"type": "file_exists", "path": "x", "description": "x"},
            *({"type": "json_check", "path": "x.json", "description": "j", "json_schema": s} for s in schemas),
        ],  # type: ignore[list-item]
    )


class TestJsonSchemaWarnings:
    """A workspace ``json_schema`` is one the agent can rewrite, so plan says so."""

    def test_a_workspace_schema_warns_naming_its_criterion(self) -> None:
        assert json_schema_warnings(_schema_checked(None, "schemas/s.json")) == (
            JSON_SCHEMA_IN_WORKSPACE_WARNING.format(index=2, path="schemas/s.json"),
        )

    def test_a_reference_schema_does_not_warn(self) -> None:
        assert json_schema_warnings(_schema_checked("$REFERENCE_DIR/s.json")) == ()

    def test_a_json_check_without_a_schema_does_not_warn(self) -> None:
        assert json_schema_warnings(_schema_checked(None)) == ()


class TestHostJsonSchemas:
    """Plan refuses a ``$REFERENCE_DIR`` schema that grade would escalate on."""

    @pytest.fixture
    def task_dir(self, tmp_path: Path) -> Path:
        (tmp_path / "ref").mkdir()
        return tmp_path

    def test_a_missing_host_schema_is_refused(self, task_dir: Path) -> None:
        with pytest.raises(TaskResolutionError, match="not readable") as refused:
            validate_host_json_schemas(_schema_checked("$REFERENCE_DIR/s.json"), task_dir=task_dir)
        assert refused.value.path == "success_criteria[1].json_schema"

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            (b"\xff\xfe", "not readable"),
            (b"{not json", "not JSON"),
            (b"[1, 2]", "not a valid JSON Schema"),
            (b'{"type": 12}', "not a valid JSON Schema"),
            (b'{"$ref": "#"}', "refers to itself too deep to check"),
        ],
    )
    def test_a_broken_host_schema_is_refused(self, task_dir: Path, content: bytes, reason: str) -> None:
        (task_dir / "ref" / "s.json").write_bytes(content)
        with pytest.raises(TaskResolutionError, match=reason):
            validate_host_json_schemas(_schema_checked("$REFERENCE_DIR/s.json"), task_dir=task_dir)

    @pytest.mark.parametrize("content", ['{"type": "object"}', "true"])
    def test_a_valid_host_schema_passes(self, task_dir: Path, content: str) -> None:
        (task_dir / "ref" / "s.json").write_text(content, encoding="utf-8")
        validate_host_json_schemas(_schema_checked(None, "$REFERENCE_DIR/s.json"), task_dir=task_dir)

    def test_a_workspace_schema_is_not_read_at_plan(self, task_dir: Path) -> None:
        validate_host_json_schemas(_schema_checked("schemas/missing.json"), task_dir=task_dir)


def _compared(*reference_files: str, schema: str | None = None) -> TaskDefinition:
    return TaskDefinition(
        task_id="compared",
        description="d",
        initial_prompt="do it",
        agent=parse_agent_config(type="claude-code"),
        reference=ReferenceSource(directory="ref"),
        success_criteria=[
            {"type": "file_exists", "path": "x", "description": "x"},
            *(
                {"type": "reference_comparison", "description": "r", "agent_file": "a.py", "reference_file": name}
                for name in reference_files
            ),
            *([{"type": "json_check", "path": "x.json", "description": "j", "json_schema": schema}] if schema else []),
        ],  # type: ignore[list-item]
    )


class TestReferenceFiles:
    """Plan refuses a ``reference_file`` that grade would escalate on, with grade's own reader."""

    @pytest.fixture
    def task_dir(self, tmp_path: Path) -> Path:
        reference = tmp_path / "ref"
        reference.mkdir()
        (reference / "ok.py").write_text("x = 1\n", encoding="utf-8")
        return tmp_path

    @pytest.mark.parametrize(
        ("name", "content", "reason"),
        [
            ("missing.py", None, "could not be read from the task's reference directory"),
            ("empty.py", b"", "is empty: empty.py"),
            ("bad.py", b"def f(:\n", "'bad.py' is not valid Python"),
            ("latin.py", b"x = '\xe9'\n", "could not be read from the task's reference directory: 'utf-8' codec"),
        ],
        ids=["missing", "empty", "not-python", "not-utf8"],
    )
    def test_a_bad_reference_file_is_refused_with_its_path(
        self, task_dir: Path, name: str, content: bytes | None, reason: str
    ) -> None:
        if content is not None:
            (task_dir / "ref" / name).write_bytes(content)
        with pytest.raises(TaskResolutionError, match=reason) as refused:
            validate_reference_files(_compared("ok.py", name), task_dir=task_dir)
        assert refused.value.path == "success_criteria[2].reference_file"

    @pytest.mark.parametrize("state", ["missing", "empty", "only-a-directory"])
    def test_a_reference_with_no_file_is_refused(self, tmp_path: Path, state: str) -> None:
        if state != "missing":
            (tmp_path / "ref").mkdir()
        if state == "only-a-directory":
            (tmp_path / "ref" / "sub").mkdir()
        task = _mounting(driver="tempdir").model_copy(update={"reference": ReferenceSource(directory="ref")})
        with pytest.raises(TaskResolutionError, match=r"holds no file at .*: it is missing or empty") as refused:
            validate_reference_files(task, task_dir=tmp_path)
        assert refused.value.path == "reference.directory"

    def test_a_reference_of_binary_fixtures_is_accepted(self, tmp_path: Path) -> None:
        """A judge reads only text, but a `run_command` may read any file through `$REFERENCE_DIR`."""
        (tmp_path / "ref" / "data").mkdir(parents=True)
        (tmp_path / "ref" / "data" / "blob.bin").write_bytes(b"\xff\x00\xfe")
        task = _mounting(driver="tempdir").model_copy(update={"reference": ReferenceSource(directory="ref")})
        validate_reference_files(task, task_dir=tmp_path)

    @staticmethod
    def _judging(task_dir: Path, count: int, **judge: Any) -> TaskDefinition:
        (task_dir / "ref").mkdir()
        for number in range(count):
            (task_dir / "ref" / f"{number:03}.txt").write_text("x", encoding="utf-8")
        criterion = {"type": "llm_judge", "description": "j", "prompt": "p", **judge}
        return factories.task(reference=ReferenceSource(directory="ref"), success_criteria=[criterion])

    @pytest.mark.parametrize("kind", ["llm_judge", "agent_judge"])
    def test_a_judge_takes_200_reference_files_and_not_201(self, tmp_path: Path, kind: str) -> None:
        validate_reference_files(self._judging(tmp_path, 200, type=kind), task_dir=tmp_path)
        (tmp_path / "ref" / "one_more.txt").write_text("x", encoding="utf-8")
        over = factories.task(
            reference=ReferenceSource(directory="ref"),
            success_criteria=[{"type": kind, "description": "j", "prompt": "p"}],
        )
        with pytest.raises(TaskResolutionError, match=r"more than 200 text files .*one_more\.txt") as refused:
            validate_reference_files(over, task_dir=tmp_path)
        assert refused.value.path == "reference.directory"

    def test_a_judge_takes_2_mib_of_reference_and_not_one_byte_more(self, tmp_path: Path) -> None:
        task = self._judging(tmp_path, 0)
        big = tmp_path / "ref" / "big.txt"
        big.write_text("x" * 2 * 1024 * 1024, encoding="utf-8")
        validate_reference_files(task, task_dir=tmp_path)
        big.write_text("x" * (2 * 1024 * 1024 + 1), encoding="utf-8")
        with pytest.raises(TaskResolutionError, match=r"2097152 bytes of text .*big\.txt"):
            validate_reference_files(task, task_dir=tmp_path)

    @pytest.mark.parametrize("judge", [{"enabled": False}, {"include_reference": False}], ids=["disabled", "excluded"])
    def test_a_judge_that_gets_no_reference_does_not_limit_it(self, tmp_path: Path, judge: dict[str, Any]) -> None:
        validate_reference_files(self._judging(tmp_path, 201, **judge), task_dir=tmp_path)

    @pytest.mark.parametrize("kind", ["llm_judge", "agent_judge"])
    def test_a_judge_file_that_is_not_text_is_refused_with_its_path(self, tmp_path: Path, kind: str) -> None:
        """The entry can be outside the reference, where the walk of the reference does not go."""
        (tmp_path / "shared.md").write_bytes(b"\xff\xfe\x00")
        judge = {"type": kind, "include_reference": False, "files": ["$REFERENCE_DIR/../shared.md"]}
        task = self._judging(tmp_path, 1, **judge)
        with pytest.raises(TaskResolutionError, match=r"shared\.md cannot be read") as refused:
            validate_reference_files(task, task_dir=tmp_path)
        assert refused.value.path == "success_criteria[0].files"

    @pytest.mark.parametrize(
        "judge",
        [
            {"files": ["$REFERENCE_DIR/absent.md"]},
            {"files": ["blob.bin"]},
            {"files": ["$REFERENCE_DIR/../blob.bin"], "enabled": False},
        ],
        ids=["missing", "in the workspace", "disabled"],
    )
    def test_a_judge_file_that_no_grade_refuses_passes(self, tmp_path: Path, judge: dict[str, Any]) -> None:
        (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")
        validate_reference_files(self._judging(tmp_path, 1, **judge), task_dir=tmp_path)

    def test_one_compile_walks_a_judge_reference_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        task = self._judging(tmp_path, 1)
        walked: list[Path] = []
        walk = checks.iter_reference_files

        def recording_walk(reference_dir: Path, *args: Any, **kwargs: Any) -> Any:
            walked.append(reference_dir)
            return walk(reference_dir, *args, **kwargs)

        monkeypatch.setattr(checks, "iter_reference_files", recording_walk)
        checked: set[tuple[Path, ReferenceLimits]] = set()
        for _ in range(2):
            validate_reference_files(task, task_dir=tmp_path, checked=checked)
        assert walked == [tmp_path / "ref"]

    def test_a_refused_reference_is_refused_for_each_task(self, tmp_path: Path) -> None:
        task = self._judging(tmp_path, 201)
        checked: set[tuple[Path, ReferenceLimits]] = set()
        for _ in range(2):
            with pytest.raises(TaskResolutionError, match="more than 200 text files"):
                validate_reference_files(task, task_dir=tmp_path, checked=checked)

    @staticmethod
    def _judges(*judges: dict[str, Any]) -> TaskDefinition:
        criteria = [{"type": "agent_judge", "description": "j", "prompt": "p", **judge} for judge in judges]
        return factories.task(reference=ReferenceSource(directory="ref"), success_criteria=criteria)

    @pytest.mark.parametrize(
        ("low", "limit"), [({"max_reference_files": 150}, 150), ({"type": "llm_judge"}, 200)], ids=["agent", "llm"]
    )
    @pytest.mark.parametrize("position", [0, 1])
    @pytest.mark.parametrize("shared", [False, True], ids=["one task", "two tasks"])
    def test_a_raised_limit_does_not_hide_a_lower_one(
        self, tmp_path: Path, low: dict[str, Any], limit: int, position: int, shared: bool
    ) -> None:
        self._judging(tmp_path, 201)
        judges = [{"max_reference_files": 300}]
        judges.insert(position, low)
        checked: set[tuple[Path, ReferenceLimits]] = set()
        refused = []
        for task in [self._judges(judge) for judge in judges] if shared else [self._judges(*judges)]:
            try:
                validate_reference_files(task, task_dir=tmp_path, checked=checked)
            except TaskResolutionError as error:
                refused.append(str(error))
        assert len(refused) == 1
        assert refused[0].startswith(f"success_criteria[{0 if shared else position}]: ")
        assert f"more than {limit} text files" in refused[0]
        assert "raise max_reference_files (at most 1000) or max_reference_bytes (at most 16777216)" in refused[0]

    @pytest.mark.parametrize(
        ("files", "size", "raised", "other"),
        [
            (201, 1, {"max_reference_files": 201}, {"max_reference_bytes": 3_000_000}),
            (1, 2_097_153, {"max_reference_bytes": 2_097_153}, {"max_reference_files": 300}),
        ],
        ids=["files", "bytes"],
    )
    def test_each_field_raises_its_own_limit(
        self, tmp_path: Path, files: int, size: int, raised: dict[str, Any], other: dict[str, Any]
    ) -> None:
        (tmp_path / "ref").mkdir()
        for number in range(files):
            (tmp_path / "ref" / f"{number:03}.txt").write_text("x" * size, encoding="utf-8")
        validate_reference_files(self._judges(raised), task_dir=tmp_path)
        with pytest.raises(TaskResolutionError, match="so a judge cannot get all of it"):
            validate_reference_files(self._judges(other), task_dir=tmp_path)

    def test_two_limits_name_a_skipped_file_once(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        self._judging(tmp_path, 1)
        (tmp_path / "ref" / "blob.bin").write_bytes(b"\xff\xfe\x00")
        validate_reference_files(self._judges({}, {"max_reference_files": 300}), task_dir=tmp_path)
        assert len([record for record in caplog.records if "blob.bin" in record.getMessage()]) == 1

    def test_each_reference_names_its_own_skipped_files(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        checked: set[tuple[Path, ReferenceLimits]] = set()
        for name in ("one", "two"):
            (tmp_path / name).mkdir()
            task = self._judging(tmp_path / name, 1)
            (tmp_path / name / "ref" / f"{name}.bin").write_bytes(b"\xff\xfe\x00")
            validate_reference_files(task, task_dir=tmp_path / name, checked=checked)
        assert [("one.bin" in r.getMessage(), "two.bin" in r.getMessage()) for r in caplog.records] == [
            (True, False),
            (False, True),
        ]

    def test_a_symlink_out_of_the_reference_is_refused(self, task_dir: Path) -> None:
        (task_dir / "secret.py").write_text("x = 1\n", encoding="utf-8")
        (task_dir / "ref" / "link.py").symlink_to(task_dir / "secret.py")
        with pytest.raises(TaskResolutionError, match=r"escapes the reference directory: link\.py"):
            validate_reference_files(_compared("link.py"), task_dir=task_dir)

    def test_a_directory_is_refused_as_unreadable(self, task_dir: Path) -> None:
        (task_dir / "ref" / "pkg").mkdir()
        with pytest.raises(TaskResolutionError, match="'pkg' could not be read"):
            validate_reference_files(_compared("pkg"), task_dir=task_dir)

    def test_a_missing_reference_directory_names_the_path_it_tried(self, tmp_path: Path) -> None:
        with pytest.raises(
            TaskResolutionError, match=rf"holds no file at {re.escape(str(tmp_path / 'ref'))}: it is missing"
        ):
            validate_reference_files(_compared("ok.py"), task_dir=tmp_path)

    def test_a_valid_reference_file_passes(self, task_dir: Path) -> None:
        validate_reference_files(_compared("ok.py"), task_dir=task_dir)

    def test_the_pass_reports_it_beside_a_host_schema_in_check_order(self, task_dir: Path) -> None:
        compared = _compared("missing.py", schema="$REFERENCE_DIR/s.json")
        with pytest.raises(TaskResolutionError) as refused:
            validate_resolved_task(
                compared,
                task_dir=task_dir,
                environ={},
                settings=Settings(anthropic_api_key="test-key"),
                harness_cls=harness_class_of(compared),
                contract=factories.class_contract(compared),
            )
        assert [getattr(e, "path", None) for e in refused.value.errors] == [
            "success_criteria[2].json_schema",
            "success_criteria[1].reference_file",
        ]


def test_compile_plan_refuses_a_missing_host_json_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wiring: the refusal is a plan error, before a paid run."""
    (tmp_path / "ref").mkdir()
    (tmp_path / "ref" / "other.json").write_text("{}", encoding="utf-8")
    task_file = tmp_path / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\nreference: {directory: ref}\n"
        + "success_criteria: [{type: json_check, path: x.json, description: j, json_schema: $REFERENCE_DIR/s.json}]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        [task_file],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=tmp_path),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="schemas",
        created_at=datetime(2026, 3, 8, tzinfo=UTC),
    )
    assert isinstance(result, PlanErrors)
    [error] = result.errors
    assert (error.error, error.path) == ("TaskResolutionError", "success_criteria[0].json_schema")


class TestRunLimitWarnings:
    def _task(self, run_limits: RunLimits | None) -> TaskDefinition:
        return TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
            run_limits=run_limits,
        )

    def test_a_task_timeout_above_the_turn_timeout_warns(self) -> None:
        warnings = run_limit_warnings(self._task(RunLimits(task_timeout=600, turn_timeout=300)))
        assert len(warnings) == 1
        assert "run_limits.task_timeout (600s)" in warnings[0]
        assert "run_limits.turn_timeout (300s)" in warnings[0]
        assert INEFFECTIVE_TASK_TIMEOUT_WARNING in warnings[0]

    def test_equal_timeouts_do_not_warn(self) -> None:
        assert run_limit_warnings(self._task(RunLimits(task_timeout=300, turn_timeout=300))) == ()

    def test_a_smaller_task_timeout_does_not_warn(self) -> None:
        assert run_limit_warnings(self._task(RunLimits(task_timeout=100, turn_timeout=300))) == ()

    def test_no_run_limits_does_not_warn(self) -> None:
        assert run_limit_warnings(self._task(None)) == ()

    @pytest.mark.parametrize("limits", [RunLimits(task_timeout=600), RunLimits(turn_timeout=300)])
    def test_one_timeout_alone_does_not_warn(self, limits: RunLimits) -> None:
        assert run_limit_warnings(self._task(limits)) == ()

    def test_a_warning_is_never_a_refusal(self) -> None:
        """It returns strings; nothing here raises."""
        assert isinstance(run_limit_warnings(self._task(RunLimits(task_timeout=600, turn_timeout=300))), tuple)


class TestTaskLevelAgentIgnorePatterns:
    """Only an ``agent_judge`` criterion's ``agent:`` block reads ``ignore_patterns``."""

    @staticmethod
    def _task(ignore_patterns: list[str]) -> TaskDefinition:
        return TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code", ignore_patterns=ignore_patterns),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
        )

    def test_a_task_level_agent_ignore_patterns_is_refused(self) -> None:
        with pytest.raises(TaskResolutionError, match=r"use sandbox\.ignore_patterns for the template copy") as caught:
            _validate(self._task(["*.log"]), environ={})
        assert caught.value.path == "agent.ignore_patterns"

    def test_an_empty_agent_ignore_patterns_is_accepted(self) -> None:
        _validate(self._task([]), environ={})

    def test_compile_plan_reports_the_refusal_with_its_layer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "t.yaml").write_text(
            "task_id: t\ndescription: d\ninitial_prompt: go\n"
            + "agent: {type: claude-code, ignore_patterns: ['*.log']}\n"
            + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        experiment, default_experiment = load_experiments(None, environ={})
        result = compile_plan(
            [Path("t.yaml")],
            experiment=experiment,
            default_experiment=default_experiment,
            options=PlanOptions(environ={}, cwd=tmp_path),
            settings=Settings(anthropic_api_key="test-key"),
            run_id="ignore",
            created_at=datetime(2026, 3, 7, tzinfo=UTC),
        )
        assert isinstance(result, PlanErrors)
        [error] = result.errors
        assert (error.error, error.path, error.layer) == ("TaskResolutionError", "agent.ignore_patterns", "task")


@pytest.mark.usefixtures("posix_host")
class TestAnUnknownKindIsReportedOnce:
    """The registration is the one check that refuses an unset or unregistered kind."""

    @staticmethod
    def _vanished(*, armed: bool) -> TaskDefinition:
        task = TaskDefinition(
            task_id="vanished",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig(driver="docker"),
            success_criteria=[
                _armed_criterion() if armed else {"type": "file_exists", "path": "x", "description": "x"}
            ],  # type: ignore[list-item]
        )
        assert task.agent is not None
        return task.model_copy(update={"agent": task.agent.model_copy(update={"type": "vanishing-agent"})})

    @pytest.mark.parametrize("armed", [True, False])
    def test_an_unregistered_kind_is_one_refusal(self, armed: bool) -> None:
        with pytest.raises(HarnessContractError, match=r"^The plan requires a registered agent type") as raised:
            _validate(self._vanished(armed=armed), environ={})
        assert raised.value.path == "agent.type"
        assert raised.value.errors == ()

    def test_no_kind_at_all_is_one_refusal(self) -> None:
        task = self._vanished(armed=True).model_copy(update={"agent": None})
        with pytest.raises(HarnessContractError, match=r"^The plan requires an agent block"):
            _validate(task, environ={})

    def test_the_route_still_runs_after_a_failed_registration(self) -> None:
        bedrock = Settings(_env_file=None, api_backend="bedrock")  # type: ignore[call-arg]
        assert _refusals(self._vanished(armed=False), settings=bedrock) == [
            (HarnessContractError, "agent.type"),
            (RouteError, None),
        ]

    def test_a_judge_kind_and_an_early_stop_are_both_reported(self) -> None:
        task = TaskDefinition(
            task_id="judged",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[
                _armed_criterion(),  # type: ignore[list-item]
                {"type": "agent_judge", "description": "j", "prompt": "p", "agent": {"type": "codex"}},  # type: ignore[list-item]
            ],
            run_limits=RunLimits(stop_early_gate_threshold=0.0),
        )
        assert _refusals(task) == [
            (TaskResolutionError, "success_criteria[1].agent.type"),
            (EarlyStopConfigError, "run_limits.stop_early_gate_threshold"),
        ]


class TestAnAgentJudgeNeedsAKindThatHostsItsTool:
    """`agent_judge` on a kind whose `in_process_tools` answers ``None`` is refused at `plan` (arch#judges)."""

    @staticmethod
    def _task(kind: str, **agent: Any) -> TaskDefinition:
        return TaskDefinition(
            task_id="judged",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[
                {"type": "file_exists", "path": "x", "description": "x"},  # type: ignore[list-item]
                {  # type: ignore[list-item]
                    "type": "agent_judge",
                    "description": "judge",
                    "prompt": "grade",
                    "agent": {"type": kind, **agent},
                },
            ],
        )

    @pytest.mark.parametrize("kind", ["none", "codex", "opencode", "pi", "antigravity"])
    def test_a_kind_without_the_hook_is_refused_naming_the_criterion(self, kind: str) -> None:
        with pytest.raises(TaskResolutionError) as caught:
            _validate(self._task(kind), environ={})
        assert f"agent_judge on agent.type {kind!r}: this harness cannot host the submit_verdict tool" in str(
            caught.value
        )
        assert "only a harness that hosts in-process tools can" in str(caught.value)
        assert caught.value.path == "success_criteria[1].agent.type"

    def test_the_claude_kind_resolves(self) -> None:
        _validate(self._task("claude-code"), environ={})

    @pytest.mark.parametrize("field", ["allowed_tools", "disallowed_tools"])
    def test_an_unknown_tool_name_in_the_judge_list_is_refused_naming_the_criterion(self, field: str) -> None:
        """The judge's list is the set it is offered, so a typo would silently take a tool away."""
        with pytest.raises(TaskResolutionError) as caught:
            _validate(self._task("claude-code", **{field: ["Read", "Grpe"]}), environ={})
        assert f"success_criteria[1].agent.{field} names unknown tool(s) ['Grpe']" in str(caught.value)
        assert "did you mean 'Grep'?" in str(caught.value)
        assert caught.value.path == f"success_criteria[1].agent.{field}"

    def test_a_judge_list_of_rules_and_mcp_names_resolves(self) -> None:
        _validate(self._task("claude-code", allowed_tools=["Bash(git:*)", "mcp__srv__x"]), environ={})


_AGENT_JUDGE: dict[str, Any] = {"type": "agent_judge", "agent": {"type": "claude-code"}}


class TestALiteLLMJudgeRouteRefusesAnAgentJudge:
    """`route: litellm` reaches only `llm_judge`; an enabled `agent_judge` is refused."""

    @staticmethod
    def _task(judge: dict[str, Any], *, route: str = "litellm") -> TaskDefinition:
        return TaskDefinition(
            task_id="routed",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig(driver="tempdir"),
            success_criteria=[
                {"type": "file_exists", "path": "x", "description": "x"},  # type: ignore[list-item]
                {"description": "judge", "prompt": "grade", **judge},  # type: ignore[list-item]
            ],
            checker_context={"api_route": {"route": route, "model": "m"}},  # type: ignore[arg-type]
        )

    def test_an_enabled_agent_judge_is_refused(self) -> None:
        with pytest.raises(TaskResolutionError) as caught:
            _validate(self._task(_AGENT_JUDGE), environ={})
        assert "agent_judge" in str(caught.value)
        assert "remove or disable the agent_judge criterion" in str(caught.value)
        assert caught.value.path == "checker_context.api_route.route"

    def test_a_disabled_agent_judge_resolves(self) -> None:
        _validate(self._task({**_AGENT_JUDGE, "enabled": False}), environ={})

    def test_an_llm_judge_alone_resolves(self) -> None:
        _validate(self._task({"type": "llm_judge"}), environ={})

    def test_a_bedrock_route_is_not_refused_by_this_check(self) -> None:
        checks.validate_judge_route(self._task(_AGENT_JUDGE, route="bedrock"))

    def test_a_task_without_a_route_is_not_refused(self) -> None:
        task = self._task(_AGENT_JUDGE).model_copy(update={"checker_context": None})
        checks.validate_judge_route(task)


class TestCliCalledNeedsARecorder:
    """A `cli_called` reads the recorder; `plan` refuses one that nothing records."""

    @staticmethod
    def _task(*, recorded: list[str] | None, tool: str | None) -> TaskDefinition:
        criterion: dict[str, Any] = {"type": "cli_called", "description": "c", "verb": "projects list"}
        if tool is not None:
            criterion["tool"] = tool
        sandbox: dict[str, Any] = {"driver": "tempdir"}
        if recorded is not None:
            sandbox["record_cli"] = [{"tool": name} for name in recorded]
        return TaskDefinition(
            task_id="recorded",
            description="d",
            initial_prompt="do it",
            agent=parse_agent_config(type="claude-code"),
            sandbox=SandboxConfig.model_validate(sandbox),
            success_criteria=[criterion],  # type: ignore[list-item]
        )

    @pytest.mark.parametrize("recorded", [None, []])
    def test_a_task_that_records_no_cli_is_refused(self, recorded: list[str] | None) -> None:
        with pytest.raises(TaskResolutionError) as caught:
            _validate(self._task(recorded=recorded, tool="uip"), environ={})
        assert "records no CLI" in str(caught.value)
        assert "a max_count bound would pass on nothing" in str(caught.value)
        assert caught.value.path == "success_criteria[0]"

    def test_a_tool_that_is_not_recorded_is_refused(self) -> None:
        with pytest.raises(TaskResolutionError) as caught:
            _validate(self._task(recorded=["uip"], tool="git"), environ={})
        assert "'git'" in str(caught.value)
        assert "['uip']" in str(caught.value)
        assert caught.value.path == "success_criteria[0].tool"

    def test_a_recorded_tool_resolves(self) -> None:
        _validate(self._task(recorded=["uip"], tool="uip"), environ={})

    def test_no_tool_under_a_recorder_resolves(self) -> None:
        _validate(self._task(recorded=["uip"], tool=None), environ={})


def _mounting(*mounts: str, driver: str = "docker") -> TaskDefinition:
    return TaskDefinition(
        task_id="mounting",
        description="d",
        initial_prompt="do it",
        sandbox=SandboxConfig.model_validate({"driver": driver, "docker": {"extra_mounts": list(mounts)}}),
        success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
    )


class TestTheDriverHost:
    """The docker driver needs a POSIX host (ADR 0010#docker-needs-a-posix)."""

    def test_docker_on_a_host_without_posix_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        with pytest.raises(TaskResolutionError) as refused:
            checks.validate_driver_host(_mounting())
        assert refused.value.path == "sandbox.driver"
        assert "Linux or macOS" in str(refused.value)

    def test_tempdir_on_a_host_without_posix_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        checks.validate_driver_host(_mounting(driver="tempdir"))

    def test_docker_on_a_posix_host_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", True)
        checks.validate_driver_host(_mounting())

    def test_the_driver_refusal_is_first_and_the_other_checks_still_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        assert _refusals(_mounting()) == [(TaskResolutionError, "sandbox.driver"), (HarnessContractError, "agent.type")]

    def test_a_plan_for_another_host_does_not_check_the_driver_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host, "POSIX", False)
        assert _refusals(_mounting(), for_this_host=False) == [(HarnessContractError, "agent.type")]


class TestMountSourcesAndTheTaskDirectory:
    """The task directory holds the grading material: no docker mount may reach it (arch#two-environments-per-task)."""

    @pytest.fixture
    def task_dir(self, tmp_path: Path) -> Path:
        directory = tmp_path / "repo" / "tasks" / "t"
        (directory / "reference").mkdir(parents=True)
        return directory

    @pytest.mark.parametrize("source", ["{t}", "{t}/reference", "{t}/.."])
    def test_a_source_that_overlaps_the_task_directory_is_refused(self, task_dir: Path, source: str) -> None:
        task = _mounting(f"{source.format(t=task_dir)}:/data")
        with pytest.raises(TaskResolutionError) as refused:
            checks.validate_mount_sources(task, task_dir=task_dir, environ={})
        assert refused.value.path == "sandbox.docker.extra_mounts"
        assert "extra_mounts[0]" in str(refused.value)
        assert f"({task_dir.resolve()})" in str(refused.value)

    @POSIX_MOUNT_SOURCE
    @pytest.mark.parametrize("source", ["$TASKS_HOME", "~/repo/tasks/t"])
    def test_the_refusal_expands_a_variable_and_the_home(
        self, task_dir: Path, tmp_path: Path, source: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        with pytest.raises(TaskResolutionError):
            checks.validate_mount_sources(
                _mounting(f"{source}:/data"), task_dir=task_dir, environ={"TASKS_HOME": str(task_dir)}
            )

    def test_a_reference_outside_the_task_directory_is_guarded(self, task_dir: Path, tmp_path: Path) -> None:
        shared = tmp_path / "shared_ref"
        shared.mkdir()
        task = _mounting(f"{shared}:/data").model_copy(
            update={"reference": ReferenceSource(directory="../../../shared_ref")}
        )
        with pytest.raises(TaskResolutionError):
            checks.validate_mount_sources(task, task_dir=task_dir, environ={})

    def test_a_schema_named_through_reference_dir_dot_dot_is_guarded(self, task_dir: Path, tmp_path: Path) -> None:
        shared = tmp_path / "repo" / "tasks" / "x"
        shared.mkdir()
        schema = "$REFERENCE_DIR/../../x/s.json"
        criterion = {"type": "json_check", "path": "o.json", "json_schema": schema, "description": "d"}
        task = _mounting(f"{shared}:/data").model_copy(
            update={
                "reference": ReferenceSource(directory="reference"),
                "success_criteria": [JsonCheckCriterion.model_validate(criterion)],
            }
        )
        assert real_path(shared / "s.json") in material.grading_paths(task, task_dir=task_dir)
        with pytest.raises(TaskResolutionError) as refused:
            checks.validate_mount_sources(task, task_dir=task_dir, environ={})
        assert str(real_path(shared / "s.json")) in str(refused.value)

    def test_a_judge_file_through_reference_dir_is_guarded(self, task_dir: Path, tmp_path: Path) -> None:
        rubric = tmp_path / "rubrics" / "r.md"
        task = _mounting().model_copy(
            update={
                "reference": ReferenceSource(directory="reference"),
                "success_criteria": [
                    LLMJudgeCriterion(description="d", prompt="p", files=["$REFERENCE_DIR/../../../../rubrics/r.md"])
                ],
            }
        )
        assert real_path(rubric) in material.grading_paths(task, task_dir=task_dir)

    def test_a_dataset_file_is_guarded(self, task_dir: Path, tmp_path: Path) -> None:
        rows = tmp_path / "data" / "rows.jsonl"
        rows.parent.mkdir()
        rows.write_text("{}\n", encoding="utf-8")
        task = _mounting(f"{rows.parent}:/data").model_copy(update={"dataset": Dataset(paths=[str(rows)])})
        with pytest.raises(TaskResolutionError):
            checks.validate_mount_sources(task, task_dir=task_dir, environ={})

    def test_a_symlink_to_the_task_directory_is_refused(self, task_dir: Path, tmp_path: Path) -> None:
        link = tmp_path / "innocent"
        link.symlink_to(task_dir)
        with pytest.raises(TaskResolutionError):
            checks.validate_mount_sources(_mounting(f"{link}:/data"), task_dir=task_dir, environ={})

    def test_an_unrelated_directory_passes(self, task_dir: Path, tmp_path: Path) -> None:
        (tmp_path / "data").mkdir()
        checks.validate_mount_sources(_mounting(f"{tmp_path / 'data'}:/data"), task_dir=task_dir, environ={})

    @pytest.mark.parametrize("mount", ["/does/not/exist:/data", "no-destination"])
    def test_a_missing_or_malformed_entry_is_left_to_execute(self, task_dir: Path, mount: str) -> None:
        checks.validate_mount_sources(_mounting(mount), task_dir=task_dir, environ={})

    def test_a_tempdir_driver_skips_both_checks(self, task_dir: Path) -> None:
        task = _mounting(f"{task_dir}:/data", driver="tempdir")
        checks.validate_mount_sources(task, task_dir=task_dir, environ={})
        assert checks.mount_warnings(task) == ()


def _staging(
    task_dir: Path,
    *,
    dockerfile: Path | None = None,
    templates: tuple[Path, ...] = (),
    driver: str = "docker",
    reference: str | None = "reference",
    criteria: list[dict[str, Any]] | None = None,
    dataset: Dataset | None = None,
) -> TaskDefinition:
    """A task whose build context and template sources are already absolute, as load leaves them."""
    sandbox: dict[str, Any] = {"driver": driver, "docker": {"dockerfile_path": str(dockerfile) if dockerfile else None}}
    if templates:
        sandbox["template_sources"] = [{"type": "template_dir", "path": str(path)} for path in templates]
    return TaskDefinition(
        task_id="staging",
        description="d",
        initial_prompt="do it",
        sandbox=SandboxConfig.model_validate(sandbox),
        reference=ReferenceSource(directory=reference) if reference is not None else None,
        dataset=dataset,
        success_criteria=criteria or [{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[arg-type]
    )


def _file(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _reference_dot_staging(task_dir: Path, staged: str, criterion: dict[str, Any]) -> TaskDefinition:
    """A ``directory: .`` task that stages ``<t>/solution`` as a template or as a build context."""
    dockerfile = _file(task_dir / "solution" / "Dockerfile", "FROM x\n") if staged == "build-context" else None
    templates = (task_dir / "solution",) if staged == "template" else ()
    return _staging(task_dir, dockerfile=dockerfile, templates=templates, reference=".", criteria=[criterion])


class TestBuildContextAndTemplates:
    """Neither the image a Dockerfile builds nor the template the workspace is built from may hold
    the grading material (ADR 0014#build-context-template-material)."""

    @pytest.fixture
    def task_dir(self, tmp_path: Path) -> Path:
        directory = tmp_path / "repo" / "tasks" / "t"
        _file(directory / "reference" / "solution.py")
        return directory

    @pytest.mark.parametrize(
        ("dockerfile", "held"),
        [
            ("{t}/Dockerfile", "{t}"),
            ("{t}/reference/Dockerfile", "{t}/reference"),
            ("{t}/reference/env/Dockerfile", "{t}/reference"),
            ("{repo}/data/Dockerfile", "{repo}/data/rows.jsonl"),
        ],
        ids=["context-is-the-task-dir", "context-is-the-reference", "context-inside-the-reference", "holds-a-dataset"],
    )
    def test_a_build_context_that_reaches_the_grading_material_is_refused(
        self, task_dir: Path, dockerfile: str, held: str
    ) -> None:
        repo = task_dir.parent.parent
        rows = _file(repo / "data" / "rows.jsonl", "{}\n")
        path = _file(Path(dockerfile.format(t=task_dir, repo=repo)), "FROM x\n")
        task = _staging(task_dir, dockerfile=path, dataset=Dataset(paths=[str(rows)]))
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(task, task_dir=task_dir)
        assert refused.value.path == "sandbox.docker.dockerfile_path"
        assert f"sandbox.docker.dockerfile_path {str(path)!r}" in str(refused.value)
        assert f"({Path(held.format(t=task_dir, repo=repo)).resolve()})" in str(refused.value)

    @pytest.mark.parametrize(
        ("template", "reference", "held"),
        [
            ("{t}", "reference", "{t}"),
            ("{repo}/shared", "../../shared/ref", "{repo}/shared/ref"),
            ("{repo}/rubrics", "reference", "{repo}/rubrics/r.md"),
            ("{repo}/data", "reference", "{repo}/data/rows.jsonl"),
            ("{repo}/tasks", ".", "{t}"),
            ("{t}/data", ".", "{t}/data/rows.jsonl"),
            ("{repo}/tasks", "..", "{repo}/tasks"),
            ("{t}/data", "..", "{t}/data/rows.jsonl"),
        ],
        ids=[
            "template-is-the-task-dir",
            "template-holds-the-reference",
            "holds-a-judge-file",
            "holds-a-dataset",
            "reference-dot-held",
            "reference-dot-holds-a-dataset",
            "reference-dotdot-is-the-template",
            "reference-dotdot-holds-a-dataset",
        ],
    )
    def test_a_template_that_holds_the_grading_material_is_refused(
        self, task_dir: Path, template: str, reference: str, held: str
    ) -> None:
        repo = task_dir.parent.parent
        _file(repo / "shared" / "ref" / "solution.py")
        _file(repo / "rubrics" / "r.md")
        rows = _file(repo / "data" / "rows.jsonl", "{}\n")
        inner = _file(task_dir / "data" / "rows.jsonl", "{}\n")
        judge = {
            "type": "llm_judge",
            "description": "d",
            "prompt": "p",
            "files": ["$REFERENCE_DIR/../../../rubrics/r.md"],
        }
        task = _staging(
            task_dir,
            templates=(Path(template.format(t=task_dir, repo=repo)),),
            reference=reference,
            criteria=[judge],
            dataset=Dataset(paths=[str(rows), str(inner)]),
        )
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(task, task_dir=task_dir)
        assert refused.value.path == "sandbox.template_sources"
        assert "sandbox.template_sources[0]" in str(refused.value)
        assert f"({Path(held.format(t=task_dir, repo=repo)).resolve()})" in str(refused.value)

    @pytest.mark.parametrize("staged", ["template", "build-context"])
    def test_a_reference_dot_reference_file_is_grading_material(self, task_dir: Path, staged: str) -> None:
        held = _file(task_dir / "solution" / "main.py")
        compare = {"type": "reference_comparison", "agent_file": "m.py", "reference_file": "solution/main.py"}
        task = _reference_dot_staging(task_dir, staged, {**compare, "description": "d"})
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(task, task_dir=task_dir)
        assert f"({held.resolve()})" in str(refused.value)

    @pytest.mark.parametrize("staged", ["template", "build-context"])
    def test_a_registered_type_s_own_reference_file_is_grading_material(self, task_dir: Path, staged: str) -> None:
        """`BaseSuccessCriterion.host_files` names it, so a type outside the core is guarded too."""
        pytest.importorskip("coder_eval_uipath")
        held = _file(task_dir / "solution" / "evals.json", "{}")
        uipath = {"type": "uipath_eval", "agent_name": "a", "eval_set": "solution/evals.json", "thresholds": {}}
        task = _reference_dot_staging(task_dir, staged, {**uipath, "description": "d"})
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(task, task_dir=task_dir)
        assert f"({held.resolve()})" in str(refused.value)

    @pytest.mark.parametrize("staged", ["template", "build-context"])
    def test_a_script_a_command_runs_from_the_reference_is_not_grading_material(
        self, task_dir: Path, staged: str
    ) -> None:
        _file(task_dir / "solution" / "evaluate.py")
        command = {"type": "run_command", "command": "python3 $REFERENCE_DIR/solution/evaluate.py", "description": "d"}
        material.validate_build_and_template_sources(
            _reference_dot_staging(task_dir, staged, command), task_dir=task_dir
        )

    def test_the_refusal_names_the_index_of_the_template(self, task_dir: Path) -> None:
        start = task_dir.parent / "_shared" / "start"
        start.mkdir(parents=True)
        task = _staging(task_dir, templates=(start, task_dir))
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(task, task_dir=task_dir)
        assert str(refused.value).startswith(f"sandbox.template_sources[1] {str(task_dir)!r} holds")

    @pytest.mark.parametrize(
        ("template", "reference"),
        [
            ("{t}/reference", "reference"),
            ("{t}/reference/start", "reference"),
            ("{tasks}/_shared/mock_template", "reference"),
            ("{t}/fixtures", "."),
        ],
        ids=["template-is-the-reference", "template-inside-the-reference", "template-beside-the-task", "reference-dot"],
    )
    def test_a_template_the_corpus_uses_passes(self, task_dir: Path, template: str, reference: str) -> None:
        path = Path(template.format(t=task_dir, tasks=task_dir.parent))
        path.mkdir(parents=True, exist_ok=True)
        task = _staging(task_dir, templates=(path,), reference=reference)
        material.validate_build_and_template_sources(task, task_dir=task_dir)

    def test_a_template_that_is_the_reference_passes_with_a_schema_inside_it(self, task_dir: Path) -> None:
        _file(task_dir / "reference" / "schema.json", "{}")
        schema = {
            "type": "json_check",
            "path": "o.json",
            "json_schema": "$REFERENCE_DIR/schema.json",
            "description": "d",
        }
        task = _staging(task_dir, templates=(task_dir / "reference",), criteria=[schema])
        material.validate_build_and_template_sources(task, task_dir=task_dir)

    def test_a_build_context_that_holds_the_task_directory_is_refused_with_no_reference(self, task_dir: Path) -> None:
        dockerfile = _file(task_dir.parent.parent / "Dockerfile", "FROM x\n")
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(
                _staging(task_dir, dockerfile=dockerfile, reference=None), task_dir=task_dir
            )
        assert f"({task_dir.resolve()})" in str(refused.value)

    @pytest.mark.parametrize("reference", [None, "../../shared/ref"], ids=["no-reference", "reference-outside"])
    def test_a_template_that_holds_only_the_task_directory_passes(self, task_dir: Path, reference: str | None) -> None:
        task = _staging(task_dir, templates=(task_dir.parent,), reference=reference)
        material.validate_build_and_template_sources(task, task_dir=task_dir)

    def test_a_build_context_inside_the_task_directory_passes(self, task_dir: Path) -> None:
        dockerfile = _file(task_dir / "environment" / "Dockerfile", "FROM x\n")
        material.validate_build_and_template_sources(_staging(task_dir, dockerfile=dockerfile), task_dir=task_dir)

    @pytest.mark.skipif(os.name == "nt", reason="a symlink needs a right a normal Windows user lacks")
    def test_the_build_context_of_a_linked_dockerfile_is_the_links_own_directory(self, task_dir: Path) -> None:
        target = _file(task_dir / "reference" / "Dockerfile", "FROM x\n")
        link = task_dir.parent.parent / "build" / "Dockerfile"
        link.parent.mkdir()
        link.symlink_to(target)
        material.validate_build_and_template_sources(_staging(task_dir, dockerfile=link), task_dir=task_dir)

    def test_tempdir_skips_the_build_context_and_checks_the_templates(self, task_dir: Path) -> None:
        dockerfile = _file(task_dir / "Dockerfile", "FROM x\n")
        material.validate_build_and_template_sources(
            _staging(task_dir, dockerfile=dockerfile, driver="tempdir"), task_dir=task_dir
        )
        with pytest.raises(TaskResolutionError) as refused:
            material.validate_build_and_template_sources(
                _staging(task_dir, templates=(task_dir,), driver="tempdir"), task_dir=task_dir
            )
        assert refused.value.path == "sandbox.template_sources"

    def test_the_resolved_task_check_reports_the_refusal(self, task_dir: Path) -> None:
        task = _staging(task_dir, templates=(task_dir,), driver="tempdir").model_copy(
            update={"agent": parse_agent_config(type="claude-code")}
        )
        with pytest.raises(TaskResolutionError) as raised:
            validate_resolved_task(
                task,
                task_dir=task_dir,
                environ={},
                settings=Settings(anthropic_api_key="test-key"),
                harness_cls=harness_class_of(task),
                contract=factories.class_contract(task),
            )
        assert "sandbox.template_sources" in [getattr(e, "path", None) for e in raised.value.errors or (raised.value,)]

    def test_the_resolved_task_check_guards_the_dataset_file_of_an_expanded_task(self, task_dir: Path) -> None:
        """Expansion clears `task.dataset`, so the file's own dataset is what the template check reads."""
        rows = _file(task_dir.parent.parent / "data" / "rows.jsonl", "{}\n")
        task = _staging(task_dir, templates=(rows.parent,), driver="tempdir").model_copy(
            update={"agent": parse_agent_config(type="claude-code")}
        )
        with pytest.raises(TaskResolutionError) as raised:
            validate_resolved_task(
                task,
                task_dir=task_dir,
                environ={},
                settings=Settings(anthropic_api_key="test-key"),
                harness_cls=harness_class_of(task),
                contract=factories.class_contract(task),
                dataset=Dataset(paths=[str(rows)]),
            )
        refusals = [
            e for e in raised.value.errors or (raised.value,) if getattr(e, "path", None) == "sandbox.template_sources"
        ]
        assert [f"({rows.resolve()})" in str(e) for e in refusals] == [True]


class TestTemplateReachWarnings:
    def test_a_template_that_holds_the_task_directory_warns_once(self, tmp_path: Path) -> None:
        task_dir = tmp_path / "tasks" / "t"
        task_dir.mkdir(parents=True)
        task = _staging(task_dir, templates=(tmp_path / "tasks",), reference=None)
        assert material.template_reach_warnings(task, task_dir=task_dir) == (
            f"sandbox.template_sources[0] {str(tmp_path / 'tasks')!r} holds the task directory, so the task file "
            + "and its criteria reach the agent's workspace",
        )

    def test_a_template_inside_the_task_directory_does_not_warn(self, tmp_path: Path) -> None:
        task = _staging(tmp_path, templates=(tmp_path / "fixtures",), reference=None)
        assert material.template_reach_warnings(task, task_dir=tmp_path) == ()


class TestMountWarnings:
    @pytest.mark.parametrize(
        "source", ["~/.ssh", "~/.ssh/id_rsa", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.kube", "~"]
    )
    def test_a_sensitive_home_path_warns(self, source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        [warning] = checks.mount_warnings(_mounting(f"{source}:/data"))
        assert "sandbox.docker.extra_mounts[0]" in warning
        assert source in warning

    @pytest.mark.parametrize("source", ["/etc", "/etc/passwd", "/var/run/docker.sock", "/run/docker.sock"])
    def test_a_sensitive_host_path_warns(self, source: str) -> None:
        assert len(checks.mount_warnings(_mounting(f"{source}:/data"))) == 1

    @pytest.mark.parametrize("source", ["/", "~/..", "~/a/../.ssh", "~/.docker/run/docker.sock"])
    def test_a_source_that_holds_or_escapes_to_a_sensitive_path_warns(
        self, source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert len(checks.mount_warnings(_mounting(f"{source}:/data"))) == 1

    @POSIX_MOUNT_SOURCE
    def test_a_symlink_to_a_sensitive_path_warns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "home"
        (home / ".ssh").mkdir(parents=True)
        (tmp_path / "innocent").symlink_to(home / ".ssh")
        monkeypatch.setenv("HOME", str(home))
        assert len(checks.mount_warnings(_mounting(f"{tmp_path / 'innocent'}:/data"))) == 1

    def test_an_ordinary_path_and_a_variable_do_not_warn(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        assert checks.mount_warnings(_mounting("~/projects:/data", "$DATA_DIR:/data2", "/opt/data:/d3")) == ()


def test_a_parsed_extra_mount_source_is_the_expanded_host_path(tmp_path: Path) -> None:
    assert Path(validate_extra_mount(f"{tmp_path}:/data:ro", environ={}).source) == tmp_path


@pytest.mark.usefixtures("posix_host")
def test_compile_plan_refuses_an_overlapping_mount_for_a_relative_task_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wiring: a relative task path is joined to ``cwd`` before the task directory is guarded."""
    task_dir = tmp_path / "tasks"
    (task_dir / "reference").mkdir(parents=True)
    task_file = task_dir / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
        + f"sandbox: {{driver: docker, docker: {{extra_mounts: ['{task_dir / 'reference'}:/data']}}}}\n"
        + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        [Path("tasks/t.yaml")],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=tmp_path),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="mounts",
        created_at=datetime(2026, 3, 6, tzinfo=UTC),
    )
    assert isinstance(result, PlanErrors)
    [error] = result.errors
    assert (error.error, error.path) == ("TaskResolutionError", "sandbox.docker.extra_mounts")
    assert error.layer is not None


@pytest.mark.usefixtures("posix_host")
def test_compile_plan_guards_the_dataset_file_an_expanded_task_no_longer_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expansion clears `task.dataset`, so the file's own dataset is what the guard reads."""
    task_dir = tmp_path / "tasks"
    task_dir.mkdir()
    outside = tmp_path / "shared_data"
    outside.mkdir()
    (outside / "rows.jsonl").write_text('{"id": "a", "x": 1}\n', encoding="utf-8")
    task_file = task_dir / "t.yaml"
    task_file.write_text(
        "task_id: t\ndescription: d\ninitial_prompt: go {{ x }}\nagent: {type: claude-code}\n"
        + f"dataset: {{paths: ['{outside / 'rows.jsonl'}']}}\n"
        + f"sandbox: {{driver: docker, docker: {{extra_mounts: ['{outside}:/data']}}}}\n"
        + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    experiment, default_experiment = load_experiments(None, environ={})
    result = compile_plan(
        [task_file],
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ={}, cwd=tmp_path),
        settings=Settings(anthropic_api_key="test-key"),
        run_id="mounts",
        created_at=datetime(2026, 3, 6, tzinfo=UTC),
    )
    assert isinstance(result, PlanErrors), "a mount of the dataset's directory must be refused"
    assert {error.path for error in result.errors} == {"sandbox.docker.extra_mounts"}


def _dialog(command: str, check_criteria: str) -> TaskDefinition:
    return TaskDefinition(
        task_id="dialog",
        description="d",
        initial_prompt="do it",
        reference=ReferenceSource(directory="ref"),
        simulation=SimulationConfig(enabled=True, persona="u", goal="g", check_criteria=check_criteria),  # type: ignore[arg-type]
        success_criteria=[
            {"type": "file_exists", "path": "x", "description": "x"},
            {"type": "run_command", "command": command, "description": "r"},
        ],  # type: ignore[list-item]
    )


class TestBetweenTurnMaterial:
    @pytest.mark.parametrize("command", ['diff out.txt "$REFERENCE_DIR/out.txt"', 'python "${REFERENCE_DIR}/check.py"'])
    def test_a_run_command_that_reads_the_reference_is_refused_every_turn(self, tmp_path: Path, command: str) -> None:
        with pytest.raises(TaskResolutionError, match="between turns") as refused:
            validate_between_turn_checks(_dialog(command, "every_turn"), task_dir=tmp_path)
        assert refused.value.path == "success_criteria[1]"
        assert "`command` needs the grading material" in str(refused.value)
        assert "end_of_dialog" in str(refused.value)
        assert "docs/DIALOG_MODE.md" in str(refused.value)

    def test_a_run_command_that_reads_the_reference_is_refused_both(self, tmp_path: Path) -> None:
        with pytest.raises(TaskResolutionError, match="between turns"):
            validate_between_turn_checks(_dialog('cat "$REFERENCE_DIR/x"', "both"), task_dir=tmp_path)

    def test_the_same_criterion_is_accepted_at_the_end_of_the_dialog(self, tmp_path: Path) -> None:
        validate_between_turn_checks(_dialog('cat "$REFERENCE_DIR/x"', "end_of_dialog"), task_dir=tmp_path)

    def test_a_run_command_without_the_material_is_accepted_every_turn(self, tmp_path: Path) -> None:
        validate_between_turn_checks(_dialog("pytest -q", "every_turn"), task_dir=tmp_path)

    def test_a_longer_variable_name_is_not_the_material(self, tmp_path: Path) -> None:
        validate_between_turn_checks(_dialog('cat "$REFERENCE_DIR_X/x"', "every_turn"), task_dir=tmp_path)

    def test_a_task_without_a_dialog_is_accepted(self, tmp_path: Path) -> None:
        task = _dialog('cat "$REFERENCE_DIR/x"', "every_turn").model_copy(update={"simulation": None})
        validate_between_turn_checks(task, task_dir=tmp_path)

    def test_plan_refuses_the_task(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The check runs in `compile_plan`, where the task directory is known."""
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref" / "x").write_text("answer", encoding="utf-8")
        task_file = tmp_path / "t.yaml"
        task_file.write_text(
            _dialog('cat "$REFERENCE_DIR/x"', "every_turn").model_dump_json(exclude_unset=True), encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)
        experiment, default_experiment = load_experiments(None, environ={})
        result = compile_plan(
            [task_file],
            experiment=experiment,
            default_experiment=default_experiment,
            options=PlanOptions(environ={}, cwd=tmp_path),
            settings=Settings(anthropic_api_key="test-key"),
            run_id="r",
            created_at=datetime(2026, 3, 12, tzinfo=UTC),
        )
        assert isinstance(result, PlanErrors)
        assert [error.path for error in result.errors if "between turns" in str(error.message)] == [
            "success_criteria[1]"
        ]

    def test_a_disabled_simulation_is_accepted(self, tmp_path: Path) -> None:
        task = _dialog('cat "$REFERENCE_DIR/x"', "every_turn")
        disabled = task.model_copy(update={"simulation": task.simulation.model_copy(update={"enabled": False})})  # type: ignore[union-attr]
        validate_between_turn_checks(disabled, task_dir=tmp_path)

    def test_a_reference_uipath_eval_set_is_refused_every_turn(self, tmp_path: Path) -> None:
        """`BaseSuccessCriterion.end_of_dialog_only` answers, so a type outside the core is refused too."""
        pytest.importorskip("coder_eval_uipath")
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref" / "evals.json").write_text("{}", encoding="utf-8")
        uipath = {"type": "uipath_eval", "agent_name": "a", "eval_set": "evals.json", "thresholds": {"m": 0.9}}
        fields = _dialog("true", "every_turn").model_dump(exclude_unset=True)
        fields["success_criteria"].append({**uipath, "description": "u"})
        task = TaskDefinition.model_validate(fields)
        with pytest.raises(TaskResolutionError, match="uipath_eval: `eval_set` needs the grading material") as refused:
            validate_between_turn_checks(task, task_dir=tmp_path)
        assert refused.value.path == "success_criteria[2]"


def _reading_the_task_directory(**fields: Any) -> TaskDefinition:
    return TaskDefinition.model_validate(
        {
            "task_id": "old",
            "description": "d",
            "initial_prompt": "do it",
            "success_criteria": [{"type": "file_exists", "path": "x", "description": "x"}],
            **fields,
        }
    )


class TestTheTaskDirectoryIsRefused:
    """No environment stages the task directory, so `plan` refuses a task that reads `$TASK_DIR`."""

    @pytest.mark.parametrize("command", ["cat $TASK_DIR/x", 'cat "${TASK_DIR}/x"'])
    @pytest.mark.parametrize("phase", ["pre_run", "post_run"])
    def test_a_command_step_that_reads_it_is_refused(self, phase: str, command: str) -> None:
        task = _reading_the_task_directory(**{phase: [{"command": "true"}, {"command": command}]})
        with pytest.raises(TaskResolutionError, match=re.escape(TASK_DIR_NOT_STAGED)) as refused:
            validate_no_task_dir(task)
        assert refused.value.path == f"{phase}[1].command"

    @pytest.mark.parametrize(
        ("criterion", "field"),
        [
            ({"type": "run_command", "command": "python $TASK_DIR/check.py"}, "command"),
            ({"type": "run_command", "command": 'python "${TASK_DIR}/check.py"'}, "command"),
            ({"type": "json_check", "path": "o.json", "json_schema": "$TASK_DIR/schema.json"}, "json_schema"),
            ({"type": "json_check", "path": "o.json", "json_schema": "${TASK_DIR}/s.json"}, "json_schema"),
            ({"type": "llm_judge", "prompt": "p", "files": ["$TASK_DIR/rubric.md"]}, "files"),
            ({"type": "llm_judge", "prompt": "p", "files": ["${TASK_DIR}/r.md"]}, "files"),
            ({"type": "agent_judge", "prompt": "p", "agent": factories.hooked_judge_agent("$TASK_DIR/g.py")}, "agent"),
        ],
        ids=[
            "run-command",
            "run-command-braced",
            "json-check-schema",
            "json-check-schema-braced",
            "judge-files",
            "judge-files-braced",
            "judge-hook",
        ],
    )
    def test_a_criterion_that_reads_it_is_refused(self, criterion: dict[str, Any], field: str) -> None:
        task = _reading_the_task_directory(
            success_criteria=[
                {"type": "file_exists", "path": "x", "description": "x"},
                {**criterion, "description": "c"},
            ]
        )
        with pytest.raises(TaskResolutionError, match=re.escape(TASK_DIR_NOT_STAGED)) as refused:
            validate_no_task_dir(task)
        assert refused.value.path == f"success_criteria[1].{field}"

    def test_a_task_with_no_token_passes(self) -> None:
        validate_no_task_dir(
            _reading_the_task_directory(
                pre_run=[{"command": "echo $TASK_DIRECTORY"}],
                post_run=[{"command": "true"}],
                success_criteria=[
                    {"type": "run_command", "command": "echo $TASK_DIR_X", "description": "r"},
                    {
                        "type": "agent_judge",
                        "description": "off",
                        "prompt": "p",
                        "enabled": False,
                        "agent": factories.hooked_judge_agent("$TASK_DIR/g.py"),
                    },
                ],
            )
        )

    def test_plan_refuses_the_task(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        task_file = tmp_path / "t.yaml"
        task_file.write_text(
            "task_id: t\ndescription: d\ninitial_prompt: go\nagent: {type: claude-code}\n"
            + "pre_run: [{command: 'cp $TASK_DIR/seed.txt .'}]\n"
            + "success_criteria: [{type: file_exists, path: x, description: x}]\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        experiment, default_experiment = load_experiments(None, environ={})
        result = compile_plan(
            [task_file],
            experiment=experiment,
            default_experiment=default_experiment,
            options=PlanOptions(environ={}, cwd=tmp_path),
            settings=Settings(anthropic_api_key="test-key"),
            run_id="r",
            created_at=datetime(2026, 3, 12, tzinfo=UTC),
        )
        assert isinstance(result, PlanErrors)
        [error] = result.errors
        assert (error.error, error.path) == ("TaskResolutionError", "pre_run[0].command")
        assert TASK_DIR_NOT_STAGED in error.message


def _limited(driver: str, **limits: Any) -> TaskDefinition:
    return TaskDefinition(
        task_id="limited",
        description="d",
        initial_prompt="do it",
        sandbox=SandboxConfig(driver=driver, limits=limits),  # type: ignore[arg-type]
        success_criteria=[{"type": "file_exists", "path": "x", "description": "x"}],  # type: ignore[list-item]
    )


class TestLimitsWarnings:
    @pytest.mark.parametrize("timeout", [60, 300], ids=["set", "the-old-default-set-explicitly"])
    def test_a_set_limits_timeout_is_warned_about(self, timeout: int) -> None:
        assert limits_warnings(_limited("docker", timeout=timeout)) == (LIMITS_TIMEOUT_WARNING,)

    def test_an_unset_limits_timeout_is_not(self) -> None:
        assert limits_warnings(_limited("docker")) == ()

    @pytest.mark.parametrize("field", ["max_memory_mb", "max_cpus", "max_pids", "max_disk_mb"])
    def test_a_docker_limit_under_tempdir_is_warned_about(self, field: str) -> None:
        assert limits_warnings(_limited("tempdir", **{field: 2})) == (
            DOCKER_ONLY_LIMIT_WARNING.format(field=field, driver="tempdir"),
        )

    def test_the_timeout_warning_comes_first(self) -> None:
        warned = limits_warnings(_limited("tempdir", timeout=60, max_pids=5))
        assert warned == (LIMITS_TIMEOUT_WARNING, DOCKER_ONLY_LIMIT_WARNING.format(field="max_pids", driver="tempdir"))

    def test_a_memory_limit_under_docker_is_not(self) -> None:
        assert limits_warnings(_limited("docker", max_memory_mb=512)) == ()

    def test_the_limits_warnings_are_task_warnings(self) -> None:
        assert LIMITS_TIMEOUT_WARNING in task_warnings(_limited("docker", timeout=60))


_GATING_FILE_CHECK: dict[str, Any] = {"type": "file_exists", "description": "c", "path": "out.txt"}


def _pass_stopping(
    stop_early: dict[str, Any] | None = None,
    *,
    live: dict[str, Any] | None = None,
    other: dict[str, Any] = _GATING_FILE_CHECK,
    **overrides: Any,
) -> TaskDefinition:
    """A ``command_executed`` armed with ``stop_early`` (a pass-stop by default), then ``other``."""
    armed: dict[str, Any] = {
        "type": "command_executed",
        "description": "ran it",
        "command_pattern": "make",
        "min_count": 1,
        "require_success": True,
        "stop_early": {"on_pass": "stop"} if stop_early is None else stop_early,
    }
    return factories.task(success_criteria=[armed | (live or {}), other], **overrides)


class TestStopGateWarnings:
    """A pass-stop weighs only the armed criteria, so plan names a gating one it does not weigh."""

    def test_a_gating_unarmed_criterion_of_a_pass_stopping_task_warns(self) -> None:
        assert stop_gate_warnings(_pass_stopping()) == (UNWEIGHED_GATING_WARNING.format(index=1, type="file_exists"),)

    def test_the_run_level_veto_silences_it(self) -> None:
        assert stop_gate_warnings(_pass_stopping(run_limits=RunLimits(stop_early=False))) == ()

    def test_an_informational_criterion_does_not_warn(self) -> None:
        assert stop_gate_warnings(_pass_stopping(other=_GATING_FILE_CHECK | {"weight": 0})) == ()

    def test_a_fail_stop_only_does_not_warn(self) -> None:
        assert stop_gate_warnings(_pass_stopping({})) == ()

    def test_on_pass_continue_does_not_warn(self) -> None:
        assert stop_gate_warnings(_pass_stopping({"on_pass": "continue"})) == ()

    def test_a_pass_stop_that_cannot_decide_a_pass_does_not_warn(self) -> None:
        assert stop_gate_warnings(_pass_stopping(live={"min_count": 0, "max_count": 0})) == ()

    def test_every_gating_criterion_armed_does_not_warn(self) -> None:
        guard = {
            "type": "command_executed",
            "description": "g",
            "command_pattern": "rm",
            "min_count": 0,
            "max_count": 0,
            "stop_early": {},
        }
        assert stop_gate_warnings(_pass_stopping(other=guard)) == ()

    def test_the_stop_gate_warning_is_a_task_warning(self) -> None:
        assert UNWEIGHED_GATING_WARNING.format(index=1, type="file_exists") in task_warnings(_pass_stopping())


class TestAdvisoryThresholdWarnings:
    """A gating ``pass_threshold: 0`` still fails a result the checker could not measure."""

    def _task(self, **second: Any) -> TaskDefinition:
        return factories.task(success_criteria=[_GATING_FILE_CHECK, _GATING_FILE_CHECK | second])

    def test_a_gating_criterion_at_zero_warns_once_with_its_index_and_type(self) -> None:
        assert advisory_threshold_warnings(self._task(pass_threshold=0)) == (
            ADVISORY_THRESHOLD_WARNING.format(index=1, type="file_exists"),
        )

    @pytest.mark.parametrize(
        "second",
        [{"pass_threshold": 0, "weight": 0}, {"pass_threshold": 0.5}, {}],
        ids=["informational", "half", "default"],
    )
    def test_an_informational_or_a_positive_threshold_does_not_warn(self, second: dict[str, Any]) -> None:
        assert advisory_threshold_warnings(self._task(**second)) == ()

    def test_the_advisory_threshold_warning_is_a_task_warning(self) -> None:
        warning = ADVISORY_THRESHOLD_WARNING.format(index=1, type="file_exists")
        assert warning in task_warnings(self._task(pass_threshold=0))


_COMMAND: dict[str, Any] = {"type": "command_executed", "description": "c", "command_pattern": "curl"}


class TestUnboundedZeroWarnings:
    """``command_executed`` with ``min_count: 0`` and no ``max_count`` loads, because the corpus sets it."""

    def _task(self, **bounds: Any) -> TaskDefinition:
        return factories.task(success_criteria=[_GATING_FILE_CHECK, _COMMAND | bounds])

    @pytest.mark.parametrize(
        "bounds", [{"min_count": 0}, {"min_count": 0, "weight": 0}], ids=["gating", "informational"]
    )
    def test_an_unbounded_zero_warns_once_with_its_index_and_type(self, bounds: dict[str, Any]) -> None:
        assert unbounded_zero_warnings(self._task(**bounds)) == (
            UNBOUNDED_ZERO_WARNING.format(index=1, type="command_executed"),
        )

    @pytest.mark.parametrize(
        "bounds", [{"min_count": 0, "max_count": 0}, {"min_count": 1}], ids=["negative-guard", "positive"]
    )
    def test_a_bounded_or_a_positive_count_does_not_warn(self, bounds: dict[str, Any]) -> None:
        assert unbounded_zero_warnings(self._task(**bounds)) == ()

    def test_the_unbounded_zero_warning_is_a_task_warning(self) -> None:
        warning = UNBOUNDED_ZERO_WARNING.format(index=1, type="command_executed")
        assert warning in task_warnings(self._task(min_count=0))


_REACHES = "success_criteria[0] runs {rel}, which reaches {n} directory level(s) above reference.directory (ref); " + (
    "only that directory is staged as $REFERENCE_DIR, so a module it imports from there is missing at grade time"
)


def _reaching(tmp_path: Path, body: str, *, rel: str = "check.py", braced: bool = False) -> TaskDefinition:
    """A task whose one `run_command` runs ``$REFERENCE_DIR/<rel>``, written with ``body`` under ``ref/``."""
    script = tmp_path / "ref" / rel
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(body, encoding="utf-8")
    token = "${REFERENCE_DIR}" if braced else "$REFERENCE_DIR"
    criterion = {"type": "run_command", "description": "c", "command": f"python3 {token}/{rel} --row 1"}
    return factories.task(success_criteria=[criterion], reference=ReferenceSource(directory="ref"))


class TestTheReferenceReach:
    @pytest.mark.parametrize(
        ("walk", "above"),
        [
            ("ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))", 1),
            ("ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')", 1),
            ("ROOT = Path(__file__).resolve().parent.parent", 1),
            ("ROOT = Path(__file__).resolve().parents[1]", 1),
            ("ROOT = Path(__file__).resolve().parents[2]", 2),
        ],
        ids=["dirname-dirname", "join-dotdot", "parent-parent", "parents-1", "parents-2"],
    )
    def test_a_script_that_imports_from_above_the_reference_is_warned(
        self, tmp_path: Path, walk: str, above: int
    ) -> None:
        task = _reaching(tmp_path, f"import os, sys\n{walk}\nsys.path.insert(0, str(ROOT))\n")
        assert reference_reach_warnings(task, task_dir=tmp_path) == (_REACHES.format(rel="check.py", n=above),)

    def test_the_braced_token_is_read_too(self, tmp_path: Path) -> None:
        task = _reaching(tmp_path, "ROOT = Path(__file__).parent.parent\nsys.path.append(ROOT)\n", braced=True)
        assert reference_reach_warnings(task, task_dir=tmp_path) == (_REACHES.format(rel="check.py", n=1),)

    def test_a_script_that_stays_inside_the_reference_is_not_warned(self, tmp_path: Path) -> None:
        body = "ROOT = Path(__file__).resolve().parent.parent\nsys.path.insert(0, str(ROOT))\n"
        assert reference_reach_warnings(_reaching(tmp_path, body, rel="sub/check.py"), task_dir=tmp_path) == ()

    def test_a_walk_without_sys_path_is_not_warned(self, tmp_path: Path) -> None:
        body = "DATA = Path(__file__).resolve().parents[2] / 'data.json'\n"
        assert reference_reach_warnings(_reaching(tmp_path, body), task_dir=tmp_path) == ()

    def test_no_reference_no_warning(self, tmp_path: Path) -> None:
        task = _reaching(tmp_path, "ROOT = Path(__file__).parents[2]\nsys.path.insert(0, ROOT)\n")
        assert reference_reach_warnings(task.model_copy(update={"reference": None}), task_dir=tmp_path) == ()

    def test_a_script_that_is_not_there_is_not_warned(self, tmp_path: Path) -> None:
        task = _reaching(tmp_path, "")
        (tmp_path / "ref" / "check.py").unlink()
        assert reference_reach_warnings(task, task_dir=tmp_path) == ()

    @pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a POSIX mode that binds a non-root user")
    def test_a_reference_whose_directory_cannot_be_read_is_not_warned(self, tmp_path: Path) -> None:
        """The summary of a stored run reads the recording host's paths, which may be unreadable here."""
        task = _reaching(tmp_path, "ROOT = Path(__file__).parents[2]\nsys.path.insert(0, ROOT)\n")
        (tmp_path / "ref").chmod(0)
        try:
            assert reference_reach_warnings(task, task_dir=tmp_path) == ()
        finally:
            (tmp_path / "ref").chmod(0o755)

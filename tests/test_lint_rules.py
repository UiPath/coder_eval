"""The ``Rnn`` AST rules: green over ``src/coder_eval``, and each rule judged on its own sources.

The ladder, with every rule id, has one home: ``tests/lint/README.md``. This module does not restate it.
"""

import ast
from pathlib import Path
from typing import override

import pytest

from tests.lint.rules.base import EXTENSION_TREES, BaseRule, in_a_plugin_tree, in_source, in_the_package_tree
from tests.lint.rules.r01_models_extra_and_frozen import ModelsExtraAndFrozen
from tests.lint.rules.r02_filenames_only_in_run_store import FilenamesOnlyInRunStore
from tests.lint.rules.r03_score_matched_exhaustively import ScoreMatchedExhaustively
from tests.lint.rules.r04_unmeasured_is_none import UnmeasuredIsNone
from tests.lint.rules.r05_timing_only_in_kernel_timing import TimingOnlyInKernelTiming
from tests.lint.rules.r06_explicit_stdin_and_env import ExplicitStdinAndEnv
from tests.lint.rules.r07_no_kind_name_outside_plugins import NoKindNameOutsidePlugins
from tests.lint.rules.r10_decoder_is_pure import DecoderIsPure
from tests.lint.rules.r16_adapter_imports import AdapterImports
from tests.lint.rules.r17_text_subprocess_names_encoding import TextSubprocessNamesEncoding
from tests.lint.runner import (
    ALL_RULES,
    ROOTS,
    SRC,
    RuleClass,
    check_file,
    check_paths,
    check_source,
    comment_lines,
    rule_path,
)
from tools.workspace import REPO


pytestmark = pytest.mark.lint

INPUTS = "src/coder_eval/schema/inputs/example.py"
RECORDS = "src/coder_eval/schema/records/example.py"
ATIF = "src/coder_eval/schema/records/atif.py"
OUTSIDE = "src/coder_eval/cli/example.py"
TIMING = "src/coder_eval/kernel/timing.py"
COMMON = "src/coder_eval/schema/records/common.py"
MONITOR = "src/coder_eval/kernel/monitor.py"
DECODER = "harnesses/coder_eval_pi/coder_eval_pi/decode.py"
ENV_MODULE = "src/coder_eval/env/example.py"


@pytest.mark.parametrize("rule_class", ALL_RULES, ids=[rule.id for rule in ALL_RULES])
def test_no_violations(rule_class: RuleClass) -> None:
    violations = check_paths(ROOTS, rules=[rule_class])
    assert not violations, f"\n{len(violations)} violation(s) for {rule_class.id}:\n\n" + "\n".join(
        f"  {violation}" for violation in violations
    )


def _r01(source: str, path: str) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[ModelsExtraAndFrozen])]


def test_r01_input_model_with_forbid_passes() -> None:
    source = 'class Task(BaseModel):\n    model_config = ConfigDict(extra="forbid")\n'
    assert _r01(source, INPUTS) == []


def test_r01_input_model_without_forbid_is_named() -> None:
    assert len(_r01("class Task(BaseModel):\n    name: str\n", INPUTS)) == 1


def test_r01_input_model_with_allow_is_named() -> None:
    source = 'class Task(BaseModel):\n    model_config = ConfigDict(extra="allow")\n'
    assert len(_r01(source, INPUTS)) == 1


def test_r01_inherits_a_same_file_forbid_base() -> None:
    source = (
        'class Base(BaseModel):\n    model_config = ConfigDict(extra="forbid")\n\n\nclass Task(Base):\n    name: str\n'
    )
    assert _r01(source, INPUTS) == []


def test_r01_record_without_frozen_is_named() -> None:
    assert len(_r01("class Grade(BaseModel):\n    verdict: str\n", RECORDS)) == 1


def test_r01_record_with_frozen_passes() -> None:
    source = 'class Grade(BaseModel):\n    model_config = ConfigDict(frozen=True, extra="forbid")\n'
    assert _r01(source, RECORDS) == []


def test_r01_frozen_record_that_allows_extras_passes() -> None:
    source = 'class RunnerLine(BaseModel):\n    model_config = ConfigDict(frozen=True, extra="allow")\n'
    assert _r01(source, RECORDS) == []


def test_r01_record_inheriting_record_passes() -> None:
    assert _r01("class Plan(Record):\n    run_id: str\n", RECORDS) == []


def test_r01_record_inheriting_a_same_file_part_subclass_passes() -> None:
    source = "class HarnessRef(Part):\n    kind: str\n\n\nclass HarnessInfo(HarnessRef):\n    applied: str\n"
    assert _r01(source, RECORDS) == []


def test_r01_record_inheriting_a_same_file_unfrozen_model_is_named() -> None:
    source = "class Loose(BaseModel):\n    kind: str\n\n\nclass Info(Loose):\n    applied: str\n"
    assert len(_r01(source, RECORDS)) == 2


def test_r01_record_inheriting_a_base_that_unfreezes_itself_is_named() -> None:
    source = (
        "class Loose(Part):\n    model_config = ConfigDict(frozen=False)\n    kind: str\n\n\n"
        "class Info(Loose):\n    applied: str\n"
    )
    assert [message.split("'")[1] for message in _r01(source, RECORDS)] == ["Info"]


def test_r01_records_want_frozen_not_forbid() -> None:
    source = 'class Grade(BaseModel):\n    model_config = ConfigDict(extra="forbid")\n'
    assert len(_r01(source, RECORDS)) == 1


def test_r01_judges_atif() -> None:
    assert len(_r01("class Step(BaseModel):\n    step_id: int\n", ATIF)) == 1
    frozen = 'class Step(BaseModel):\n    model_config = ConfigDict(extra="forbid", frozen=True)\n    step_id: int\n'
    assert _r01(frozen, ATIF) == []


def test_r01_ignores_a_typed_dict() -> None:
    assert _r01("class LocalPlugin(TypedDict):\n    path: str\n", INPUTS) == []


def test_r01_ignores_base_settings() -> None:
    assert _r01("class Settings(BaseSettings):\n    runs_dir: Path\n", INPUTS) == []


def test_r01_ignores_a_module_outside_the_scoped_paths() -> None:
    assert _r01("class Anything(BaseModel):\n    name: str\n", OUTSIDE) == []


def test_a_noqa_without_a_reason_does_not_suppress() -> None:
    assert len(_r01("class Task(BaseModel):  # noqa: R01\n    name: str\n", INPUTS)) == 1


def test_a_noqa_with_a_reason_and_an_adr_suppresses() -> None:
    source = "class Task(BaseModel):  # noqa: R01 reason: x docs/adr/" + "0001\n    name: str\n"
    assert _r01(source, INPUTS) == []


def test_a_noqa_for_another_rule_does_not_suppress() -> None:
    source = "class Task(BaseModel):  # noqa: R03 reason: x docs/adr/" + "0001\n    name: str\n"
    assert len(_r01(source, INPUTS)) == 1


def test_a_syntax_error_is_reported() -> None:
    violations = check_source("def (:\n", INPUTS, rules=[ModelsExtraAndFrozen])
    assert [violation.rule_id for violation in violations] == ["R00"]


def test_r01_records_reject_a_cross_file_base_that_is_not_a_record_root() -> None:
    assert len(_r01("class ResolvedLimits(RunLimits):\n    cap: int\n", RECORDS)) == 1


def test_r01_records_accept_a_part_subclass() -> None:
    assert _r01("class Usage(Part):\n    output: int | None\n", RECORDS) == []


def test_r01_records_ignore_a_str_enum() -> None:
    assert _r01('class Outcome(StrEnum):\n    DONE = "DONE"\n', RECORDS) == []


def test_r01_records_ignore_a_class_without_fields() -> None:
    assert _r01("class Helper(Something):\n    pass\n", RECORDS) == []


def test_r01_inputs_allow_a_cross_file_base() -> None:
    assert _r01("class FileExists(BaseSuccessCriterion):\n    path: str\n", INPUTS) == []


def test_r01_sees_a_renamed_basemodel_import() -> None:
    source = "from pydantic import BaseModel as BM\n\n\nclass Task(BM):\n    name: str\n"
    assert len(_r01(source, INPUTS)) == 1


def test_r01_is_not_suppressed_from_inside_the_class_body() -> None:
    source = "class Task(BaseModel):\n    name: str  # noqa: R01 reason: x docs/adr/" + "0001\n"
    assert len(_r01(source, INPUTS)) == 1


def test_r01_is_suppressed_on_the_class_line() -> None:
    source = "class Task(BaseModel):  # noqa: R01 reason: x docs/adr/" + "0001\n    name: str\n"
    assert _r01(source, INPUTS) == []


def test_a_noqa_suppresses_when_the_r_code_is_not_first() -> None:
    source = "class Task(BaseModel):  # noqa: E501, R01 reason: x docs/adr/" + "0001\n    name: str\n"
    assert _r01(source, INPUTS) == []


def test_a_noqa_without_a_reason_does_not_suppress_when_the_code_says_reason() -> None:
    source = 'class Task(BaseModel, doc="reason: x docs/adr/" "0001"):  # noqa: R01\n    name: str\n'
    assert len(_r01(source, INPUTS)) == 1


def test_a_noqa_spelled_inside_a_string_does_not_suppress() -> None:
    source = 'class Task(BaseModel, doc="# noqa: R01 reason: x docs/adr/' + '0001"):\n    name: str\n'
    assert len(_r01(source, INPUTS)) == 1


def test_a_noqa_after_a_string_on_the_line_still_suppresses() -> None:
    source = 'class Task(BaseModel, doc="x"):  # noqa: R01 reason: x docs/adr/' + "0001\n    name: str\n"
    assert _r01(source, INPUTS) == []


def test_comment_lines_reads_comments_not_strings() -> None:
    assert comment_lines('a = "# no"  # yes\nb = 1\n') == {1: "# yes"}


def test_comment_lines_keeps_the_comments_before_a_tokenizer_error() -> None:
    assert comment_lines("# one\nx = (\n") == {1: "# one"}


class EveryCall(BaseRule):
    """Names every call with the default node span: no ladder rule reports one today."""

    id = "R99"

    @override
    def visit_Call(self, node: ast.Call) -> None:
        self.violation(node, "x")
        self.generic_visit(node)


def test_a_string_on_a_middle_line_does_not_suppress_a_node_violation() -> None:
    in_a_string = 'f(\n    "# noqa: R99 reason: x docs/adr/' + '0001",\n)\n'
    in_a_comment = 'f(\n    "x",  # noqa: R99 reason: x docs/adr/' + "0001\n)\n"
    assert len(check_source(in_a_string, OUTSIDE, rules=[EveryCall])) == 1
    assert check_source(in_a_comment, OUTSIDE, rules=[EveryCall]) == []


def _r03(source: str, path: str = OUTSIDE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[ScoreMatchedExhaustively])]


@pytest.mark.parametrize(
    "expression",
    ["result.weighted_score or 0.0", "score or 0", "summary.pass_rate or 0.0", "error_share or 0"],
    ids=["attribute", "name", "rate-attribute", "rate-name"],
)
def test_r03_names_a_coalesced_score(expression: str) -> None:
    assert len(_r03(f"value = {expression}\n")) == 1


@pytest.mark.parametrize(
    "expression",
    ["score or None", "sample_rate_limit or 0", "name or 'x'", "score is None", "flag or False"],
    ids=["none", "not-a-rate", "not-numeric", "explicit-branch", "boolean"],
)
def test_r03_leaves_a_sound_expression_alone(expression: str) -> None:
    assert _r03(f"value = {expression}\n") == []


def test_r03_names_a_record_score_typed_float_or_none() -> None:
    assert len(_r03("class Row(Part):\n    weighted_score: float | None = None\n", RECORDS)) == 1


def test_r03_names_a_record_rate_typed_none_or_float() -> None:
    assert len(_r03("class Tally(Part):\n    pass_rate: None | float = None\n", RECORDS)) == 1


def test_r03_accepts_a_record_score_typed_score() -> None:
    assert _r03("class Row(Part):\n    weighted_score: Score\n", RECORDS) == []


def test_r03_leaves_a_non_score_float_field_alone() -> None:
    assert _r03("class Row(Part):\n    duration: float | None = None\n", RECORDS) == []


def test_r03_field_check_is_records_only() -> None:
    assert _r03("class Row(BaseModel):\n    weighted_score: float | None = None\n", INPUTS) == []


def _r04(source: str) -> list[str]:
    return [violation.message for violation in check_source(source, RECORDS, rules=[UnmeasuredIsNone])]


@pytest.mark.parametrize(
    "field",
    ["x: int | None = 0", "x: float | None = 0.0", "x: int | None = Field(default=0)", "x: Optional[float] = 0.0"],
    ids=["int-zero", "float-zero", "field-default", "optional-alias"],
)
def test_r04_names_an_optional_measurement_defaulting_to_zero(field: str) -> None:
    assert len(_r04(f"class Usage(Part):\n    {field}\n")) == 1


@pytest.mark.parametrize(
    "field",
    [
        "x: int | None = None",
        "x: int = 0",
        "x: bool | None = False",
        "x: int | None = Field(default=None)",
        "x: int | None = Field(description='y')",
        "x: float = 0.0",
    ],
    ids=["none", "not-optional", "boolean", "field-none", "no-default", "float-not-optional"],
)
def test_r04_leaves_a_sound_field_alone(field: str) -> None:
    assert _r04(f"class Usage(Part):\n    {field}\n") == []


def test_r04_is_suppressed_on_the_field_line() -> None:
    source = "class Usage(Part):\n    x: int | None = 0  # noqa: R04 reason: x docs/adr/" + "0001\n"
    assert _r04(source) == []


@pytest.mark.parametrize(
    "expression",
    [
        "a or score or 0.0",
        "score if score is not None else 0.0",
        "row.get('weighted_score', 0.0)",
        "score_value(row.weighted_score) or 0.0",
    ],
    ids=["or-chain", "conditional", "dict-get", "unwrapper"],
)
def test_r03_names_every_spelling_of_the_coalesce(expression: str) -> None:
    assert len(_r03(f"value = {expression}\n")) == 1


@pytest.mark.parametrize(
    "expression",
    [
        "score if score is not None else None",
        "row.get('weighted_score')",
        "row.get('task_id', 'x')",
        "row.get('duration', 0.0)",
        "other(row.weighted_score) or 0.0",
    ],
    ids=["conditional-none", "get-without-default", "get-not-a-score", "get-not-score-named", "not-an-unwrapper"],
)
def test_r03_leaves_the_near_misses_alone(expression: str) -> None:
    assert _r03(f"value = {expression}\n") == []


def test_r04_names_a_positional_field_default() -> None:
    assert len(_r04('class Usage(Part):\n    x: int | None = Field(0, description="d")\n')) == 1


def test_r04_leaves_a_positional_none_default_alone() -> None:
    assert _r04('class Usage(Part):\n    x: int | None = Field(None, description="d")\n') == []


STORE = "src/coder_eval/pipeline/run_store.py"
LAYOUT = "src/coder_eval/pipeline/run_layout.py"


def _r02(source: str, path: str = OUTSIDE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[FilenamesOnlyInRunStore])]


@pytest.mark.parametrize(
    "literal",
    [
        '"execution.json"',
        '"run.json"',
        '"grades.jsonl"',
        '"*/trajectory.json"',
        '"artifacts/../task.log"',
        '"task.json"',
    ],
    ids=["record", "index", "jsonl", "glob", "path", "bridge"],
)
def test_r02_names_a_run_directory_filename_literal(literal: str) -> None:
    assert len(_r02(f"name = {literal}\n")) == 1


@pytest.mark.parametrize(
    "literal",
    ['"json"', '"the run.json index is built by reindex"', '"plan"'],
    ids=["bare-extension", "prose", "stem-only"],
)
def test_r02_leaves_an_unrelated_string_alone(literal: str) -> None:
    assert _r02(f"name = {literal}\n") == []


@pytest.mark.parametrize(
    "call",
    [
        "os.replace(a, b)",
        "os.rename(a, b)",
        "os.open(p, os.O_CREAT | os.O_WRONLY)",
        "path.write_text(x)",
        "path.write_bytes(x)",
        "shutil.copy(a, b)",
        "shutil.copy2(a, b)",
        "shutil.copyfile(a, b)",
        "shutil.copytree(a, b)",
        "shutil.move(a, b)",
        "open(p, 'w')",
        "open(p, mode='a')",
        "path.open('w')",
        "path.open(mode='x')",
        "open(p, 'r+')",
        "path.open('rb+')",
    ],
    ids=[
        "replace",
        "rename",
        "open-create",
        "write-text",
        "write-bytes",
        "copy",
        "copy2",
        "copyfile",
        "copytree",
        "move",
        "builtin-open-write",
        "builtin-open-append",
        "path-open-write",
        "path-open-exclusive",
        "builtin-open-update",
        "path-open-update",
    ],
)
def test_r02_names_every_way_of_writing_a_file_outside_the_store(call: str) -> None:
    assert len(_r02(f"{call}\n")) == 1


@pytest.mark.parametrize(
    "call",
    [
        "text.replace('a', 'b')",
        "os.open(p, os.O_RDONLY)",
        "path.read_text()",
        "df.replace(1, 2)",
        "open(p)",
        "open(p, 'r')",
        "path.open()",
        "shutil.rmtree(d)",
        "open(p, encoding='utf-8')",
    ],
    ids=[
        "str-replace",
        "open-read-only",
        "read",
        "unrelated-replace",
        "builtin-open-default",
        "builtin-open-read",
        "path-open-default",
        "shutil-not-a-write",
        "open-keyword-only",
    ],
)
def test_r02_leaves_a_read_or_a_string_replace_alone(call: str) -> None:
    assert _r02(f"{call}\n") == []


def test_r02_names_a_log_file_name() -> None:
    assert _r02('x = f"{m}; see setup.log"\n') == [
        "'setup.log' names a log file by literal. Build it from a coder_eval.pipeline.run_layout "
        "filename constant, so it names a file the store writes."
    ]


@pytest.mark.parametrize(
    "source",
    [
        '"""See task.log for the traceback."""\n',
        'class A:\n    x = 1\n    """The attribute writes grade.log."""\n',
        'x = "judge-*.yaml"\n',
        'x = "a/b.log"\n',
        'x = "x.b.log"\n',
        'x = "a logbook"\n',
    ],
    ids=["module-docstring", "attribute-docstring", "another-suffix", "a-path", "a-dotted-name", "no-suffix"],
)
def test_r02_leaves_other_log_like_strings_alone(source: str) -> None:
    assert _r02(source) == []


@pytest.mark.parametrize("path", [STORE, LAYOUT], ids=["run-store", "run-layout"])
def test_r02_the_two_store_modules_may_name_and_write_files(path: str) -> None:
    assert _r02('name = "execution.json"\nos.replace(a, b)\n', path) == []


def test_r02_still_names_a_literal_and_a_write_in_another_pipeline_module() -> None:
    assert len(_r02('name = "execution.json"\nos.replace(a, b)\n', "src/coder_eval/pipeline/run.py")) == 2


@pytest.mark.parametrize(
    "path",
    [STORE, "harnesses/coder_eval_x/coder_eval_x/a.py", "tools/a.py"],
    ids=["the-store", "a-harness", "outside-the-package"],
)
def test_r02_log_names_are_scoped_to_the_package_outside_the_store(path: str) -> None:
    assert _r02('x = "see setup.log"\n', path) == []


def test_r02_log_name_is_suppressed_by_a_noqa_with_a_reason_and_an_adr() -> None:
    assert _r02('x = "see setup.log"  # noqa: R02 reason: x docs/adr/0020\n') == []


def test_r02_log_name_is_not_suppressed_by_a_bare_noqa() -> None:
    assert len(_r02('x = "see setup.log"  # noqa: R02\n')) == 1


def test_r02_reports_a_record_log_name_once() -> None:
    """``task.log`` is a store filename and a log token: one finding, the filename one."""
    assert len(_r02('name = "task.log"\n')) == 1


def test_r02_exempts_the_store_itself() -> None:
    assert _r02('name = "run.json"\nos.replace(a, b)\nshutil.copy(a, b)\n', STORE) == []


def test_r02_ignores_a_module_outside_the_package() -> None:
    assert _r02('name = "run.json"\n', "scripts/thing.py") == []


def test_r02_is_suppressed_on_the_offending_line() -> None:
    source = 'name = "run.json"  # noqa: R02 reason: x docs/adr/' + "0001\n"
    assert _r02(source) == []


def test_r02_reads_the_names_from_the_store() -> None:
    from coder_eval.pipeline.run_layout import FILENAMES

    assert all(_r02(f'name = "{name}"\n') for name in FILENAMES)


def _r05(source: str, path: str = MONITOR) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[TimingOnlyInKernelTiming])]


@pytest.mark.parametrize(
    "source",
    [
        "d = (b - a).total_seconds()\n",
        "d = timedelta(milliseconds=5)\n",
        "d = datetime.timedelta(milliseconds=5)\n",
        "t = time.monotonic()\n",
        "t = time.perf_counter_ns()\n",
        "from time import monotonic\nt = monotonic()\n",
        "from time import perf_counter as pc\nt = pc()\n",
        "import time as clock\nt = clock.monotonic()\n",
        "elapsed = nanos / 1_000_000_000\n",
        "ms = seconds_value * 1000\n",
        "s = value / MS_PER_SECOND\n",
        "d = datetime.now() - started\n",
    ],
    ids=[
        "total-seconds",
        "timedelta-name",
        "timedelta-attribute",
        "time-monotonic",
        "perf-counter-ns",
        "bare-monotonic-from-import",
        "aliased-clock-name",
        "aliased-time-module",
        "scaled-by-nanoseconds",
        "scaled-by-a-unit",
        "scaled-by-the-named-unit",
        "subtracted-clock-reading",
    ],
)
def test_r05_names_a_timing_site_outside_the_seam(source: str) -> None:
    assert len(_r05(source)) == 1


@pytest.mark.parametrize("path", [TIMING, COMMON], ids=["the-seam", "the-unit-seam"])
def test_r05_exempts_the_two_seam_files(path: str) -> None:
    source = "d = (b - a).total_seconds()\nx = timedelta(milliseconds=5)\ns = value / MS_PER_SECOND\n"
    assert _r05(source, path) == []


@pytest.mark.parametrize(
    "source",
    [
        "stamp = datetime.now(UTC)\n",
        "doubled = x * 2\n",
        "s = seconds(value)\n",
        "value = ms(seconds_value)\n",
        "from coder_eval.schema.records.common import MS_PER_SECOND\n",
        "total = event.time()\n",
    ],
    ids=["now-as-a-value", "unrelated-scaling", "seconds-helper", "ms-helper", "an-import", "a-method-named-time"],
)
def test_r05_leaves_a_non_timing_shape_alone(source: str) -> None:
    assert _r05(source) == []


def test_r05_ignores_a_module_outside_the_package() -> None:
    assert _r05("d = (b - a).total_seconds()\n", "scripts/thing.py") == []


def test_r05_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    reasoned = "d = (b - a).total_seconds()  # noqa: R05 reason: x docs/adr/0020\n"
    assert _r05(reasoned) == []
    assert len(_r05("d = (b - a).total_seconds()  # noqa: R05\n")) == 1


def _r10(source: str, path: str = DECODER) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[DecoderIsPure])]


@pytest.mark.parametrize(
    "source",
    [
        "async def decode(line):\n    return []\n",
        "def decode(line):\n    stamp = datetime.now()\n    return []\n",
        "def decode(line):\n    data = open(line.line).read()\n    return []\n",
        "def decode(line):\n    return path.read_text()\n",
        "def decode(line):\n    key = os.environ['HOME']\n    return []\n",
        "def decode(line):\n    return subprocess.run(['ls'])\n",
        "def decode(line):\n    return random.uniform(0, 1)\n",
        "class D(JsonLineDecoder):\n    def decode_event(self, event, line):\n        return [time.monotonic()]\n",
        "async def decode_event(event, line):\n    return []\n",
        "class D(JsonLineDecoder):\n    def flush(self, outcome):\n        return [datetime.now()]\n",
        "class D(JsonLineDecoder):\n    def decode_followed(self, event, line):\n        return [open(line.line)]\n",
    ],
    ids=[
        "async-decode",
        "clock-read",
        "builtin-open",
        "path-read",
        "environ-read",
        "subprocess-run",
        "random-draw",
        "clock-in-decode-event",
        "async-decode-event",
        "clock-in-flush",
        "open-in-decode-followed",
    ],
)
def test_r10_names_an_impure_decoder(source: str) -> None:
    assert _r10(source), source


def test_r10_names_an_await_inside_a_decoder() -> None:
    assert len(_r10("async def decode(line):\n    await queue.get()\n    return []\n")) == 2


def test_r10_names_a_pricing_import_in_a_decoding_module() -> None:
    assert len(_r10("from coder_eval.kernel.pricing import price_turn\n\n\ndef decode(line):\n    return []\n")) == 1
    assert len(_r10("import coder_eval.kernel.pricing\n\n\ndef decode(line):\n    return []\n")) == 1


def test_r10_leaves_a_pricing_import_alone_in_a_module_with_no_decoder() -> None:
    assert _r10("from coder_eval.kernel.pricing import price_turn\n\n\ndef build(line):\n    return []\n") == []


@pytest.mark.parametrize(
    "source",
    [
        "def decode_line(line):\n    return datetime.now()\n",
        "def decode(line):\n    now = line.t\n    return [now]\n",
        "from coder_eval.kernel.facts import TextDelta\n\n\ndef decode(line):\n    return [TextDelta(line.line)]\n",
        "def decode(line):\n    return [json.loads(line.line)]\n",
        "async def other(line):\n    await queue.get()\n\n\ndef decode(line):\n    return []\n",
        "def decode(line):\n    return [stamp(line)]\n\n\ndef stamp(line):\n    return datetime.now()\n",
    ],
    ids=[
        "a-differently-named-function",
        "now-as-a-variable",
        "a-facts-import",
        "pure-parsing",
        "an-async-sibling-that-is-not-the-decoder",
        "known-miss-a-clock-reached-through-a-helper",
    ],
)
def test_r10_leaves_a_pure_decoder_alone(source: str) -> None:
    assert _r10(source) == []


def test_r10_ignores_a_module_outside_the_package() -> None:
    assert _r10("def decode(line):\n    return datetime.now()\n", "scripts/thing.py") == []


@pytest.mark.parametrize(
    "path",
    [
        "harnesses/coder_eval_pi/coder_eval_pi/decode.py",
        "vendors/uipath/coder_eval_uipath/decode.py",
        "src/coder_eval/harness/decode.py",
    ],
    ids=["a-harness", "a-vendor", "the-package"],
)
def test_r10_reaches_every_place_a_decoder_may_live(path: str) -> None:
    """A built-in harness is an SPI package under `harnesses/`, so the rule must see it there."""
    assert len(_r10("def decode(line):\n    return datetime.now()\n", path)) == 1


def test_r10_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    reasoned = "def decode(line):\n    return datetime.now()  # noqa: R10 reason: x docs/adr/0020\n"
    assert _r10(reasoned) == []
    assert len(_r10("def decode(line):\n    return datetime.now()  # noqa: R10\n")) == 1


def _r06(source: str, path: str = OUTSIDE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[ExplicitStdinAndEnv])]


@pytest.mark.parametrize(
    "call",
    [
        "asyncio.create_subprocess_exec('ls')",
        "asyncio.create_subprocess_shell('ls')",
        "subprocess.run(['ls'])",
        "subprocess.Popen(['ls'])",
        "subprocess.call(['ls'])",
        "subprocess.check_call(['ls'])",
        "subprocess.check_output(['ls'])",
        "subprocess.Popen(['ls'], **options)",
        "import subprocess as sp\nsp.run(['ls'])",
        "from subprocess import run\nrun(['ls'])",
        "from subprocess import Popen as P\nP(['ls'])",
        "from asyncio import create_subprocess_exec as spawn\nspawn('ls')",
        "asyncio.subprocess.create_subprocess_exec('ls')",
    ],
    ids=[
        "exec",
        "shell",
        "run",
        "popen",
        "call",
        "check-call",
        "check-output",
        "known-false-alarm-stdin-in-kwargs",
        "a-module-alias",
        "a-from-import",
        "a-renamed-from-import",
        "a-renamed-asyncio-spawner",
        "the-asyncio-submodule",
    ],
)
def test_r06_names_a_spawn_that_inherits_stdin(call: str) -> None:
    assert len(_r06(f"{call}\n")) == 1


@pytest.mark.parametrize(
    "call",
    [
        "subprocess.run(['ls'], stdin=subprocess.DEVNULL)",
        "asyncio.create_subprocess_exec('ls', stdin=PIPE)",
        "env.run('ls', timeout_seconds=1, env={})",
        "workspace.run('ls', timeout_seconds=1, env=mapping)",
        "runner.run(case)",
        "asyncio.run(main())",
        "run(['ls'])",
        "from asyncio import run\nrun(main())",
    ],
    ids=[
        "devnull",
        "pipe",
        "an-environment",
        "a-workspace",
        "an-unrelated-run",
        "an-event-loop",
        "an-unimported-bare-name",
        "an-imported-event-loop",
    ],
)
def test_r06_leaves_an_explicit_or_unrelated_call_alone(call: str) -> None:
    assert _r06(f"{call}\n") == []


@pytest.mark.parametrize(
    "call",
    [
        "env.run(cmd, env=os.environ)",
        "workspace.run(cmd, env=dict(os.environ))",
        "env.exec(cmd, env=os.environ.copy())",
        "env.exec_stream(cmd, env={**os.environ})",
        "CliLaunch(env=os.environ.copy())",
        "AdapterLaunch(env=environ)",
    ],
    ids=["run", "run-copied", "exec", "exec-stream", "a-launch", "a-bare-environ"],
)
def test_r06_names_a_host_environment_handed_to_a_command(call: str) -> None:
    assert len(_r06(f"{call}\n")) == 1


@pytest.mark.parametrize(
    "source",
    [
        "env.exec(cmd, env={'A': 'b'})\n",
        "value = os.environ.get('X')\n",
        "environ = collect()\n",
        "env.exec(cmd, cwd=os.environ['HOME'])\n",
        "def host_env():\n    return os.environ\n\n\nenv.run(cmd, env=host_env())\n",
        "options = {'env': os.environ}\nenv.run(cmd, **options)\n",
    ],
    ids=[
        "an-explicit-mapping",
        "a-read-outside-a-call",
        "an-assignment",
        "another-keyword",
        "known-miss-a-helper-that-returns-environ",
        "known-miss-env-in-kwargs",
    ],
)
def test_r06_leaves_an_explicit_environment_alone(source: str) -> None:
    assert _r06(source) == []


def test_r06_ignores_a_module_outside_the_scoped_paths() -> None:
    assert _r06("subprocess.run(['ls'])\n", "scripts/thing.py") == []


@pytest.mark.parametrize(
    "path",
    [
        "harnesses/coder_eval_claude/coder_eval_claude/launch.py",
        "vendors/uipath/coder_eval_uipath/launch.py",
        "src/coder_eval/harness/launch.py",
    ],
    ids=["a-harness", "a-vendor", "the-package"],
)
def test_r06_reaches_every_place_a_harness_may_live(path: str) -> None:
    assert len(_r06("subprocess.run(['ls'])\n", path)) == 1


def test_r06_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    reasoned = "subprocess.run(['ls'])  # noqa: R06 reason: x docs/design/" + "architecture.md#environment\n"
    assert _r06(reasoned) == []
    assert len(_r06("subprocess.run(['ls'])  # noqa: R06\n")) == 1


def test_a_noqa_after_a_pyright_comment_still_suppresses() -> None:
    source = (
        "subprocess.run(['ls'])  # pyright: ignore[x]  # noqa: R06 reason: x docs/design/"
        + "architecture.md#environment\n"
    )
    assert _r06(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "asyncio.create_subprocess_exec('ls', stdin=DEVNULL, stdout=PIPE)\n",
        "asyncio.create_subprocess_shell('ls', stdin=DEVNULL, stderr=asyncio.subprocess.PIPE)\n",
        "from asyncio import create_subprocess_exec as spawn\nspawn('ls', stdin=DEVNULL, stdout=PIPE)\n",
    ],
    ids=["stdout", "stderr", "a-renamed-spawner"],
)
def test_r06_names_an_asyncio_pipe_without_a_line_limit(source: str) -> None:
    messages = _r06(source)
    assert len(messages) == 1
    assert "limit=" in messages[0]


@pytest.mark.parametrize(
    "call",
    [
        "asyncio.create_subprocess_exec('ls', stdin=DEVNULL, stdout=PIPE, limit=LIMIT)",
        "asyncio.create_subprocess_exec('ls', stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)",
        "asyncio.create_subprocess_exec('ls', stdin=DEVNULL)",
        "subprocess.run(['ls'], stdin=DEVNULL, stdout=subprocess.PIPE)",
        "asyncio.create_subprocess_exec('ls', stdin=PIPE)",
        "asyncio.create_subprocess_exec('ls', stdin=DEVNULL, **kwargs)",
    ],
    ids=["a-limit", "devnull", "no-stream", "a-synchronous-spawn", "only-stdin-piped", "known-miss-pipe-in-kwargs"],
)
def test_r06_leaves_a_limited_or_unpiped_asyncio_spawn_alone(call: str) -> None:
    assert _r06(f"{call}\n") == []


def _r17(source: str, path: str = OUTSIDE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[TextSubprocessNamesEncoding])]


@pytest.mark.parametrize(
    "call",
    [
        "subprocess.run(['ls'], text=True)",
        "subprocess.call(['ls'], text=True)",
        "subprocess.check_call(['ls'], text=True)",
        "subprocess.check_output(['ls'], text=True)",
        "subprocess.Popen(['ls'], text=True)",
        "subprocess.run(['ls'], universal_newlines=True)",
        "subprocess.Popen(['ls'], text=True, **options)",
        "subprocess.run(['ls'], errors='replace')",
        "subprocess.run(['ls'], text=True, encoding=None)",
        "import subprocess as sp\nsp.run(['ls'], text=True)",
        "from subprocess import check_output\ncheck_output(['ls'], text=True)",
    ],
    ids=[
        "run",
        "call",
        "check-call",
        "check-output",
        "popen",
        "universal-newlines",
        "known-false-alarm-kwargs",
        "errors-alone",
        "encoding-none",
        "a-module-alias",
        "a-from-import",
    ],
)
def test_r17_names_a_text_call_without_an_encoding(call: str) -> None:
    assert len(_r17(f"{call}\n")) == 1


@pytest.mark.parametrize(
    "call",
    [
        "subprocess.run(['ls'], text=True, encoding='utf-8')",
        "subprocess.run(['ls'])",
        "subprocess.run(['ls'], text=False)",
        "subprocess.run(['ls'], text=flag)",
        "asyncio.create_subprocess_exec('ls')",
        "other.run(['ls'], text=True)",
        "subprocess.run(['ls'], errors=None)",
        "from asyncio import create_subprocess_exec as spawn\nspawn('ls', text=True)",
    ],
    ids=[
        "encoded",
        "bytes",
        "text-false",
        "a-dynamic-mode",
        "asyncio",
        "another-receiver",
        "errors-none",
        "an-asyncio-alias",
    ],
)
def test_r17_leaves_an_encoded_or_bytes_call_alone(call: str) -> None:
    assert _r17(f"{call}\n") == []


def test_r17_judges_a_tool_and_a_plugin_test() -> None:
    """R17 has no scope filter: every file of the ladder roots is judged."""
    for path in ("tools/generate/adrs.py", "harnesses/coder_eval_codex/tests/test_codex_adapter.py"):
        assert len(_r17("subprocess.run(['ls'], text=True)\n", path)) == 1


def test_r17_a_noqa_with_a_reason_and_an_adr_suppresses() -> None:
    reasoned = "subprocess.run(['ls'], text=True)  # noqa: R17 reason: x docs/adr/0020\n"
    assert _r17(reasoned) == []
    assert len(_r17("subprocess.run(['ls'], text=True)  # noqa: R17\n")) == 1


def test_r02_exempts_the_environment_layer_from_the_write_check_only() -> None:
    """The layer writes the agent's files and its own scratch, never a record (arch#environment)."""
    assert _r02("shutil.copytree(a, b)\npath.write_text(x)\n", ENV_MODULE) == []
    assert len(_r02('name = "run.json"\n', ENV_MODULE)) == 1


def test_r06_docker_never_signals_pid_1() -> None:
    """The only `kill`-shaped call in the docker driver is `docker rm -f` inside ``stop()``.

    Everything else signals ``inner_pid``'s group, which `interrupt` and `kill` refuse to do when it
    is absent — so the container's own pid 1 is unreachable by construction (arch#docker).
    """
    import ast

    docker = SRC / "env" / "docker.py"
    tree = ast.parse(docker.read_text(encoding="utf-8"))
    stop_spans = [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == "stop"
    ]
    stray = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and node.value == "kill"
        and not any(start <= node.lineno <= end for start, end in stop_spans)
    ]
    assert stray == [], f"a 'kill' literal outside stop() at line(s) {stray}"


PLUGIN = "harnesses/coder_eval_pi/coder_eval_pi/harness.py"
VENDOR = "vendors/uipath/coder_eval_uipath/delegate.py"


def _r07(source: str, path: str = OUTSIDE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[NoKindNameOutsidePlugins])]


@pytest.mark.parametrize(
    "source",
    [
        'Kind = Literal["codex"]\n',
        'if kind == "pi":\n    pass\n',
        'found = "opencode" in kinds\n',
        'match kind:\n    case "codex":\n        pass\n',
        'TABLE = {"codex": 1}\n',
        'KINDS = frozenset({"pi"})\n',
        'config = build(type="claude-code")\n',
        'HELP = 1\n"""codex"""\n',
    ],
    ids=[
        "literal",
        "comparison",
        "membership",
        "match-case",
        "dict-key",
        "frozenset",
        "keyword",
        "known-false-alarm-an-attribute-docstring",
    ],
)
def test_r07_names_a_kind_spelled_in_the_package(source: str) -> None:
    assert len(_r07(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        '"""The codex harness reports usage per generation."""\n',
        'Isolation = Literal["none", "container"]\n',
        'kind = "claude-" + "code"\n',
        'source = "none"\n',
    ],
    ids=["a-docstring", "the-agentless-word", "assembled-at-runtime", "the-agentless-kind"],
)
def test_r07_leaves_a_sound_shape_alone(source: str) -> None:
    assert _r07(source) == []


BASELINE_CHECKOUT = "/Users/x/src/coder_eval"
"""A checkout at the path this project reserves for the read-only baseline: every file under it
spells ``src/coder_eval`` before its own tree begins."""


def test_r07_ignores_a_module_outside_the_package() -> None:
    assert _r07('kind = "codex"\n', PLUGIN) == []


@pytest.mark.parametrize(
    "path",
    [
        f"{BASELINE_CHECKOUT}/{PLUGIN}",
        f"{BASELINE_CHECKOUT}/{VENDOR}",
        f"{BASELINE_CHECKOUT}/harnesses/coder_eval_pi/tests/test_x.py",
    ],
    ids=["a-plugin", "a-vendor", "a-plugin-test"],
)
def test_r07_skips_a_plugin_in_a_checkout_that_spells_the_package_in_its_own_path(path: str) -> None:
    """A plugin may name its own kind, whatever the checkout's directory is called."""
    assert _r07('Kind = Literal["pi"]\n', path) == []


def test_r07_still_reaches_the_package_inside_such_a_checkout() -> None:
    assert len(_r07('kind = "codex"\n', f"{BASELINE_CHECKOUT}/src/coder_eval/cli/example.py")) == 1


def test_a_rule_sees_the_path_relative_to_the_repository() -> None:
    seen: list[str] = []

    class Recorder(BaseRule):
        id = "R99"

        @override
        def visit_Module(self, node: ast.Module) -> None:
            seen.append(self.filepath)

    check_file(REPO / "tools" / "workspace.py", rules=[Recorder])
    assert seen == ["tools/workspace.py"]


def test_rule_path_keeps_a_path_outside_the_repository(tmp_path: Path) -> None:
    assert rule_path(tmp_path / "a.py") == (tmp_path / "a.py").as_posix()


@pytest.mark.parametrize("tree", EXTENSION_TREES)
def test_a_checkout_under_a_tree_named_directory_judges_no_tool(tree: str) -> None:
    assert _r06("subprocess.run(['ls'])\n", f"/home/u/{tree}/coder_eval2/tools/a.py") == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/coder_eval/env/a.py", True),
        ("harnesses/coder_eval_x/coder_eval_x/a.py", True),
        ("harnesses/coder_eval_x/tests/test_a.py", True),
        ("vendors/uipath/coder_eval_uipath/a.py", True),
        ("tools/a.py", False),
        ("src/coder_eval_adapter/a.py", False),
    ],
    ids=["the-package", "a-plugin-package", "a-plugin-test", "a-vendor-package", "a-tool", "the-adapter-package"],
)
def test_in_source_reaches_the_package_and_each_plugin_tree(path: str, expected: bool) -> None:
    assert in_source(path) is expected


@pytest.mark.parametrize("tree", EXTENSION_TREES)
def test_a_package_directory_named_like_a_tree_stays_in_the_package(tree: str) -> None:
    """Only a ``<tree>/<dist>/coder_eval_*/`` path is plugin code, so ``src/coder_eval/<tree>/`` keeps R07 and R15."""
    assert in_the_package_tree(f"src/coder_eval/{tree}/x.py")
    assert in_a_plugin_tree(f"{tree}/d/coder_eval_d/x.py")


def test_r07_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    assert _r07('kind = "codex"  # noqa: R07 reason: x docs/adr/0020\n') == []
    assert len(_r07('kind = "codex"  # noqa: R07\n')) == 1


def test_r07_reads_the_kinds_from_the_entry_points() -> None:
    """The rule names no kind of its own, so a new plugin widens it without an edit."""
    from coder_eval.harness.registry import registry

    model_kinds = [kind for kind, cls in registry().items() if not cls.config_model.agentless]
    assert model_kinds
    assert all(_r07(f'kind = "{kind}"\n') for kind in model_kinds)


def test_r07_refuses_to_run_with_no_harness_installed() -> None:
    """A rule that passes because nothing is registered is a rule that gates nothing."""
    from coder_eval.harness.registry import _reset_for_tests, load_harnesses

    try:
        _reset_for_tests()
        load_harnesses(entry_points=lambda group: [])
        with pytest.raises(RuntimeError, match="would pass vacuously"):
            NoKindNameOutsidePlugins(OUTSIDE)
    finally:
        _reset_for_tests()
        load_harnesses()


ADAPTER_BASE = "src/coder_eval_adapter/base.py"
PLUGIN_ADAPTER = "harnesses/coder_eval_codex/coder_eval_codex/adapter.py"


def _r16(source: str, path: str = ADAPTER_BASE) -> list[str]:
    return [violation.message for violation in check_source(source, path, rules=[AdapterImports])]


@pytest.mark.parametrize(
    "source",
    [
        "import asyncio\nimport json\n",
        "from __future__ import annotations\n",
        "import importlib.metadata\n",
        "from coder_eval_adapter import base\n",
        "import coder_eval_adapter.base\n",
        "from . import base\n",
    ],
    ids=["stdlib", "future", "a-stdlib-submodule", "its-own-package", "its-own-module", "relative"],
)
def test_r16_a_standard_library_only_base_passes(source: str) -> None:
    assert _r16(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "import coder_eval\n",
        "from coder_eval.harness import launch\n",
        "import openai_codex\n",
        "def f():\n    from coder_eval_codex import contract\n",
    ],
    ids=["coder-eval", "a-coder-eval-module", "a-vendor-sdk", "inside-a-function"],
)
def test_r16_a_non_standard_import_in_the_base_is_named(source: str) -> None:
    assert len(_r16(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "from coder_eval_codex.contract import X\n",
        "import coder_eval\n",
        "from coder_eval.spi import AdapterHarness\n",
        "from .contract import X\n",
        "from . import contract\n",
    ],
    ids=["its-own-plugin", "coder-eval", "the-spi", "relative-module", "relative-package"],
)
def test_r16_coder_eval_code_in_a_plugin_adapter_is_named(source: str) -> None:
    assert len(_r16(source, PLUGIN_ADAPTER)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "import openai_codex\n",
        "from openai_codex.api import Sandbox\n",
        "from coder_eval_adapter import base\n",
        "import asyncio\n",
    ],
    ids=["its-sdk", "an-sdk-module", "the-adapter-package", "stdlib"],
)
def test_r16_a_plugin_adapter_may_import_its_sdk_and_the_adapter_package(source: str) -> None:
    assert _r16(source, PLUGIN_ADAPTER) == []


@pytest.mark.parametrize(
    "path",
    [
        "harnesses/coder_eval_codex/coder_eval_codex/harness.py",
        "harnesses/coder_eval_codex/tests/adapter.py",
        "harnesses/coder_eval_codex/coder_eval_codex/sub/adapter.py",
        "src/coder_eval/harness/adapter.py",
        "tests/unit/adapter/test_base.py",
    ],
    ids=["a-plugin-module", "a-plugin-test", "a-nested-adapter", "a-core-module", "a-test"],
)
def test_r16_judges_only_the_adapter_package_and_a_plugin_adapter(path: str) -> None:
    assert _r16("import coder_eval\nfrom . import x\n", path) == []


def test_r16_cannot_see_a_dynamic_import() -> None:
    """A blind spot: a module named in a string is not an import statement."""
    assert _r16('importlib.import_module("coder_eval")\n') == []


def test_r16_is_suppressed_only_with_a_reason_and_an_adr() -> None:
    assert _r16("import coder_eval  # noqa: R16 reason: x docs/adr/0020\n") == []
    assert len(_r16("import coder_eval  # noqa: R16\n")) == 1

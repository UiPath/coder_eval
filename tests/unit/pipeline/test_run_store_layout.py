"""Every path the store derives for a key, and the plan as the source of truth for keys."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import (
    ARTIFACTS_DIR,
    GRADE_LOG,
    JUDGE_DIR,
    PLAN_JSON,
    RUN_ID_FORMAT,
    STREAM_JSONL,
    TASK_LOG,
    RunStoreError,
    key_of,
    replicate_dir,
    run_id_at,
    run_id_of,
    run_root_of,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.routing import BedrockRoute
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.plan import Routes
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, UNPLANNED
from tests.unit.resolve.conftest import base_task_dict


@pytest.mark.parametrize(
    ("replicate", "expected"),
    [(0, "00"), (1, "01"), (9, "09"), (10, "10"), (99, "99"), (100, "100")],
    ids=str,
)
def test_a_replicate_directory_is_zero_padded_to_two_digits(replicate: int, expected: str) -> None:
    key = ReplicateKey(variant_id="v", task_id="t", replicate=replicate)
    assert replicate_dir(Path("/runs/r"), key).name == expected


def test_the_replicate_directory_is_variant_then_task_then_index() -> None:
    key = ReplicateKey(variant_id="baseline", task_id="smoke", replicate=2)
    assert replicate_dir(Path("/runs/r"), key) == Path("/runs/r/baseline/smoke/02")


def test_every_caller_path_sits_under_the_replicate_directory(store: RunStore) -> None:
    directory = store.replicate_dir(KEY_A)
    assert store.task_log_path(KEY_A) == directory / TASK_LOG
    assert store.grade_log_path(KEY_A) == directory / GRADE_LOG
    assert store.stream_path(KEY_A) == directory / STREAM_JSONL
    assert store.artifacts_dir(KEY_A) == directory / ARTIFACTS_DIR
    assert store.judge_transcript_path(KEY_A, 1, 2) == directory / JUDGE_DIR / "1-2.yaml"


def test_the_plan_lands_at_the_run_root(store: RunStore) -> None:
    assert (store.run_dir / PLAN_JSON).is_file()


def test_writing_a_key_the_plan_does_not_carry_is_refused(store: RunStore) -> None:
    from tests.unit.pipeline.conftest import execution_for

    with pytest.raises(RunStoreError, match="is not in the plan"):
        store.write_execution(UNPLANNED, execution_for(UNPLANNED))


def test_a_store_without_a_plan_refuses_to_read_one(tmp_path: Path) -> None:
    with pytest.raises(RunStoreError, match="does not exist"):
        RunStore(tmp_path / "empty", redactor=Redactor()).read_plan()


def test_a_stored_plan_edited_to_hold_a_bad_regex_does_not_read(tmp_path: Path) -> None:
    criterion = {"type": "file_matches_regex", "path": "out.txt", "pattern": "ok", "description": "d"}
    task = TaskDefinition(**(base_task_dict() | {"success_criteria": [criterion]}))
    RunStore(tmp_path / "run", redactor=Redactor()).write_plan(
        factories.plan(tasks=[factories.task_plan(key=KEY_A, task=task, load_error=None)])
    )
    path = tmp_path / "run" / PLAN_JSON
    path.write_text(path.read_text(encoding="utf-8").replace('"pattern": "ok"', '"pattern": "["'), encoding="utf-8")
    with pytest.raises(ValidationError, match=r"file_matches_regex\.pattern is not a valid regex"):
        RunStore(tmp_path / "run", redactor=Redactor()).read_plan()


def test_a_stored_plan_edited_to_move_the_bedrock_host_does_not_read(tmp_path: Path) -> None:
    routes = Routes(agent=BedrockRoute(region="eu-north-1"))
    RunStore(tmp_path / "run", redactor=Redactor()).write_plan(
        factories.plan(tasks=[factories.task_plan(key=KEY_A, routes=routes)])
    )
    path = tmp_path / "run" / PLAN_JSON
    text = path.read_text(encoding="utf-8")
    assert '"region": "eu-north-1"' in text
    path.write_text(text.replace('"region": "eu-north-1"', '"region": "evil.example/"'), encoding="utf-8")
    with pytest.raises(ValidationError, match=r"(?s)region.*String should match pattern"):
        RunStore(tmp_path / "run", redactor=Redactor()).read_plan()


def test_the_constructor_creates_nothing(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor())
    assert not store.run_dir.exists()


class TestTheReverseMap:
    def test_key_of_reads_back_a_nested_task_id(self, tmp_path: Path) -> None:
        key = ReplicateKey(variant_id="v", task_id="suite/row-3", replicate=7)
        assert key_of(tmp_path, replicate_dir(tmp_path, key)) == key

    def test_key_of_resolves_a_linked_run_root(self, tmp_path: Path) -> None:
        key = ReplicateKey(variant_id="v", task_id="t", replicate=0)
        directory = replicate_dir(tmp_path / "real", key)
        directory.mkdir(parents=True)
        (tmp_path / "link").symlink_to(tmp_path / "real")
        assert key_of(tmp_path / "link", directory) == key

    @pytest.mark.parametrize(
        "relative",
        ["v/00", "v/t/notes", "v/t/\u00b2", "../elsewhere/t/00"],
        ids=["two-parts", "not-numeric", "not-ascii", "outside"],
    )
    def test_key_of_refuses_a_path_that_is_no_replicate_directory(self, tmp_path: Path, relative: str) -> None:
        with pytest.raises(RunStoreError, match="is not a replicate directory of"):
            key_of(tmp_path / "run", tmp_path / "run" / relative)

    def test_run_root_of_finds_the_nearest_plan(self, tmp_path: Path) -> None:
        (tmp_path / "outer" / "inner" / "v" / "t" / "00").mkdir(parents=True)
        (tmp_path / "outer" / PLAN_JSON).write_text("{}", encoding="utf-8")
        (tmp_path / "outer" / "inner" / PLAN_JSON).write_text("{}", encoding="utf-8")
        assert run_root_of(tmp_path / "outer" / "inner" / "v" / "t" / "00") == tmp_path / "outer" / "inner"
        assert run_root_of(tmp_path / "outer") == tmp_path / "outer"

    def test_run_root_of_is_none_without_a_plan(self, tmp_path: Path) -> None:
        assert run_root_of(tmp_path / "nothing" / "here") is None

    def test_the_run_id_format_names_a_run_directory(self) -> None:
        moment = datetime(2026, 3, 15, 9, 8, 7, tzinfo=UTC)
        assert run_id_at(moment) == "2026-03-15_09-08-07"
        assert datetime.strptime(f"{run_id_at(moment)}+0000", f"{RUN_ID_FORMAT}%z") == moment

    def test_a_run_directory_named_as_a_run_id_names_the_run(self) -> None:
        assert run_id_of(Path("runs/2026-01-02_03-04-05")) == "2026-01-02_03-04-05"

    @pytest.mark.parametrize("name", ["my-run", "2026-13-40_25-61-61", "2026-1-2_3-4-5"])
    def test_any_other_run_directory_name_is_no_run_id(self, name: str) -> None:
        assert run_id_of(Path("runs") / name) is None

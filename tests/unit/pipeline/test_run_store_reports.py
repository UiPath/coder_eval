"""The store's rendering surface: the three run pages, a replicate's task page, the out-of-run
export, and the judge transcript read-back."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import REDACTED, Redactor
from coder_eval.pipeline.run_layout import JUDGE_DIR, REPORT_NAMES, RUN_JSON, TASK_HTML, RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import ReplicateKey
from tests.unit.pipeline.conftest import KEY_A, UNPLANNED, plan_for
from tests.unit.pipeline.test_run_store_judge_transcript import transcript


@pytest.mark.parametrize("name", sorted(REPORT_NAMES))
def test_write_report_writes_each_page_and_answers_its_path(store: RunStore, name: str) -> None:
    path = store.write_report(name, "first")
    assert path == store.run_dir / name
    assert path.read_text(encoding="utf-8") == "first"
    store.write_report(name, "second")
    assert path.read_text(encoding="utf-8") == "second"
    assert sorted(p.name for p in store.run_dir.iterdir() if p.name.endswith(".tmp")) == []


@pytest.mark.parametrize("name", ["plan.json", RUN_JSON, "../x.md", TASK_HTML, "notes.md"])
def test_write_report_refuses_any_other_name(store: RunStore, name: str) -> None:
    with pytest.raises(RunStoreError):
        store.write_report(name, "text")


def test_task_report_href_is_relative_to_the_run(store: RunStore) -> None:
    assert store.task_report_href(KEY_A) == f"default/smoke/00/{TASK_HTML}"


def test_task_report_href_keeps_a_dataset_grouping(tmp_path: Path) -> None:
    key = ReplicateKey(variant_id="default", task_id="t/row1", replicate=0)
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_plan(plan_for(key))
    assert store.task_report_href(key) == f"default/t/row1/00/{TASK_HTML}"


def test_write_task_report_writes_into_the_replicate_directory(store: RunStore) -> None:
    path = store.write_task_report(KEY_A, "<html></html>")
    assert path == store.replicate_dir(KEY_A) / TASK_HTML
    assert path.read_text(encoding="utf-8") == "<html></html>"
    assert store.run_dir / store.task_report_href(KEY_A) == path


def test_write_task_report_refuses_an_unplanned_key(store: RunStore) -> None:
    with pytest.raises(RunStoreError):
        store.write_task_report(UNPLANNED, "<html></html>")


def test_export_file_creates_missing_parents(store: RunStore, tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "junit.xml"
    assert store.export_file(target, "<xml/>") == target
    assert target.read_text(encoding="utf-8") == "<xml/>"


def test_export_file_replaces_a_symlink_rather_than_writing_through_it(store: RunStore, tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    link = tmp_path / "out.md"
    link.symlink_to(victim)
    store.export_file(link, "new")
    assert victim.read_text(encoding="utf-8") == "keep"
    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "new"


def test_export_file_redacts_like_every_store_write(tmp_path: Path) -> None:
    secret = "shell-" + "s" * 12
    store = RunStore(tmp_path / "run", redactor=Redactor(frozenset({secret})))
    out = store.export_file(tmp_path / "out.md", f"the key is {secret}")
    assert out.read_text(encoding="utf-8") == f"the key is {REDACTED}"


def test_read_judge_transcript_round_trips_a_written_one(store: RunStore) -> None:
    original = transcript(duration_seconds=1.5)
    name = store.write_judge_transcript(KEY_A, 1, 0, original)
    assert store.read_judge_transcript(KEY_A, name) == original


VALID = "raw_verdict: x\njudge_system_prompt: y\njudge_prompt: z\n"
"""A transcript that validates, so only the containment check can refuse a name that reaches it."""


def _valid_at(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(VALID, encoding="utf-8")
    return path


def _dotdot(store: RunStore) -> str:
    _valid_at(store.run_dir / "x.yaml")
    return "../../../x.yaml"


def _absolute(store: RunStore) -> str:
    return str(_valid_at(store.run_dir / "x.yaml"))


def _outside_judge(store: RunStore) -> str:
    _valid_at(store.replicate_dir(KEY_A) / "outside.yaml")
    return "outside.yaml"


def _symlink_out(store: RunStore) -> str:
    outside = _valid_at(store.replicate_dir(KEY_A) / "outside.yaml")
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "link.yaml").symlink_to(outside)
    return f"{JUDGE_DIR}/link.yaml"


def _judge_dir_symlinked_out(store: RunStore) -> str:
    outside = store.run_dir.parent / "elsewhere"
    _valid_at(outside / "1-0.yaml")
    (store.replicate_dir(KEY_A) / JUDGE_DIR).symlink_to(outside, target_is_directory=True)
    return f"{JUDGE_DIR}/1-0.yaml"


def _invalid_yaml(store: RunStore) -> str:
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").write_text("a: [unclosed\n", encoding="utf-8")
    return f"{JUDGE_DIR}/1-0.yaml"


def _yaml_list(store: RunStore) -> str:
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").write_text("- one\n- two\n", encoding="utf-8")
    return f"{JUDGE_DIR}/1-0.yaml"


def _deeply_nested(store: RunStore) -> str:
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").write_text("x: " + "[" * 2000 + "]" * 2000, encoding="utf-8")
    return f"{JUDGE_DIR}/1-0.yaml"


def _aliased(store: RunStore) -> str:
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    text = "judge_prompt: &p a prompt\nraw_verdict: *p\n"
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").write_text(text, encoding="utf-8")
    return f"{JUDGE_DIR}/1-0.yaml"


def _invalid_transcript(store: RunStore) -> str:
    (store.replicate_dir(KEY_A) / JUDGE_DIR).mkdir(parents=True)
    (store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").write_text("raw_verdict: 3\n", encoding="utf-8")
    return f"{JUDGE_DIR}/1-0.yaml"


@pytest.mark.parametrize(
    "make_name",
    [
        lambda store: f"{JUDGE_DIR}/9-9.yaml",
        _dotdot,
        _absolute,
        _outside_judge,
        _symlink_out,
        _judge_dir_symlinked_out,
        _invalid_yaml,
        _yaml_list,
        _deeply_nested,
        _aliased,
        _invalid_transcript,
    ],
    ids=[
        "missing",
        "dotdot",
        "absolute",
        "outside-judge",
        "symlink-out",
        "judge-dir-symlinked-out",
        "invalid-yaml",
        "yaml-list",
        "deeply-nested",
        "an-alias",
        "invalid",
    ],
)
def test_read_judge_transcript_answers_none_with_one_warning(
    store: RunStore, caplog: pytest.LogCaptureFixture, make_name: Callable[[RunStore], str]
) -> None:
    store.replicate_dir(KEY_A).mkdir(parents=True, exist_ok=True)
    name = make_name(store)
    with caplog.at_level(logging.WARNING, logger="coder_eval.pipeline.run_store"):
        assert store.read_judge_transcript(KEY_A, name) is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

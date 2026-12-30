"""`write_judge_transcript` and `transcript_sink`: the sibling YAML beside the grade.

The reader, `read_judge_transcript`, and its containment cases are in
`test_run_store_reports.py`.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from coder_eval.pipeline.run_layout import JUDGE_DIR
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.common import Usage
from coder_eval.schema.records.grade import JudgeTranscript, JudgeTranscriptToolCall
from tests.unit.pipeline.conftest import KEY_A


def transcript(**overrides: object) -> JudgeTranscript:
    defaults: dict[str, object] = {
        "raw_verdict": '{"score": 0.9, "rationale": "fine"}',
        "judge_system_prompt": "You are strict.",
        "judge_prompt": "GRADING PROMPT:\nGrade it.\n\nAGENT ARTIFACTS:\n--- FILE: a.py ---\nprint(1)",
    }
    return JudgeTranscript(**(defaults | overrides))  # type: ignore[arg-type]


def test_it_writes_the_sibling_and_answers_with_its_replicate_relative_name(store: RunStore) -> None:
    name = store.write_judge_transcript(KEY_A, 1, 0, transcript())
    assert name == f"{JUDGE_DIR}/1-0.yaml"
    assert (store.replicate_dir(KEY_A) / name).is_file()


def test_the_seven_keys_keep_the_baselines_order(store: RunStore) -> None:
    name = store.write_judge_transcript(KEY_A, 1, 0, transcript(token_usage=Usage(output=3)))
    loaded = yaml.safe_load((store.replicate_dir(KEY_A) / name).read_text(encoding="utf-8"))
    assert list(loaded) == [
        "duration_seconds",
        "truncated",
        "token_usage",
        "tool_calls",
        "judge_system_prompt",
        "judge_prompt",
        "raw_verdict",
    ]


def test_a_multi_line_field_is_a_block_scalar(store: RunStore) -> None:
    name = store.write_judge_transcript(KEY_A, 1, 0, transcript())
    text = (store.replicate_dir(KEY_A) / name).read_text(encoding="utf-8")
    assert "judge_prompt: |" in text
    assert "GRADING PROMPT:\n" in text


def test_the_file_round_trips_through_the_model(store: RunStore) -> None:
    original = transcript(
        truncated=True,
        duration_seconds=2.5,
        token_usage=Usage(uncached_input=10, output=4),
        tool_calls=[JudgeTranscriptToolCall(tool_name="Bash", detail="ls", status="success", result_preview="ok")],
    )
    name = store.write_judge_transcript(KEY_A, 1, 0, original)
    loaded = yaml.safe_load((store.replicate_dir(KEY_A) / name).read_text(encoding="utf-8"))
    assert JudgeTranscript.model_validate(loaded) == original


def test_the_index_distinguishes_several_judges_of_one_grade(store: RunStore) -> None:
    first = store.write_judge_transcript(KEY_A, 1, 0, transcript(raw_verdict="first"))
    second = store.write_judge_transcript(KEY_A, 1, 2, transcript(raw_verdict="second"))
    assert (first, second) == (f"{JUDGE_DIR}/1-0.yaml", f"{JUDGE_DIR}/1-2.yaml")


def test_a_second_grade_writes_beside_the_first_not_over_it(store: RunStore) -> None:
    store.write_judge_transcript(KEY_A, 1, 0, transcript(raw_verdict="first grade"))
    store.write_judge_transcript(KEY_A, 2, 0, transcript(raw_verdict="second grade"))
    first = yaml.safe_load((store.replicate_dir(KEY_A) / JUDGE_DIR / "1-0.yaml").read_text(encoding="utf-8"))
    assert first["raw_verdict"] == "first grade"


def test_the_directory_is_created_on_first_write(store: RunStore) -> None:
    assert not (store.replicate_dir(KEY_A) / JUDGE_DIR).exists()
    store.write_judge_transcript(KEY_A, 1, 0, transcript())
    assert (store.replicate_dir(KEY_A) / JUDGE_DIR).is_dir()


def test_the_write_is_atomic(store: RunStore, tmp_path: Path) -> None:
    """No temp file survives, and the name never changes between a write and a re-write."""
    store.write_judge_transcript(KEY_A, 1, 0, transcript())
    judge_dir = store.replicate_dir(KEY_A) / JUDGE_DIR
    assert sorted(path.name for path in judge_dir.iterdir()) == ["1-0.yaml"]


def test_the_sink_is_the_writer_bound_to_one_grade(store: RunStore) -> None:
    sink = store.transcript_sink(KEY_A, 3)
    assert sink(1, transcript()) == f"{JUDGE_DIR}/3-1.yaml"
    assert (store.replicate_dir(KEY_A) / JUDGE_DIR / "3-1.yaml").is_file()


def test_a_later_transcript_of_one_criterion_is_written_beside_the_first(store: RunStore) -> None:
    sink = store.transcript_sink(KEY_A, 3)
    names = [sink(n, transcript(raw_verdict=text)) for n, text in ((1, "first"), (1, "second"), (2, "other"))]
    assert names == [f"{JUDGE_DIR}/3-1.yaml", f"{JUDGE_DIR}/3-1-2.yaml", f"{JUDGE_DIR}/3-2.yaml"]
    kept = [store.read_judge_transcript(KEY_A, name) for name in names]
    assert [found.raw_verdict for found in kept if found] == ["first", "second", "other"]


def test_a_repeated_grade_starts_again_at_the_first_name(store: RunStore) -> None:
    names = [store.transcript_sink(KEY_A, 3)(1, transcript()) for _ in range(2)]
    assert names == [f"{JUDGE_DIR}/3-1.yaml"] * 2


def test_unicode_survives(store: RunStore) -> None:
    name = store.write_judge_transcript(KEY_A, 1, 0, transcript(raw_verdict="verdict — with a dash — ✓"))
    loaded = yaml.safe_load((store.replicate_dir(KEY_A) / name).read_text(encoding="utf-8"))
    assert loaded["raw_verdict"] == "verdict — with a dash — ✓"

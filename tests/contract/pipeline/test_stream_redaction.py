"""The redaction test: planted secrets reach no file the run store writes.

Every public writer gets a planted value, and every file under the run directory is read back
whole. ``artifacts/`` is left out: it is a byte copy of the workspace, a recorded residual
(ADR 0009). The planted values are built at runtime, so no secret-shaped literal is committed.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from coder_eval.pipeline.redact import REDACTED, TOKEN_PATTERNS, Redactor
from coder_eval.pipeline.run_layout import ARTIFACTS_DIR, RUN_MD
from coder_eval.pipeline.run_store import RunStore, current_replicate
from coder_eval.schema.records.common import ErrorCategory, Outcome
from coder_eval.schema.records.execution import ExecutionError
from coder_eval.schema.records.grade import JudgeTranscript
from coder_eval.schema.records.stream import HarnessLine
from tests.factories import KEY, T0, execution, grade, plan, trajectory


API_KEY = "sk-ant-" + "p" * 30
CUSTOM_TOKEN = "planted-" + "q" * 16
GITHUB_TOKEN = "ghp_" + "r" * 30
PLANTED = (API_KEY, CUSTOM_TOKEN, GITHUB_TOKEN)


def _write_everything(run_dir: Path) -> RunStore:
    store = RunStore(
        run_dir, redactor=Redactor.from_environ({"ANTHROPIC_API_KEY": API_KEY, "CUSTOM_TOKEN": CUSTOM_TOKEN})
    )
    store.write_plan(plan())
    payload = json.dumps({"type": "assistant", "text": f"key {API_KEY} token {CUSTOM_TOKEN} gh {GITHUB_TOKEN}"})
    store.append_stream_line(KEY, HarnessLine(t=T0.replace(tzinfo=None), turn=1, attempt=1, src="stdout", line=payload))
    error = ExecutionError(category=ErrorCategory.AGENT_AUTH_ERROR, message=f"401 for {API_KEY}")
    store.write_execution(KEY, execution(outcome=Outcome.CRASHED, error=error, log_tail=f"tail {CUSTOM_TOKEN}"))
    store.write_trajectory(KEY, trajectory())
    store.append_grade(KEY, grade(graded_at=datetime(2026, 3, 6, tzinfo=UTC)))
    store.reindex()
    store.write_report(RUN_MD, f"# run\n\nleaked {GITHUB_TOKEN}\n")
    store.write_judge_transcript(KEY, 1, 1, JudgeTranscript(judge_prompt=f"the key is {CUSTOM_TOKEN}"))
    handler = store.log_handler(KEY, "task")
    logger = logging.getLogger("tests.redaction")
    logger.addHandler(handler)
    token = current_replicate.set(KEY)
    try:
        raise RuntimeError(f"boom {API_KEY}")
    except RuntimeError:
        logger.exception("failed with %s", CUSTOM_TOKEN)
    finally:
        current_replicate.reset(token)
        logger.removeHandler(handler)
        handler.close()
    return store


def _written(run_dir: Path) -> dict[Path, str]:
    return {
        path: path.read_text(encoding="utf-8")
        for path in run_dir.rglob("*")
        if path.is_file() and ARTIFACTS_DIR not in path.relative_to(run_dir).parts
    }


def test_no_planted_secret_reaches_any_written_file(tmp_path: Path) -> None:
    _write_everything(tmp_path / "run")
    written = _written(tmp_path / "run")
    assert len(written) >= 8, sorted(str(path) for path in written)
    leaks = [str(path) for path, text in written.items() if any(value in text for value in PLANTED)]
    assert leaks == []
    shaped = [
        str(path) for path, text in written.items() for pattern in TOKEN_PATTERNS.values() if pattern.search(text)
    ]
    assert shaped == []
    assert sum(REDACTED in text for text in written.values()) >= 5


def test_every_redacted_json_file_still_parses(tmp_path: Path) -> None:
    _write_everything(tmp_path / "run")
    for path, text in _written(tmp_path / "run").items():
        if path.suffix == ".json":
            json.loads(text)
        elif path.suffix == ".jsonl":
            [json.loads(line) for line in text.splitlines() if line.strip()]


def test_a_store_with_no_environ_values_still_redacts_the_token_shapes(tmp_path: Path) -> None:
    """``Redactor()``, a read-only store's redactor, holds the token shapes."""
    store = RunStore(tmp_path / "run", redactor=Redactor())
    store.write_report(RUN_MD, f"leaked {GITHUB_TOKEN}\n")
    assert (tmp_path / "run" / RUN_MD).read_text(encoding="utf-8") == f"leaked {REDACTED}\n"

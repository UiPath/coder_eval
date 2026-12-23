"""`RunStore.log_handler` and `RunStore.link_latest`: the two writes the pipeline adds to the store."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_layout import LATEST_LINK, RunStoreError
from coder_eval.pipeline.run_store import RunStore, current_replicate
from tests.unit.pipeline.conftest import KEY_A, KEY_B, plan_for


@pytest.fixture
def emitter() -> Iterator[logging.Logger]:
    """A logger that reaches only the handlers a case attaches."""
    logger = logging.getLogger("tests.run_store_logs")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield logger
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        current_replicate.set(None)


def _say(logger: logging.Logger, key: object, text: str) -> None:
    current_replicate.set(key)  # type: ignore[arg-type]
    logger.info(text)


def test_a_handler_keeps_only_its_own_replicates_lines(store: RunStore, emitter: logging.Logger) -> None:
    emitter.addHandler(store.log_handler(KEY_A, "task"))
    emitter.addHandler(store.log_handler(KEY_B, "task"))
    _say(emitter, KEY_A, "from a")
    _say(emitter, KEY_B, "from b")
    _say(emitter, None, "from nobody")
    a_log = store.task_log_path(KEY_A).read_text(encoding="utf-8")
    b_log = store.task_log_path(KEY_B).read_text(encoding="utf-8")
    assert ("from a" in a_log, "from b" in a_log, "from nobody" in a_log) == (True, False, False)
    assert ("from b" in b_log, "from a" in b_log) == (True, False)


def test_the_task_and_the_grade_handlers_write_different_files(store: RunStore, emitter: logging.Logger) -> None:
    task = store.log_handler(KEY_A, "task")
    emitter.addHandler(task)
    _say(emitter, KEY_A, "executing")
    emitter.removeHandler(task)
    task.close()
    emitter.addHandler(store.log_handler(KEY_A, "grade"))
    _say(emitter, KEY_A, "grading")
    assert "executing" in store.task_log_path(KEY_A).read_text(encoding="utf-8")
    assert "grading" not in store.task_log_path(KEY_A).read_text(encoding="utf-8")
    assert "grading" in store.grade_log_path(KEY_A).read_text(encoding="utf-8")


def test_a_planted_log_symlink_is_never_written_through(
    store: RunStore, emitter: logging.Logger, tmp_path: Path
) -> None:
    """A run directory is untrusted input: ``grade.log -> ~/.zshrc`` must not append to the target."""
    target = tmp_path / "host.rc"
    target.write_text("host\n", encoding="utf-8")
    log = store.grade_log_path(KEY_A)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.symlink_to(target)
    emitter.addHandler(store.log_handler(KEY_A, "grade"))
    _say(emitter, KEY_A, "grading")
    assert target.read_text(encoding="utf-8") == "host\n"
    assert not log.is_symlink()
    assert "grading" in log.read_text(encoding="utf-8")


def test_a_handler_that_logged_nothing_leaves_no_file(store: RunStore) -> None:
    store.log_handler(KEY_A, "task").close()
    assert not store.task_log_path(KEY_A).exists()


def test_latest_is_a_relative_link_to_the_run(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs" / "2026-03-05_10-00-00", redactor=Redactor())
    store.run_dir.mkdir(parents=True)
    store.link_latest()
    link = tmp_path / "runs" / LATEST_LINK
    assert link.is_symlink()
    assert str(link.readlink()) == "2026-03-05_10-00-00"
    assert link.resolve() == store.run_dir.resolve()


def test_a_newer_run_replaces_a_stale_link(tmp_path: Path) -> None:
    for name in ("old", "new"):
        (tmp_path / "runs" / name).mkdir(parents=True)
        RunStore(tmp_path / "runs" / name, redactor=Redactor()).link_latest()
    assert str((tmp_path / "runs" / LATEST_LINK).readlink()) == "new"


def test_a_real_directory_named_latest_is_left_alone(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "runs" / LATEST_LINK).mkdir(parents=True)
    RunStore(tmp_path / "runs" / "new", redactor=Redactor()).link_latest()
    assert (tmp_path / "runs" / LATEST_LINK).is_dir()
    assert not (tmp_path / "runs" / LATEST_LINK).is_symlink()
    assert "could not point" in caplog.text


def test_a_different_plan_is_refused_naming_both_digests(store: RunStore) -> None:
    with pytest.raises(RunStoreError, match=r"stored [0-9a-f]{12}, compiled [0-9a-f]{12}.*coder-eval evaluate"):
        store.write_plan(plan_for(KEY_A))


def test_a_task_log_line_is_redacted(tmp_path: Path, emitter: logging.Logger) -> None:
    secret = "sk-ant-test-secret-0123"  # noqa: S105 — a redaction canary, not a credential
    store = RunStore(tmp_path / "run", redactor=Redactor.from_environ({"ANTHROPIC_API_KEY": secret}))
    store.write_plan(plan_for(KEY_A, KEY_B))
    emitter.addHandler(store.log_handler(KEY_A, "task"))
    _say(emitter, KEY_A, f"pre_run command 'echo {secret}' exited 0")
    text = store.task_log_path(KEY_A).read_text(encoding="utf-8")
    assert "pre_run command" in text
    assert secret not in text

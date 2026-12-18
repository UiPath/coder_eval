"""`decide`: what a run does with a key, given only what the store holds (arch#resolution-plan).

The nine (status, phase set) cells, then the partition cases over `RunStore.status`. The plan
digest is the fingerprint, and `write_plan` refuses a changed plan (`test_run_store_logs.py`).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coder_eval.pipeline.options import EXECUTE_AND_GRADE, EXECUTE_ONLY, GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.resume import Decision, decide
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.store_status import Executed, Graded, Pending, StoreStatus
from coder_eval.schema.records.common import Outcome
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, KEY_B, execution_for


@pytest.mark.parametrize(
    ("status", "phases", "decision"),
    [
        (Pending(), EXECUTE_ONLY, "execute"),
        (Pending(), EXECUTE_AND_GRADE, "execute"),
        (Pending(), GRADE_ONLY, "skip"),
        (Executed(), EXECUTE_ONLY, "skip"),
        (Executed(), EXECUTE_AND_GRADE, "grade"),
        (Executed(), GRADE_ONLY, "grade"),
        (Graded(n=1), EXECUTE_ONLY, "skip"),
        (Graded(n=2), EXECUTE_AND_GRADE, "skip"),
        (Graded(n=1), GRADE_ONLY, "grade"),
    ],
)
def test_the_nine_cells(status: StoreStatus, phases: frozenset[RunPhase], decision: Decision) -> None:
    assert decide(status, phases) == decision


def _decisions(store: RunStore, phases: frozenset[RunPhase]) -> dict[int, Decision]:
    return {key.replicate: decide(store.status(key), phases) for key in (KEY_A, KEY_B)}


def test_partition_splits_finalized_from_pending(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.append_grade(KEY_A, factories.grade())
    assert _decisions(store, EXECUTE_AND_GRADE) == {0: "skip", 1: "execute"}


def test_partition_sends_ungraded_rows_to_grading_not_to_rerun(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    assert _decisions(store, EXECUTE_AND_GRADE) == {0: "grade", 1: "execute"}


def test_partition_treats_ungraded_as_done_for_execute(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    assert _decisions(store, EXECUTE_ONLY) == {0: "skip", 1: "execute"}


@pytest.mark.parametrize("outcome", [Outcome.TOKEN_BUDGET, Outcome.COST_BUDGET, Outcome.TOOL_CALL_CAP])
def test_an_execute_row_that_also_tripped_a_run_limit_still_owes_a_grade(store: RunStore, outcome: Outcome) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=outcome))
    assert decide(store.status(KEY_A), EXECUTE_AND_GRADE) == "grade"


@pytest.mark.parametrize("outcome", [Outcome.CRASHED, Outcome.TIMEOUT, Outcome.BUILD_FAILED])
def test_partition_still_never_retries_failures(store: RunStore, outcome: Outcome) -> None:
    """A failed execution is a fact, not a gap: resume grades it, and never runs the agent again."""
    store.write_execution(KEY_A, execution_for(KEY_A, outcome=outcome))
    assert decide(store.status(KEY_A), EXECUTE_AND_GRADE) != "execute"


def test_partition_no_run_dir_yields_all_pending(store: RunStore) -> None:
    assert _decisions(store, EXECUTE_AND_GRADE) == {0: "execute", 1: "execute"}


def test_a_torn_execution_record_is_executed_again(store: RunStore) -> None:
    store.write_execution(KEY_A, execution_for(KEY_A))
    store.replicate_dir(KEY_A).joinpath("execution.json").write_text("{", encoding="utf-8")
    assert decide(store.status(KEY_A), EXECUTE_AND_GRADE) == "execute"


def test_resume_requires_run_dir() -> None:
    with pytest.raises(ValidationError, match="--resume requires --run-dir"):
        RunOptions(resume=True)

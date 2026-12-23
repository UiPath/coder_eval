"""`identity_of`: the one builder of the identity an execution record carries."""

from __future__ import annotations

from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.execution import Identity, identity_of
from tests.unit.resolve.conftest import bare_task


KEY = ReplicateKey(variant_id="v", task_id="suite/row-1", replicate=2)


def test_without_a_task_or_a_nonce_only_the_key_and_the_run_are_named() -> None:
    assert identity_of(KEY, run_id="r") == Identity(run_id="r", task_id="suite/row-1", variant_id="v", replicate=2)


def test_a_task_gives_its_row_and_suite_ids_and_a_nonce_is_kept() -> None:
    task = bare_task().model_copy(update={"row_id": "row-1", "suite_id": "suite"})
    identity = identity_of(KEY, run_id="r", task=task, nonce="abcd")
    assert (identity.row_id, identity.suite_id, identity.execution_nonce) == ("row-1", "suite", "abcd")
    assert (identity.task_id, identity.variant_id, identity.replicate) == ("suite/row-1", "v", 2)

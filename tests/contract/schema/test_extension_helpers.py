"""``extension_of`` / ``with_extension``: the only way in and out of ATIF's untyped ``extra``."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

import coder_eval
from coder_eval.schema.records.atif import Step
from coder_eval.schema.records.extension import (
    EXTENSION_KEY,
    AgentStepExtension,
    HarnessRef,
    TrajectoryExtension,
    UserStepExtension,
    agent_extension,
    extension_of,
    with_extension,
)


def test_an_extension_round_trips_through_extra() -> None:
    written = AgentStepExtension(turn=2, message_id="msg-1", stop_reason="end_turn")
    assert extension_of(with_extension(None, written), AgentStepExtension) == written


def test_a_foreign_key_under_extra_survives() -> None:
    extra = with_extension({"harbor": {"anything": 1}}, UserStepExtension(turn=1))
    assert extra["harbor"] == {"anything": 1}
    assert extension_of(extra, UserStepExtension) is not None


def test_writing_an_extension_does_not_mutate_the_caller_s_dict() -> None:
    original: dict[str, object] = {"harbor": 1}
    with_extension(original, UserStepExtension(turn=1))
    assert original == {"harbor": 1}


@pytest.mark.parametrize("extra", [None, {}, {"harbor": 1}], ids=["none", "empty", "foreign-only"])
def test_a_missing_extension_reads_as_none(extra: dict[str, object] | None) -> None:
    assert extension_of(extra, AgentStepExtension) is None


def test_a_malformed_extension_is_a_validation_error_not_a_silent_none() -> None:
    with pytest.raises(ValidationError):
        extension_of({EXTENSION_KEY: {"turn": "not a number"}}, AgentStepExtension)


def test_the_written_payload_is_json_native() -> None:
    extra = with_extension(None, TrajectoryExtension(harness=HarnessRef(kind="claude-code")))
    assert extra[EXTENSION_KEY]["schema_version"] == "1"
    assert extra[EXTENSION_KEY]["harness"] == {"kind": "claude-code"}


def test_agent_extension_main_only() -> None:
    user = Step(step_id=1, source="user", message="go", extra=with_extension(None, UserStepExtension(turn=1)))
    nested = AgentStepExtension(turn=1, thread_id="t1")
    sub_agent = Step(step_id=2, source="agent", message=[], extra=with_extension(None, nested))
    own = AgentStepExtension(turn=1)
    main = Step(step_id=3, source="agent", message=[], extra=with_extension(None, own))
    bare = Step(step_id=4, source="agent", message=[])
    assert agent_extension(user) is None
    assert agent_extension(sub_agent) == nested
    assert agent_extension(sub_agent, main_only=True) is None
    assert agent_extension(main, main_only=True) == own
    assert agent_extension(bare) is None


def _reads_agent_step_extension(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or len(node.args) < 2:
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    model = node.args[1]
    return name == "extension_of" and isinstance(model, ast.Name) and model.id == "AgentStepExtension"


def test_agent_extension_is_the_only_reader_of_the_agent_step_extension() -> None:
    package = Path(coder_eval.__file__).parent
    readers = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if any(_reads_agent_step_extension(node) for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
    }
    assert readers == {"schema/records/extension.py"}

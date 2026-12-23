"""The vendored ATIF models (``coder_eval.schema.records.atif``).

``fixtures/atif/known_good_trajectory.json`` is the fidelity oracle: it was validated against a
real ``harbor`` install, and :func:`test_fixture_validates_in_harbor` and
:func:`test_an_audio_part_validates_in_harbor` re-run that check whenever ``harbor`` is present.
Install it to run the check::

    uv run --with harbor==0.28.0 pytest tests/contract/schema/test_atif_models.py -k harbor

Last validated: harbor 0.28.0. If the vendored models and the fixture ever disagree with
harbor, re-run the check and reconcile.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from coder_eval.schema.records.atif import (
    AtifAgent,
    ContentPart,
    Observation,
    ObservationResult,
    Step,
    SubagentTrajectoryRef,
    ToolCall,
    Trajectory,
)


FIXTURE = Path(__file__).parent / "fixtures" / "atif" / "known_good_trajectory.json"
AUDIO_PART = {"type": "audio", "source": {"media_type": "audio/wav", "path": "media/clip.wav", "duration_sec": 1.5}}


def _with_an_audio_part() -> dict[str, Any]:
    """The fixture, at its own version, with an audio part after the text part of its multimodal step."""
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw["steps"][2]["message"].append(AUDIO_PART)
    return raw


def _agent() -> AtifAgent:
    return AtifAgent(name="claude-code", version="1.0.0")


def _step(step_id: int, source: str = "agent", **kwargs) -> Step:
    return Step(step_id=step_id, source=source, message=f"step {step_id}", **kwargs)


def _tool_step(step_id: int, tool_call_id: str = "toolu_01", source_call_id: str | None = "toolu_01") -> Step:
    return Step(
        step_id=step_id,
        source="agent",
        message="calling a tool",
        tool_calls=[ToolCall(tool_call_id=tool_call_id, function_name="Bash", arguments={"command": "ls"})],
        observation=Observation(results=[ObservationResult(source_call_id=source_call_id, content="ok")]),
    )


class TestHappyPath:
    def test_two_step_trajectory_with_tool_call_round_trips(self):
        t = Trajectory(agent=_agent(), steps=[_step(1, source="user"), _tool_step(2)])
        dumped = t.model_dump(exclude_none=True)
        # exclude_none is how harbor serializes (Trajectory.to_json_dict).
        reparsed = Trajectory.model_validate(dumped)
        assert reparsed == t

    def test_defaults(self):
        t = Trajectory(agent=_agent(), steps=[_step(1)])
        assert t.schema_version == "ATIF-v1.8"
        assert t.trajectory_id is None
        assert t.final_metrics is None


class TestValidators:
    def test_empty_steps_rejected(self):
        with pytest.raises(ValidationError, match="at least 1"):
            Trajectory(agent=_agent(), steps=[])

    def test_non_sequential_step_ids_rejected(self):
        with pytest.raises(ValidationError, match=r"expected 2 \(sequential from 1\), got 3"):
            Trajectory(agent=_agent(), steps=[_step(1), _step(3)])

    def test_step_ids_must_start_at_one(self):
        with pytest.raises(ValidationError, match=r"expected 1 \(sequential from 1\), got 2"):
            Trajectory(agent=_agent(), steps=[_step(2)])

    def test_cross_step_source_call_id_rejected(self):
        # Step 2's observation references step 1's tool_call_id — invalid.
        bad = _tool_step(2, tool_call_id="toolu_other", source_call_id="toolu_01")
        with pytest.raises(ValidationError, match="source_call_id 'toolu_01'"):
            Trajectory(agent=_agent(), steps=[_step(1, source="user"), bad])

    def test_null_source_call_id_allowed(self):
        step = _tool_step(1, source_call_id=None)
        Trajectory(agent=_agent(), steps=[step])  # does not raise

    def test_subagent_without_trajectory_id_rejected(self):
        sub = Trajectory(agent=_agent(), steps=[_step(1)])
        with pytest.raises(ValidationError, match="trajectory_id is required"):
            Trajectory(agent=_agent(), steps=[_step(1)], subagent_trajectories=[sub])

    def test_duplicate_subagent_trajectory_ids_rejected(self):
        sub1 = Trajectory(agent=_agent(), steps=[_step(1)], trajectory_id="dup")
        sub2 = Trajectory(agent=_agent(), steps=[_step(1)], trajectory_id="dup")
        with pytest.raises(ValidationError, match="not unique"):
            Trajectory(agent=_agent(), steps=[_step(1)], subagent_trajectories=[sub1, sub2])

    def test_agent_version_required(self):
        # Verified against harbor: Agent.version is REQUIRED, not optional.
        with pytest.raises(ValidationError, match="version"):
            AtifAgent(name="claude-code")  # type: ignore[call-arg]

    def test_content_part_text_requires_text(self):
        with pytest.raises(ValidationError, match="'text' field is required"):
            ContentPart(type="text")

    def test_content_part_text_forbids_source(self):
        with pytest.raises(ValidationError, match="'source' field is not allowed"):
            ContentPart(type="text", text="hi", source={"media_type": "image/png"})


class TestVersionTolerance:
    @pytest.mark.parametrize("version", ["ATIF-v1.0", "ATIF-v1.7", "ATIF-v1.9", "ATIF-v1.42"])
    def test_any_v1_minor_accepted(self, version):
        t = Trajectory(schema_version=version, agent=_agent(), steps=[_step(1)])
        assert t.schema_version == version

    @pytest.mark.parametrize("version", ["ATIF-v2.0", "ATIF-2.0", "v1.7", "garbage", ""])
    def test_non_v1_rejected(self, version):
        with pytest.raises(ValidationError, match="schema_version"):
            Trajectory(schema_version=version, agent=_agent(), steps=[_step(1)])


class TestFrozenFixture:
    def test_known_good_fixture_parses(self):
        """The harbor-validated fixture must parse with the vendored models."""
        t = Trajectory.model_validate(json.loads(FIXTURE.read_text(encoding="utf-8")))
        assert t.schema_version == "ATIF-v1.7"
        assert len(t.steps) == 3
        assert t.subagent_trajectories is not None
        assert t.subagent_trajectories[0].trajectory_id == "toolu_02"
        # Multimodal message variant (list of ContentPart) survives.
        assert isinstance(t.steps[2].message, list)
        # Sub-agent ref resolves against the embedded array.
        ref = t.steps[2].observation.results[0].subagent_trajectory_ref
        assert ref is not None
        assert ref[0].trajectory_id == "toolu_02"

    def test_an_audio_part_parses(self):
        t = Trajectory.model_validate(_with_an_audio_part())
        message = t.steps[2].message
        assert isinstance(message, list)
        assert message[-1] == ContentPart.model_validate(AUDIO_PART)
        assert t.schema_version == "ATIF-v1.7"

    def test_fixture_round_trips_through_vendored_models(self):
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        t = Trajectory.model_validate(raw)
        assert Trajectory.model_validate(t.model_dump(exclude_none=True)) == t


class TestExtraForbid:
    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            Trajectory(agent=_agent(), steps=[_step(1)], not_a_field=1)  # type: ignore[call-arg]

    def test_unknown_step_field_rejected(self):
        with pytest.raises(ValidationError):
            Step(step_id=1, source="agent", message="x", bogus=True)  # type: ignore[call-arg]

    def test_subagent_ref_rejects_unknown_field(self):
        # All four real fields (trajectory_id, session_id, trajectory_path,
        # extra) are optional in Harbor's model -- a bare SubagentTrajectoryRef()
        # is a valid document (e.g. a session_id-only or trajectory_path-only
        # reference need not repeat the others), so only an actually-unknown
        # field should be rejected under extra="forbid".
        SubagentTrajectoryRef()
        with pytest.raises(ValidationError):
            SubagentTrajectoryRef(bogus=1)  # type: ignore[call-arg]

    def test_subagent_ref_accepts_session_id_only_form(self):
        """Harbor's session_id-addressed shape, verified against a real install."""
        ref = SubagentTrajectoryRef(session_id="sess-123")
        assert ref.trajectory_id is None
        assert ref.session_id == "sess-123"

    def test_subagent_ref_accepts_trajectory_path_only_form(self):
        """The spec's file-ref form: trajectory_path alone, no trajectory_id."""
        ref = SubagentTrajectoryRef(trajectory_path="subagents/child.json")
        assert ref.trajectory_id is None
        assert ref.trajectory_path == "subagents/child.json"


class TestHarborFidelity:
    def test_fixture_validates_in_harbor(self):
        """The vendored schema is only a mirror while harbor's own models accept the fixture."""
        harbor_trajectory = pytest.importorskip(
            "harbor.models.trajectories.trajectory",
            reason="install harbor to re-verify the vendored ATIF models",
        ).Trajectory
        harbor_trajectory.model_validate(json.loads(FIXTURE.read_text(encoding="utf-8")))

    def test_an_audio_part_validates_in_harbor(self):
        """Harbor's own models accept the audio part the vendored reader parses."""
        harbor_trajectory = pytest.importorskip(
            "harbor.models.trajectories.trajectory",
            reason="install harbor to re-verify the vendored ATIF models",
        ).Trajectory
        harbor_trajectory.model_validate(_with_an_audio_part())

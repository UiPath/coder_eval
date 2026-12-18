"""``PlanOptions`` and the driver-derived preservation mode."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from coder_eval.resolve.options import PlanOptions, resolve_preservation_mode
from coder_eval.schema.inputs.enums import ApiBackend, PreservationMode


class TestResolvePreservationMode:
    def test_explicit_wins_over_the_driver_default(self) -> None:
        assert resolve_preservation_mode(PreservationMode.NONE, "docker") is PreservationMode.NONE
        assert resolve_preservation_mode(PreservationMode.NONE, "tempdir") is PreservationMode.NONE

    def test_docker_writes_directly(self) -> None:
        assert resolve_preservation_mode(None, "docker") is PreservationMode.DIRECT_WRITE

    def test_every_other_driver_moves_on_write(self) -> None:
        assert resolve_preservation_mode(None, "tempdir") is PreservationMode.MOVE_ON_WRITE


class TestPlanOptions:
    def test_the_defaults_are_a_plain_single_run(self) -> None:
        options = PlanOptions()
        assert options.overrides == {}
        assert options.repeats is None
        assert options.max_parallel == 1
        assert options.include_skipped is False
        assert options.environ == {}
        assert options.cwd == Path()

    def test_an_unknown_field_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="run_dir"):
            PlanOptions(run_dir="runs/x")  # type: ignore[call-arg]

    def test_it_is_frozen(self) -> None:
        options = PlanOptions()
        with pytest.raises(ValidationError):
            options.repeats = 3  # type: ignore[misc]

    @pytest.mark.parametrize("field", ["repeats", "max_rows", "sample_per_stratum", "max_parallel"])
    def test_a_count_below_one_is_rejected(self, field: str) -> None:
        """The floor lives here, so `--sample 0` cannot reach `expand_dataset` and quietly
        resolve to no tasks at all."""
        with pytest.raises(ValidationError, match="greater than or equal to 1"):
            PlanOptions(**{field: 0})

    def test_the_backend_choice_is_an_enum(self) -> None:
        assert PlanOptions(backend=ApiBackend.BEDROCK).backend is ApiBackend.BEDROCK

    def test_tags_are_frozen_sets(self) -> None:
        options = PlanOptions(include_tags={"smoke"}, exclude_tags={"slow"})
        assert options.include_tags == frozenset({"smoke"})
        assert options.exclude_tags == frozenset({"slow"})

    def test_environ_and_cwd_are_carried_verbatim(self, tmp_path: Path) -> None:
        options = PlanOptions(environ={"PLUGIN_PATH": "/p"}, cwd=tmp_path)
        assert options.environ == {"PLUGIN_PATH": "/p"}
        assert options.cwd == tmp_path

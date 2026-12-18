"""Regression tests for the vendored ``skillsbench/court-form-filling`` sample verifier."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


_TASK_DIR = Path(__file__).resolve().parents[1] / "tasks" / "samples" / "skillsbench" / "court-form-filling"
_VERIFIER_PATH = _TASK_DIR / "reference" / "verifier" / "test_outputs.py"


def _load_verifier() -> ModuleType:
    spec = importlib.util.spec_from_file_location("court_form_verifier", _VERIFIER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_VERIFIER = _load_verifier()


@pytest.fixture(autouse=True)
def reject_verifier_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct verifier call must fail if it tries to skip a check."""
    monkeypatch.setattr(pytest, "skip", pytest.fail)


def test_verifier_skip_fails() -> None:
    with pytest.raises(pytest.fail.Exception, match="missing"):
        pytest.skip("missing")


def test_verifier_source_never_skips() -> None:
    assert "pytest.skip(" not in _VERIFIER_PATH.read_text(encoding="utf-8")


def test_empty_fields_name_the_third_court_address_and_no_county() -> None:
    names = [name for name, _ in _VERIFIER.EMPTY_FIELDS]
    assert "SC-100[0].Page1[0].Order[0].List1[0].LI3[0].TrialDateCourtAdd3[0]" in names
    assert not [name for name in names if "County[0].County[0]" in name]


@pytest.mark.parametrize("case", _VERIFIER.REQUIRED_CHECKBOXES, ids=lambda case: case[1])
def test_required_checkbox_missing_fails(case: tuple[str, ...]) -> None:
    with pytest.raises(pytest.fail.Exception, match="not found"):
        _VERIFIER.TestCheckboxes().test_checkbox_value({}, *case)


@pytest.mark.parametrize("case", _VERIFIER.REQUIRED_CHECKBOXES, ids=lambda case: case[1])
def test_required_checkbox_wrong_value_fails(case: tuple[str, ...]) -> None:
    with pytest.raises(AssertionError, match="expected value"):
        _VERIFIER.TestCheckboxes().test_checkbox_value({case[0]: "wrong"}, *case)


@pytest.mark.parametrize("case", _VERIFIER.REQUIRED_CHECKBOXES, ids=lambda case: case[1])
def test_required_checkbox_correct_value_passes(case: tuple[str, ...]) -> None:
    _VERIFIER.TestCheckboxes().test_checkbox_value({case[0]: case[2]}, *case)


@pytest.mark.parametrize("case", _VERIFIER.UNCHECKED_CHECKBOXES, ids=lambda case: case[1])
def test_unchecked_checkbox_absent_passes(case: tuple[str, ...]) -> None:
    _VERIFIER.TestUncheckedCheckboxes().test_checkbox_unchecked({}, *case)


@pytest.mark.parametrize("case", _VERIFIER.UNCHECKED_CHECKBOXES, ids=lambda case: case[1])
def test_unchecked_checkbox_checked_fails(case: tuple[str, ...]) -> None:
    with pytest.raises(AssertionError, match="should be unchecked"):
        _VERIFIER.TestUncheckedCheckboxes().test_checkbox_unchecked({case[0]: "/1"}, *case)


@pytest.mark.parametrize("case", _VERIFIER.EMPTY_FIELDS, ids=lambda case: case[1])
def test_empty_field_missing_fails(case: tuple[str, ...]) -> None:
    values = {name: "" for name, _ in _VERIFIER.EMPTY_FIELDS if name != case[0]}
    with pytest.raises(AssertionError, match="not found"):
        _VERIFIER.TestEmptyFields().test_field_empty(values, *case)


@pytest.mark.parametrize("case", _VERIFIER.EMPTY_FIELDS, ids=lambda case: case[1])
def test_empty_field_filled_fails(case: tuple[str, ...]) -> None:
    with pytest.raises(AssertionError, match="should be empty"):
        _VERIFIER.TestEmptyFields().test_field_empty({case[0]: "filled"}, *case)


@pytest.mark.parametrize("case", _VERIFIER.EMPTY_FIELDS, ids=lambda case: case[1])
def test_empty_field_blank_passes(case: tuple[str, ...]) -> None:
    _VERIFIER.TestEmptyFields().test_field_empty({case[0]: ""}, *case)

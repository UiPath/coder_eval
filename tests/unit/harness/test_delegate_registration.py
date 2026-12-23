"""The ``delegate`` kind as the core sees it: registered, priced, and refused where it must be.

Here and not under ``vendors/uipath/tests``: these read `registry` and `validate_harness_contract`,
which a vendor package's own suite does not import.
"""

from __future__ import annotations

from typing import Any

import pytest

from coder_eval.harness.registry import model_credential_names, registry
from coder_eval.kernel.pricing import is_priced
from coder_eval.resolve.contract import HarnessContractError, validate_harness_contract
from coder_eval.resolve.plan import harness_class_of
from coder_eval.schema.inputs.agent_config import parse_agent_config
from coder_eval.schema.inputs.task import TaskDefinition
from tests import factories
from tests.live.harness.conftest import LIVE_KINDS


def _contract(task: TaskDefinition) -> None:
    validate_harness_contract(task, harness_cls=harness_class_of(task), contract=factories.class_contract(task))


pytest.importorskip("coder_eval_uipath")


def _task(**agent_fields: Any) -> TaskDefinition:
    return factories.task(agent=parse_agent_config(type="delegate", **agent_fields))


def test_the_kind_is_the_vendor_harness() -> None:
    from coder_eval_uipath.delegate.harness import DelegateHarness

    assert registry()["delegate"] is DelegateHarness


def test_the_live_suite_asks_for_the_credential_the_host_reads() -> None:
    from coder_eval_uipath.delegate.contract import LIVE_CREDENTIAL_NAMES

    assert LIVE_KINDS["delegate"].credentials == (LIVE_CREDENTIAL_NAMES,)


def test_the_kind_reads_its_own_settings_and_its_token_is_a_model_credential() -> None:
    """The kind's own model, by identity: another registered kind's settings may read the same names."""
    from coder_eval_uipath.delegate.settings import DelegateSettings

    assert registry()["delegate"].settings_model is DelegateSettings
    assert "DELEGATE_AUTH_TOKEN" in model_credential_names()
    assert "AUTH_TOKEN" not in model_credential_names()


def test_the_live_model_is_priced() -> None:
    assert is_priced("gpt_5_6_luna")


@pytest.mark.parametrize(
    ("field", "value"),
    [("permission_mode", "plan"), ("allowed_tools", ["Read"]), ("system_prompt", "be terse")],
)
def test_a_field_the_sdk_cannot_honour_is_refused_at_its_own_path(field: str, value: object) -> None:
    with pytest.raises(HarnessContractError) as exc:
        _contract(_task(**{field: value}))
    assert exc.value.path == f"agent.{field}"


def test_a_plain_task_passes() -> None:
    _contract(_task(model="gpt_5_6_luna"))

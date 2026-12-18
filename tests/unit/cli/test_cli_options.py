"""`cli/options.py`: a flag two or more commands share is one alias, so its help is one text."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, get_type_hints

import pytest

from coder_eval.cli import options
from coder_eval.cli.export_command import export
from coder_eval.cli.plan_command import plan
from coder_eval.cli.run_command import execute_tasks, run_tasks


def _option(command: Callable[..., Any], parameter: str) -> object:
    return get_type_hints(command, include_extras=True)[parameter].__metadata__[0]


@pytest.mark.parametrize("command", [run_tasks, execute_tasks, plan], ids=["run", "execute", "plan"])
def test_run_execute_and_plan_register_the_one_experiment_option(command: Callable[..., Any]) -> None:
    assert _option(command, "experiment") is options.ExperimentOption.__metadata__[0]


def test_export_declares_its_own_experiment_option() -> None:
    assert _option(export, "experiment") is not options.ExperimentOption.__metadata__[0]


def test_run_and_execute_share_every_alias() -> None:
    shared = get_type_hints(run_tasks, include_extras=True).keys() & get_type_hints(execute_tasks).keys()
    assert {"strict", "verbose", "format", "experiment"} <= shared
    for parameter in shared - {"return", "ctx"}:
        assert _option(run_tasks, parameter) is _option(execute_tasks, parameter), parameter

"""The grade of each skillsbench sample runs nothing that the agent planted."""

from __future__ import annotations

import re

import yaml

from tests.corpus import SKILLSBENCH


_SCRIPTS = sorted(SKILLSBENCH.glob("*/reference/verifier/test.sh"))
_TASKS = sorted(SKILLSBENCH.glob("*/*.yaml"))
_SYSTEM_PATH = "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_PYTHON = "PY=/opt/python/current/bin/python3"
_PYTEST = (
    'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 "$PY" -I -m pytest -c /dev/null --rootdir /verifier --noconftest '
    "-p ctrf.main --ctrf /logs/verifier/ctrf.json /verifier/test_outputs.py -rA -v"
)
_TEE = " 2>&1 | tee /logs/verifier/pytest_output.txt"
_BY_NAME = re.compile(r"\b(?:pip3?|python3?(?:\.\d+)?)\b")
_PY_WITHOUT_I = re.compile(r'(?<!")\$\{?PY\b|"\$PY"(?! -I )')


def test_each_verifier_runs_pytest_isolated_on_the_image_python() -> None:
    assert len(_SCRIPTS) == 3
    for script in _SCRIPTS:
        code = [line for line in script.read_text(encoding="utf-8").splitlines() if not line.strip().startswith("#")]
        assert [line for line in code if re.search(r"\bPY=", line)] == [_PYTHON], script
        assert [line.removesuffix(_TEE) for line in code if "pytest" in line] == [_PYTEST], script
        rest = "\n".join(line for line in code if line != _PYTHON)
        assert _BY_NAME.findall(rest) == [], f"{script}: Python runs by another name than $PY"
        assert _PY_WITHOUT_I.findall(rest) == [], f"{script}: $PY runs without -I"
        assert (_TEE in rest) == ("${PIPESTATUS[0]}" in rest), f"{script}: the exit code read is not pytest's"


def test_each_task_image_installs_the_test_runner() -> None:
    """No ``test.sh`` installs pytest, so an image without it scores a correct answer 0."""
    images = sorted(SKILLSBENCH.glob("*/environment/Dockerfile"))
    assert len(images) == 3
    for image in images:
        text = image.read_text(encoding="utf-8")
        assert re.search(r"\bpytest==\d", text), image
        assert re.search(r"\bpytest-json-ctrf==\d", text), image


def test_each_grade_command_resolves_its_tools_on_the_system_path_only() -> None:
    """The framework puts the workspace's ``node_modules/.bin``, which the agent writes, first on ``PATH``."""
    assert len(_TASKS) == 3
    for task in _TASKS:
        (criterion,) = yaml.safe_load(task.read_text(encoding="utf-8"))["success_criteria"]
        assert criterion["command"].splitlines()[:2] == ["set -e", _SYSTEM_PATH], task
        assert criterion["command"].count("PATH=") == 1, task
    for script in _SCRIPTS:
        assert "PATH=" not in script.read_text(encoding="utf-8"), script

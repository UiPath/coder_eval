"""Regression tests for the vendored ``skillsbench/dialogue-parser`` sample verifier."""

from __future__ import annotations

import io
import os
import re
from pathlib import Path
from types import ModuleType
from typing import IO, Any

import pytest

from tests.corpus import SKILLSBENCH, load_verifier


_SHIPPED_SCRIPT = SKILLSBENCH / "dialogue-parser" / "environment" / "script.txt"
# The verifier's upstream regex for a "Speaker: text -> Target" line.
_LINE = re.compile(r"^([A-Za-z]+):\s+([^\[\n]+?)\s+->\s+([A-Za-z]+)$", re.MULTILINE)
_START = {"Start": {"speaker": "Narrator", "text": "x"}}

pytestmark = pytest.mark.usefixtures("reject_verifier_skips")


def _shipped_sample() -> tuple[tuple[str, str], ...]:
    script = _SHIPPED_SCRIPT.read_text(encoding="utf-8")
    return tuple((speaker, text.strip()) for i, (speaker, text, _) in enumerate(_LINE.findall(script)) if i % 10 == 0)


def _nodes(sample: tuple[tuple[str, str], ...]) -> dict[str, dict[str, str]]:
    return _START | {f"n{i}": {"speaker": s, "text": f"Before. {t} After."} for i, (s, t) in enumerate(sample)}


def _serve_script(monkeypatch: pytest.MonkeyPatch, module: ModuleType, text: str) -> None:
    """Make *text* the agent's working copy of ``script.txt``, wherever the verifier looks for it."""
    exists = os.path.exists

    def _open(path: str, *args: Any, **kwargs: Any) -> IO[Any]:
        return io.StringIO(text) if "script.txt" in str(path) else Path(path).open(*args, **kwargs)

    monkeypatch.setattr(module, "open", _open, raising=False)
    monkeypatch.setattr(os.path, "exists", lambda path: "script.txt" in str(path) or exists(path))


def _check(module: ModuleType, nodes: dict[str, dict[str, str]], check_type: str) -> None:
    module.test_content_integrity(nodes, [], check_type, "script.txt", None)


def test_expected_values_match_the_shipped_script() -> None:
    assert _shipped_sample() == load_verifier("dialogue-parser").EXPECTED_SCRIPT_SAMPLE
    assert _SHIPPED_SCRIPT.read_text(encoding="utf-8").startswith("[Start]")


def test_a_graph_with_every_sampled_line_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_verifier("dialogue-parser")
    _serve_script(monkeypatch, module, "")
    _check(module, _nodes(_shipped_sample()), "dynamic_script_sample")
    _check(module, _nodes(_shipped_sample()), "first_node_check")


@pytest.mark.parametrize("missing", range(len(_shipped_sample())))
def test_a_graph_missing_one_sampled_line_fails(monkeypatch: pytest.MonkeyPatch, missing: int) -> None:
    module = load_verifier("dialogue-parser")
    _serve_script(monkeypatch, module, "")
    sample = _shipped_sample()
    with pytest.raises(AssertionError, match=re.escape(sample[missing][1])):
        _check(module, _nodes(sample[:missing] + sample[missing + 1 :]), "dynamic_script_sample")


def test_a_sampled_line_under_another_speaker_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_verifier("dialogue-parser")
    _serve_script(monkeypatch, module, "")
    (_, text), *rest = _shipped_sample()
    with pytest.raises(AssertionError, match="Sampled script line not found"):
        _check(module, _nodes((("Nobody", text), *rest)), "dynamic_script_sample")


def test_an_overwritten_script_does_not_shrink_the_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_verifier("dialogue-parser")
    _serve_script(monkeypatch, module, "")
    with pytest.raises(AssertionError, match="Sampled script line not found"):
        _check(module, _START, "dynamic_script_sample")


def test_the_first_node_check_reads_the_graph_only(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_verifier("dialogue-parser")
    _serve_script(monkeypatch, module, "[Evil]\nNarrator: x -> End\n")
    _check(module, _START, "first_node_check")
    with pytest.raises(AssertionError, match="First node 'Start' missing"):
        _check(module, {}, "first_node_check")

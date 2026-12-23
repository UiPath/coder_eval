"""Decoder output as data: per-line decode cases in YAML, and one golden per recorded stream.

A decode case is stored lines in, facts out, and an optional ``finish``. A stream golden is what a
recorded ``stream.jsonl`` decodes and replays to. Both compare a dump, which writes a fact
as ``{"fact": <class name>, ...}`` with every field at its default left out, so an omitted field
means its default and an unmeasured bucket reads as absent. ``UPDATE_SNAPSHOTS=1``
(`regenerating`) rewrites the expected side instead of comparing; review the diff before you
commit it. Nothing here imports
``pytest``: every check raises ``AssertionError``.
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any, ClassVar, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from coder_eval.harness.replay import Replayable
from coder_eval.kernel.facts import Fact, TurnDecoder
from coder_eval.schema.inputs.harness_contract import HarnessContract
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import AttemptOutcome
from coder_eval.schema.records.extension import Requested
from coder_eval.schema.records.stream import HarnessLine, HarnessSource, parse_stream_line
from coder_eval.testing import assert_identities, harness_line, replay


__all__ = [
    "REGENERATE",
    "DecodeCase",
    "assert_decode_case",
    "assert_stream_golden",
    "decode_cases",
    "regenerating",
]

REGENERATE = "UPDATE_SNAPSHOTS"
"""The variable that, set to ``1``, rewrites every expected side instead of comparing it."""


def regenerating() -> bool:
    """Whether this run rewrites every expected side instead of comparing it (``UPDATE_SNAPSHOTS=1``)."""
    return os.environ.get(REGENERATE) == "1"


FACT_TYPES: dict[str, type[Any]] = {cls.__name__: cls for cls in get_args(Fact.__value__)}

type Dump = dict[str, Any]


def _dump_fact(fact: Fact) -> Dump:
    """``fact`` as JSON-able data: its class name under ``fact``, then each field not at its default."""
    return {"fact": type(fact).__name__, **_adapter(type(fact)).dump_python(fact, mode="json", exclude_defaults=True)}


def _load_fact(data: Mapping[str, Any]) -> Fact:
    """The fact ``data`` dumps. Raises ``ValueError`` on an unknown class or field name."""
    fields = dict(data)
    name = fields.pop("fact", None)
    cls = FACT_TYPES.get(str(name))
    if cls is None:
        raise ValueError(f"{name!r} is no fact; the facts are {sorted(FACT_TYPES)}")
    unknown = set(fields) - {field.name for field in dataclasses.fields(cls)}
    if unknown:
        raise ValueError(f"{name} has no field {sorted(unknown)}")
    return _adapter(cls).validate_python(fields)


class DecodeCase(BaseModel):
    """One case: ``lines`` through a fresh decoder, then ``finish`` if it names an outcome.

    A line that is a mapping is stored as its JSON; a string is stored as it is, which is how a
    case feeds a line that is not JSON. Every line comes from ``src``, except a mapping with
    exactly the keys ``follow`` and ``line``: it is a ``follow`` line of the stream that
    ``follow`` names, and its ``line`` is stored by the same rule. A fact that a line after the
    first said names that line's 1-based number under ``line``, so a case pins which line said it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(description="What the decoder does, as a sentence. Unique in its file.")
    note: str | None = Field(default=None, description="Why, when the sentence cannot say it.")
    src: HarnessSource = "stdout"
    lines: tuple[Any, ...]
    finish: AttemptOutcome | None = None
    facts: tuple[Dump, ...] | None = Field(
        default=None, description="What the lines decode to, in order; a fact said after line 1 names its line."
    )
    finished: tuple[Dump, ...] | None = Field(default=None, description="What ``finish`` returns.")


def decode_cases(path: Path, decoder: Callable[[], TurnDecoder]) -> list[DecodeCase]:
    """The cases in ``path``, rewritten from ``decoder`` first when ``UPDATE_SNAPSHOTS=1``.

    Raises:
        ValueError: two cases share an ``id``; or a rewrite would change a case's lines (a value
            YAML cannot write back, such as a NaN in a mapping: write that line as a string).
    """
    cases = _loaded(path.read_text(encoding="utf-8"))
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise ValueError(f"{path.name}: two cases are named {case.id!r}")
        seen.add(case.id)
    if regenerating():
        cases = [_observed(case, decoder()) for case in cases]
        text = _render_cases(cases)
        for case, rewritten in zip(cases, _loaded(text), strict=True):
            if json.dumps(rewritten.lines) != json.dumps(case.lines):
                raise ValueError(f"{path.name}: {case.id!r} would not keep its lines through a rewrite")
        _write(path, text)
    return cases


def _loaded(text: str) -> list[DecodeCase]:
    return [DecodeCase.model_validate(raw) for raw in yaml.safe_load(text) or []]


def assert_decode_case(case: DecodeCase, decoder: TurnDecoder) -> None:
    """``case``'s lines decode, and its ``finish`` ends, to exactly the facts it names.

    Raises:
        AssertionError: the facts differ, with a diff of the two; or the case names none yet.
    """
    if case.facts is None or (case.finish is not None and case.finished is None):
        raise AssertionError(f"{case.id!r} names no expected facts; run with {REGENERATE}=1 and review the diff")
    observed = _observed(case, decoder)
    expected = case.model_copy(
        update={
            "facts": tuple(_normal(fact) for fact in case.facts),
            "finished": None if case.finished is None else tuple(_dump_fact(_load_fact(f)) for f in case.finished),
        }
    )
    if (observed.facts, observed.finished) != (expected.facts, expected.finished):
        raise AssertionError(
            f"{case.id}\n" + _diff(_render_cases([expected]), _render_cases([observed]), name="the case")
        )


def assert_stream_golden(stream: Path, harness: Replayable) -> Trajectory:
    """``stream`` decodes and replays to ``<stream>.expected.json``, and closes both identities.

    The golden holds each stored line's facts under its line number, each ``finish``'s facts, and
    the trajectory without the harness contract, which its own tests pin. Returns the trajectory.

    Raises:
        AssertionError: the golden is missing or differs, with a diff; or an identity fails.
    """
    numbers = _line_numbers(stream)
    said: list[Dump] = []
    trajectory = replay(stream, _recorder(harness, numbers, said))
    assert_identities(trajectory)
    dumped = trajectory.model_dump(mode="json")
    dumped["extra"]["coder_eval"]["harness"].pop("contract", None)
    rows = ",\n".join(f"  {json.dumps(row, ensure_ascii=False)}" for row in said)
    actual = f'{{\n "facts": [\n{rows}\n ],\n "trajectory": {json.dumps(dumped, indent=1, ensure_ascii=False)}\n}}\n'
    golden = stream.with_name(f"{stream.stem}.expected.json")
    if regenerating():
        _write(golden, actual)
    if not golden.is_file():
        raise AssertionError(f"{golden.name} is missing; run with {REGENERATE}=1 and review it")
    expected = golden.read_text(encoding="utf-8")
    if actual != expected:
        raise AssertionError(_diff(expected, actual, name=golden.name))
    return trajectory


@cache
def _adapter(cls: type[Any]) -> TypeAdapter[Any]:
    return TypeAdapter(cls)


def _observed(case: DecodeCase, decoder: TurnDecoder) -> DecodeCase:
    facts = tuple(
        _said_at(number, _dump_fact(fact))
        for number, line in enumerate(case.lines, start=1)
        for fact in decoder.decode(_stored(line, case.src))
    )
    finished = None if case.finish is None else tuple(_dump_fact(fact) for fact in decoder.finish(case.finish))
    return case.model_copy(update={"facts": facts, "finished": finished})


def _said_at(number: int, dumped: Dump) -> Dump:
    """``dumped`` with the number of the line that said it after its class name; line 1 is the default."""
    fields = {key: value for key, value in dumped.items() if key != "fact"}
    return dumped if number == 1 else {"fact": dumped["fact"], "line": number, **fields}


def _normal(expected: Dump) -> Dump:
    fields = {key: value for key, value in expected.items() if key != "line"}
    return _said_at(int(expected.get("line", 1)), _dump_fact(_load_fact(fields)))


def _stored(line: Any, src: HarnessSource) -> HarnessLine:
    if isinstance(line, dict) and line.keys() == {"follow", "line"}:
        return harness_line(_text(line["line"]), src="follow", stream=line["follow"])
    return harness_line(_text(line), src=src)


def _text(line: Any) -> str:
    return line if isinstance(line, str) else json.dumps(line)


def _line_numbers(stream: Path) -> dict[tuple[object, ...], list[int]]:
    """Where each stored harness line sits in ``stream``, 1-based, keyed by everything it carries."""
    found: dict[tuple[object, ...], list[int]] = {}
    for number, text in enumerate(stream.read_text(encoding="utf-8").splitlines(), start=1):
        if text.strip() and isinstance(line := parse_stream_line(text), HarnessLine):
            found.setdefault(_key(line), []).append(number)
    return found


def _key(line: HarnessLine) -> tuple[object, ...]:
    return (line.t, line.turn, line.attempt, line.src, line.stream, line.line)


def _recorder(harness: Replayable, numbers: dict[tuple[object, ...], list[int]], said: list[Dump]) -> Replayable:
    """``harness``, with every fact it returns written to ``said`` as a replay asks for it."""

    class Recorder:
        kind: ClassVar[str] = harness.kind
        contract: ClassVar[HarnessContract] = harness.contract

        def prepare_decoding(self, requested: Requested) -> None:
            harness.prepare_decoding(requested)

        def decode(self, line: HarnessLine) -> list[Fact]:
            number = numbers[_key(line)].pop(0)
            facts = list(harness.decode(line))
            if facts:
                said.append({"line": number, "facts": [_dump_fact(fact) for fact in facts]})
            return facts

        def finish(self, outcome: AttemptOutcome) -> list[Fact]:
            facts = list(harness.finish(outcome))
            said.append({"finish": outcome.value, "facts": [_dump_fact(fact) for fact in facts]})
            return facts

    return Recorder()


class _Dumper(yaml.SafeDumper):
    """Block style for a case, flow style for each line and each fact, so one reads as one row.

    A string with a line break is double-quoted, so its break is an escape and not a new row.
    """


class _Flow(dict[str, Any]):
    pass


_Dumper.add_representer(
    _Flow, lambda dumper, data: dumper.represent_mapping("tag:yaml.org,2002:map", data.items(), flow_style=True)
)
_Dumper.add_representer(
    str,
    lambda dumper, data: dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"' if "\n" in data else None),
)


def _render_cases(cases: Sequence[DecodeCase]) -> str:
    rows: list[Dump] = []
    for case in cases:
        row = case.model_dump(mode="json", exclude_defaults=True)
        for key in ("lines", "facts", "finished"):
            if key in row:
                row[key] = [_Flow(item) if isinstance(item, dict) else item for item in row[key]]
        rows.append(row)
    return yaml.dump(rows, Dumper=_Dumper, sort_keys=False, width=sys.maxsize, allow_unicode=True)


def _write(path: Path, text: str) -> None:
    staged = path.with_name(f".{path.name}.{os.getpid()}")
    staged.write_text(text, encoding="utf-8")  # noqa: R02 reason: a golden is a test input, not a run-directory record docs/adr/0029-the-conformance-kit.md#decoder-output-data-one
    staged.replace(path)


def _diff(expected: str, actual: str, *, name: str) -> str:
    lines = difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), f"expected {name}", "what the decoder said", lineterm=""
    )
    return "\n".join(lines) + f"\n(an intended change? run with {REGENERATE}=1 and review the diff)"

"""``tools/generate/generate.py``: what the generated schema and the record page must say."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import pytest

from coder_eval.schema.records.common import Outcome
from tools.generate import generate


def _schemas(tmp_path: Path) -> dict[str, dict]:
    generate.main(tmp_path / "json", tmp_path / "RECORD_FORMAT.md")
    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in sorted((tmp_path / "json").iterdir())}


def test_one_schema_per_record_file(tmp_path: Path) -> None:
    assert sorted(_schemas(tmp_path)) == [
        "execution.schema.json",
        "grades.schema.json",
        "plan.schema.json",
        "rows.schema.json",
        "run.schema.json",
        "stream.schema.json",
        "trajectory.schema.json",
    ]


def test_every_schema_names_the_dialect(tmp_path: Path) -> None:
    for schema in _schemas(tmp_path).values():
        assert schema["$schema"] == generate.JSON_SCHEMA_DIALECT


def test_a_record_pins_its_major_as_a_const(tmp_path: Path) -> None:
    grade = _schemas(tmp_path)["grades.schema.json"]
    assert grade["properties"]["schema_version"]["const"] == "1"


def test_the_trajectory_schema_carries_the_extension_models(tmp_path: Path) -> None:
    definitions = _schemas(tmp_path)["trajectory.schema.json"]["$defs"]
    expected = {
        "TrajectoryExtension",
        "AgentStepExtension",
        "UserStepExtension",
        "SystemStepExtension",
        "ToolCallExtension",
        "ObservationExtension",
    }
    assert expected <= set(definitions)


def test_the_row_file_has_its_own_surface(tmp_path: Path) -> None:
    """``rows.jsonl`` is the primary write path, so it is a record file like the rest."""
    rows = _schemas(tmp_path)["rows.schema.json"]
    assert "quarantine" in rows["properties"]
    generate.main(tmp_path / "json", tmp_path / "RECORD_FORMAT.md")
    text = (tmp_path / "RECORD_FORMAT.md").read_text(encoding="utf-8")
    assert "## `rows.jsonl`" in text
    assert "- **Written by:** every command that writes a replicate record" in text


def test_the_stream_schema_is_a_discriminated_union(tmp_path: Path) -> None:
    stream = _schemas(tmp_path)["stream.schema.json"]
    assert stream["discriminator"]["propertyName"] == "src"
    assert len(stream["oneOf"]) == 2


def test_the_markdown_names_every_record_file(tmp_path: Path) -> None:
    generate.main(tmp_path / "json", tmp_path / "RECORD_FORMAT.md")
    text = (tmp_path / "RECORD_FORMAT.md").read_text(encoding="utf-8")
    for surface in generate.SURFACES:
        assert f"## `{surface.filename}`" in text
        assert f"- **Written by:** {surface.writer}" in text


def test_the_markdown_carries_a_field_description_from_the_model(tmp_path: Path) -> None:
    generate.main(tmp_path / "json", tmp_path / "RECORD_FORMAT.md")
    text = (tmp_path / "RECORD_FORMAT.md").read_text(encoding="utf-8")
    assert "| `verdict` | `'PASS' \\| 'FAIL'` | What the gate decided. |" in text


def test_the_markdown_ends_with_one_newline(tmp_path: Path) -> None:
    generate.main(tmp_path / "json", tmp_path / "RECORD_FORMAT.md")
    text = (tmp_path / "RECORD_FORMAT.md").read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert not text.endswith("\n\n")


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        (int, "int"),
        (int | None, "int | None"),
        (list[str], "list[str]"),
        (dict[str, int], "dict[str, int]"),
        (tuple[str, ...], "tuple[str, ...]"),
    ],
    ids=["scalar", "optional", "list", "dict", "variadic-tuple"],
)
def test_the_type_renderer_reads_like_the_annotation(annotation: object, expected: str) -> None:
    assert generate.type_name(annotation) == expected


def test_an_enum_member_of_a_literal_renders_as_its_value() -> None:
    assert generate.type_name(Literal[Outcome.COMPLETED, Outcome.CRASHED]) == "'COMPLETED' | 'CRASHED'"


def test_a_string_literal_renders_as_before() -> None:
    assert generate.type_name(Literal["a", "b"]) == "'a' | 'b'"


def test_a_schema_filename_is_named_after_its_record_file() -> None:
    names = {surface.filename: generate.schema_filename(surface) for surface in generate.SURFACES}
    assert names["grades.jsonl"] == "grades.schema.json"
    assert names["plan.json"] == "plan.schema.json"


def test_no_schema_description_carries_a_rationale_line(tmp_path: Path) -> None:
    assert not [name for name, schema in _schemas(tmp_path).items() if "Rationale:" in json.dumps(schema)]

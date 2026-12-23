"""Generate the record surfaces: a JSON Schema per record file, ``docs/RECORD_FORMAT.md``, the
field reference ``docs/TASK_REFERENCE.md`` and the criteria reference (the Claude Code plugin's
copy and ``docs/CRITERIA.md``).

All come from the Pydantic models, so none can drift from them (R09). The output is
deterministic — sorted keys, ``\\n`` line endings, no timestamps — so running the generator
twice changes nothing and a stale surface is a failing test rather than a stale document.

Run it with ``make generate`` or ``python -m tools.generate.generate``.
"""

from __future__ import annotations

import json
import types
import typing
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, get_args, get_origin

from pydantic import BaseModel, TypeAdapter
from pydantic.fields import FieldInfo

from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.criteria.base import BaseSuccessCriterion
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.atif import ATIF_SCHEMA_VERSION, Trajectory
from coder_eval.schema.records.execution import ExecutionRecord
from coder_eval.schema.records.extension import (
    AgentStepExtension,
    ObservationExtension,
    SystemStepExtension,
    ToolCallExtension,
    TrajectoryExtension,
    UserStepExtension,
)
from coder_eval.schema.records.grade import Grade
from coder_eval.schema.records.index import RowSummary, RunIndex
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.records.stream import StreamLine
from tools.generate.criteria_doc import CRITERIA_DOC, render_criteria


JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_REF_TEMPLATE = "#/$defs/{model}"

DEFAULT_JSON_DIR = Path("src/coder_eval/schema/json")
DEFAULT_DOC = Path("docs/RECORD_FORMAT.md")
TASK_REFERENCE = Path("docs/TASK_REFERENCE.md")
DOCS_CRITERIA = Path("docs/CRITERIA.md")


class RecordSurface(NamedTuple):
    """One generated schema: the run-directory file it validates, its root and who writes it."""

    filename: str
    root: Any
    writer: str
    summary: str
    extras: tuple[type[BaseModel], ...] = ()


SURFACES: tuple[RecordSurface, ...] = (
    RecordSurface(
        "plan.json",
        Plan,
        "`run`, `execute`, `evaluate <task> <dir>` and `migrate`, once per run",
        "Everything one run was compiled to do.",
    ),
    RecordSurface(
        "trajectory.json",
        Trajectory,
        "`run`, `execute`, `evaluate` and `migrate`, from stream.jsonl; `aggregate --rederive` rebuilds it",
        f"{ATIF_SCHEMA_VERSION.replace('-v', ' v')} plus the typed coder_eval extension under each extra.",
        (
            TrajectoryExtension,
            AgentStepExtension,
            UserStepExtension,
            SystemStepExtension,
            ToolCallExtension,
            ObservationExtension,
        ),
    ),
    RecordSurface(
        "execution.json",
        ExecutionRecord,
        "`run`, `execute`, `evaluate` and `migrate`, from stream.jsonl; `aggregate --rederive` rebuilds it",
        "How the agent phase ran.",
    ),
    RecordSurface("grades.jsonl", Grade, "`run`, `evaluate` and `migrate`", "One grading pass per line, appended."),
    RecordSurface(
        "rows.jsonl",
        RowSummary,
        "every command that writes a replicate record",
        "One row per line, appended after every execution or grade write; run.json is built from it.",
    ),
    RecordSurface(
        "run.json", RunIndex, "every command that updates a run, and `aggregate`", "The typed rows and their tallies."
    ),
    RecordSurface(
        "stream.jsonl",
        StreamLine,
        "`run` and `execute`, as the harness streams",
        "One raw harness line or runner event per line.",
    ),
)


def schema_document(surface: RecordSurface) -> dict[str, Any]:
    """The JSON Schema for one surface, with every extension model reachable through ``$defs``."""
    schema: dict[str, Any] = dict(TypeAdapter(surface.root).json_schema(ref_template=_REF_TEMPLATE))
    definitions: dict[str, Any] = dict(schema.pop("$defs", {}))
    for extra in surface.extras:
        extra_schema: dict[str, Any] = dict(extra.model_json_schema(ref_template=_REF_TEMPLATE))
        definitions.update(extra_schema.pop("$defs", {}))
        definitions[extra.__name__] = extra_schema
    document = {"$schema": JSON_SCHEMA_DIALECT, **schema}
    if definitions:
        document["$defs"] = definitions
    return document


def schema_filename(surface: RecordSurface) -> str:
    """``plan.json`` becomes ``plan.schema.json``; ``grades.jsonl`` becomes ``grades.schema.json``."""
    return f"{surface.filename.split('.')[0]}.schema.json"


def render_markdown() -> str:
    """``docs/RECORD_FORMAT.md``: one section per record file, one table per model it reaches."""
    lines = [
        "# The record format",
        "",
        "Generated by `make generate` from the Pydantic models under `src/coder_eval/schema/records/`.",
        "Do not edit by hand; edit the models and regenerate. `tests/test_generated_surfaces.py`",
        "fails when this page and the models disagree.",
        "",
        "Every record file carries `schema_version`; a reader refuses an unknown major.",
        "",
        "Every stamp is UTC, written as ISO 8601 with a trailing `Z`.",
        "A stored duration is written rounded to the microsecond.",
        "",
        "`trajectory.json` and `execution.json` omit a key whose value is null;",
        "a reader treats a missing key as null.",
        "",
    ]
    for surface in SURFACES:
        lines += [
            f"## `{surface.filename}`",
            "",
            surface.summary,
            "",
            f"- **Written by:** {surface.writer}",
            f"- **Schema:** `src/coder_eval/schema/json/{schema_filename(surface)}`",
            "",
        ]
        for model in _reachable_models(surface):
            lines += _model_table(model)
    return "\n".join(lines).rstrip("\n") + "\n"


def render_task_reference() -> str:
    """``docs/TASK_REFERENCE.md``: every field a task or an experiment file takes, from the models.

    A criterion's fields are in the criteria reference, and a harness kind's own agent fields in
    its guide; this page lists the fields every file shares.
    """
    lines = [
        "# Task and experiment reference",
        "",
        "Generated by `make generate` from the Pydantic models under `src/coder_eval/schema/inputs/`.",
        "Do not edit by hand. The success criteria are in [the criteria reference](CRITERIA.md), and the",
        "fields a harness kind adds to `agent:` are in that kind's agent guide.",
        "",
    ]
    listed: list[type[BaseModel]] = []
    for title, root, extras in (
        ("Task files (`TaskDefinition`)", TaskDefinition, (BaseAgentConfig,)),
        ("Experiment files (`ExperimentDefinition`)", ExperimentDefinition, ()),
    ):
        lines += [f"## {title}", ""]
        for model in _reachable_models(RecordSurface("", root, "", "", extras)):
            if model in listed or issubclass(model, BaseSuccessCriterion):
                continue
            listed.append(model)
            lines += _model_table(model, defaults=True)
    return "\n".join(lines).rstrip("\n") + "\n"


def main(
    out_json: Path = DEFAULT_JSON_DIR,
    out_doc: Path = DEFAULT_DOC,
    out_criteria: Path = CRITERIA_DOC,
    out_reference: Path = TASK_REFERENCE,
    out_docs_criteria: Path = DOCS_CRITERIA,
) -> None:
    """Write every schema file into ``out_json``, the record-format page to ``out_doc``, the task
    reference to ``out_reference``, and the criteria reference to both of its homes."""
    out_json.mkdir(parents=True, exist_ok=True)
    for surface in SURFACES:
        text = json.dumps(schema_document(surface), indent=2, sort_keys=True) + "\n"
        (out_json / schema_filename(surface)).write_text(text, encoding="utf-8", newline="\n")
    criteria = render_criteria()
    for target, text in (
        (out_doc, render_markdown()),
        (out_criteria, criteria),
        (out_reference, render_task_reference()),
        (out_docs_criteria, criteria),
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _reachable_models(surface: RecordSurface) -> list[type[BaseModel]]:
    """Every model the surface reaches, roots first, each listed once."""
    found: list[type[BaseModel]] = []
    roots = [*_models_in(surface.root), *surface.extras]
    queue = list(roots)
    while queue:
        model = queue.pop(0)
        if model in found:
            continue
        found.append(model)
        for field in model.model_fields.values():
            queue.extend(_models_in(field.annotation))
    return found


def _models_in(annotation: Any) -> list[type[BaseModel]]:
    """Every Pydantic model named anywhere inside one annotation."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [model for argument in get_args(annotation) for model in _models_in(argument)]


def _model_table(model: type[BaseModel], *, defaults: bool = False) -> list[str]:
    """One model's fields as a table; ``defaults`` adds the default column an input model needs."""
    rows = [
        f"| `{name}` | `{_cell(type_name(field.annotation))}` |"
        + (f" {_cell(_default(field))} |" if defaults else "")
        + f" {_cell((field.description or '').strip())} |"
        for name, field in model.model_fields.items()
    ]
    doc = (model.__doc__ or "").strip().split("\n\n")[0].replace("\n", " ").strip()
    header = (
        ["| field | type | default | description |", "|---|---|---|---|"]
        if defaults
        else [
            "| field | type | description |",
            "|---|---|---|",
        ]
    )
    return [f"### `{model.__name__}`", "", doc, "", *header, *rows, ""]


_SHOWN_DEFAULT_CHARS = 40


def _default(field: FieldInfo) -> str:
    """A field's default as a reader writes it in YAML, or ``required``."""
    if field.is_required():
        return "required"
    value = field.get_default(call_default_factory=True)
    if isinstance(value, Enum):
        value = value.value
    shown = json.dumps(value, default=str) if value is not None else "null"
    return f"`{shown}`" if len(shown) <= _SHOWN_DEFAULT_CHARS else "(see the model)"


def _cell(text: str) -> str:
    """Escape the one character a markdown table row cannot carry raw."""
    return text.replace("|", "\\|")


def type_name(annotation: Any) -> str:
    """A readable one-line name for a field annotation, as a reader of the page would write it."""
    if annotation is None or annotation is type(None):
        return "None"
    if annotation is Any:
        return "Any"
    if annotation is Ellipsis:
        return "..."
    origin = get_origin(annotation)
    if origin is Annotated:
        return type_name(get_args(annotation)[0])
    if origin is Literal:
        return " | ".join(repr(value.value if isinstance(value, Enum) else value) for value in get_args(annotation))
    if origin in (typing.Union, types.UnionType):
        return " | ".join(type_name(argument) for argument in get_args(annotation))
    if origin is not None:
        return f"{_origin_name(origin)}[{', '.join(type_name(argument) for argument in get_args(annotation))}]"
    if isinstance(annotation, type):
        return annotation.__name__
    return str(annotation)


def _origin_name(origin: Any) -> str:
    return getattr(origin, "__name__", None) or str(origin)


if __name__ == "__main__":
    main()

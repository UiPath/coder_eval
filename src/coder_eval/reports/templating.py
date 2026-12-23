"""The three Jinja2 environments, their filters, the display shapes, and the one set of value formats.

A view carries strings, never numbers. Every unit conversion (milliseconds to seconds) and every
`Score` is formatted by a function here; a count or a ratio is formatted where the view builds
it. `Line` and `Table` are the two shapes every template lays out.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from urllib.parse import quote

import jinja2

from coder_eval.grading.suite import NO_MEASURED_ROW, GateVerdict
from coder_eval.kernel.toml_text import toml_string
from coder_eval.schema.records.common import MS_PER_SECOND, Measured, Score, Unmeasured, seconds


UNGRADED_SCORE_TEXT = "n/a"
"""What an unmeasured score shows. Never ``0.000``: that is a measurement of nothing."""

MISSING = "—"
"""What an unmeasured duration or count shows."""

NOT_AVAILABLE = "N/A"
"""What a report cell shows when the run has no value for it."""

_BACKTICKS = re.compile(r"`+")
_LOADER = jinja2.PackageLoader("coder_eval.reports", "templates")

type Line = tuple[str, str]
"""A ``(label, value)`` pair: ``- **label**: value`` in markdown, a labelled row in HTML."""


@dataclass(frozen=True)
class Table:
    """A header row and body rows of display cells."""

    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


def rate_text(score: Score, missing: str = UNGRADED_SCORE_TEXT) -> str:
    """A 0-1 rate as ``12.3%``, or ``missing`` when it was never measured."""
    match score:
        case Measured(value=value):
            return f"{value * 100:.1f}%"
        case Unmeasured():
            return missing


def gate_text(verdict: GateVerdict, reason: str | None = None) -> str:
    """The words of a suite's gate on the console, the report pages and the JUnit failure message.

    ``reason`` is the verdict's ``not_evaluated_reason``; without one, a gate that was not evaluated
    measured no row.
    """
    match verdict:
        case "passed":
            return "PASSED"
        case "failed":
            return "FAILED"
        case "not evaluated":
            return f"not evaluated ({reason or NO_MEASURED_ROW})"


def score_text(score: Score, missing: str = UNGRADED_SCORE_TEXT) -> str:
    """A 0-1 score as ``0.500``, or ``missing`` when it was never measured."""
    match score:
        case Measured(value=value):
            return f"{value:.3f}"
        case Unmeasured():
            return missing


def seconds_text(value: float | None) -> str:
    """A duration in seconds as ``8.1s``, or a dash when it was never measured."""
    return MISSING if value is None else f"{value:.1f}s"


def ms_text(value: float | None) -> str:
    """A duration in milliseconds as ``27ms`` under a second and ``2.33s`` above, or a dash."""
    if value is None:
        return MISSING
    if value < MS_PER_SECOND:
        return f"{value:.0f}ms"
    return f"{seconds(value):.2f}s"


def thousands(value: int) -> str:
    """A count with thousands separators: ``1,234``."""
    return f"{value:,}"


def count_text(value: int | None) -> str:
    """A count with thousands separators, or a dash when nobody reported it."""
    return MISSING if value is None else thousands(value)


def usd(value: float) -> str:
    """A cost to four places: ``$0.0233``."""
    return f"${value:.4f}"


def preview(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, with ``...`` when it was cut."""
    return text if len(text) <= limit else text[:limit] + "..."


def task_link(href: str) -> str:
    """A store href as a link: ``./`` keeps it a relative path whatever the variant id says, and
    percent-encoding keeps a ``#``, ``?`` or ``%`` in a task id from cutting it."""
    return "./" + quote(href)


def cell(value: str) -> str:
    """A markdown table cell: a ``|`` is escaped and a newline folds to a space."""
    return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def code(value: str) -> str:
    """An inline code span that no backtick in ``value`` can close early."""
    longest = max((len(run) for run in _BACKTICKS.findall(value)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{pad}{value}{pad}{fence}"


@functools.cache
def markdown_environment() -> jinja2.Environment:
    """The markdown environment: no autoescape, one emitted line per template line."""
    environment = jinja2.Environment(  # noqa: S701 — markdown, not HTML; cells go through the cell filter (ADR 0016)  # nosec B701
        loader=_LOADER,
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=False,
    )
    environment.filters["cell"] = cell
    environment.filters["code"] = code
    return environment


@functools.cache
def text_environment() -> jinja2.Environment:
    """The environment of the files a Harbor export writes: no autoescape, strings through ``toml``."""
    environment = jinja2.Environment(  # noqa: S701 — shell, TOML and Dockerfile text, not HTML (arch#harbor)  # nosec B701
        loader=_LOADER,
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    environment.filters["toml"] = toml_string
    return environment


@functools.cache
def html_environment() -> jinja2.Environment:
    """The HTML environment: every value escaped, inside attributes too."""
    return jinja2.Environment(
        loader=_LOADER,
        undefined=jinja2.StrictUndefined,
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )

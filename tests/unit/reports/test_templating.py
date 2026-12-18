"""The value formats every view uses, the two markdown filters, and the strict environments."""

from __future__ import annotations

from pathlib import Path

import jinja2
import pytest

from coder_eval.reports import templating
from coder_eval.reports.templating import (
    MISSING,
    NOT_AVAILABLE,
    UNGRADED_SCORE_TEXT,
    cell,
    code,
    html_environment,
    markdown_environment,
    ms_text,
    preview,
    rate_text,
    score_text,
    seconds_text,
    task_link,
    thousands,
    usd,
)
from coder_eval.schema.records.common import Measured, Unmeasured


@pytest.mark.parametrize(
    ("score", "text"), [(Measured(value=0.123), "12.3%"), (Measured(value=0.0), "0.0%"), (Unmeasured(), "n/a")]
)
def test_rate_text(score: Measured | Unmeasured, text: str) -> None:
    assert rate_text(score) == text


@pytest.mark.parametrize(
    ("score", "text"), [(Measured(value=0.5), "0.500"), (Measured(value=0.0), "0.000"), (Unmeasured(), "n/a")]
)
def test_score_text(score: Measured | Unmeasured, text: str) -> None:
    assert score_text(score) == text


def test_an_unmeasured_score_shows_the_callers_placeholder_never_zero() -> None:
    assert score_text(Unmeasured(), "N/A") == "N/A"
    assert rate_text(Unmeasured(), "N/A") == "N/A"
    assert UNGRADED_SCORE_TEXT == "n/a"
    assert NOT_AVAILABLE == "N/A"


@pytest.mark.parametrize(("value", "text"), [(8.14, "8.1s"), (0.0, "0.0s"), (None, MISSING)])
def test_seconds_text(value: float | None, text: str) -> None:
    assert seconds_text(value) == text


@pytest.mark.parametrize(
    ("value", "text"), [(27.4, "27ms"), (0.0, "0ms"), (999.0, "999ms"), (2330.0, "2.33s"), (None, MISSING)]
)
def test_ms_text(value: float | None, text: str) -> None:
    assert ms_text(value) == text


def test_thousands_and_usd() -> None:
    assert thousands(1234567) == "1,234,567"
    assert thousands(0) == "0"
    assert usd(0.02334) == "$0.0233"
    assert usd(0.0) == "$0.0000"


@pytest.mark.parametrize(("text", "limit", "shown"), [("abcdef", 3, "abc..."), ("abc", 3, "abc"), ("", 3, "")])
def test_preview(text: str, limit: int, shown: str) -> None:
    assert preview(text, limit) == shown


def test_cell_escapes_a_pipe_and_folds_newlines() -> None:
    assert cell("a|b\nc\r\nd") == "a\\|b c d"
    assert cell("plain") == "plain"


@pytest.mark.parametrize(
    ("value", "span"),
    [("x", "`x`"), ("a`b", "``a`b``"), ("a``b", "```a``b```"), ("`x", "`` `x ``"), ("", "``")],
)
def test_code_cannot_be_closed_early(value: str, span: str) -> None:
    assert code(value) == span


def test_the_markdown_filters_are_registered() -> None:
    environment = markdown_environment()
    assert environment.from_string("{{ 'a|b'|cell }} {{ 'x'|code }}").render() == "a\\|b `x`"


@pytest.mark.parametrize("environment", [markdown_environment, html_environment])
def test_the_environment_is_strict(environment) -> None:
    with pytest.raises(jinja2.UndefinedError):
        environment().from_string("{{ nothing_here }}").render()


def test_the_html_environment_escapes_and_the_markdown_one_does_not() -> None:
    assert html_environment().from_string("{{ v }}").render(v="<b>'&\"") == "&lt;b&gt;&#39;&amp;&#34;"
    assert markdown_environment().from_string("{{ v }}").render(v="<b>") == "<b>"


def test_a_task_link_is_always_a_relative_path() -> None:
    assert task_link("default/t/00/task.html") == "./default/t/00/task.html"
    assert task_link("javascript:alert(1)/t/00/task.html") == "./javascript%3Aalert%281%29/t/00/task.html"
    assert task_link("v/a#b?c%/00/task.html") == "./v/a%23b%3Fc%25/00/task.html"


def test_no_template_marks_record_text_safe() -> None:
    """Autoescape holds only while nothing opts out: the stylesheet comes in by ``include``."""
    templates = Path(templating.__file__).parent / "templates"
    for template in templates.glob("*.j2"):
        text = template.read_text(encoding="utf-8")
        assert "|safe" not in text.replace(" ", ""), template.name
        assert "Markup(" not in text, template.name
    assert '{% include "report.css" %}' in (templates / "base.html.j2").read_text(encoding="utf-8")


def test_the_text_environment_does_not_escape_html() -> None:
    template = templating.text_environment().from_string("{{ value }} {{ value | toml }}\n")
    assert template.render(value="<a&b>") == '<a&b> "<a&b>"\n'

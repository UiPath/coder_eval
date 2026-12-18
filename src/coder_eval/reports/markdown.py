"""`run.md`: the run view through `run.md.j2`."""

from __future__ import annotations

from coder_eval.reports.run_view import RunView
from coder_eval.reports.templating import markdown_environment


def render_run_md(view: RunView) -> str:
    """The text of `run.md`, with no trailing newline."""
    return markdown_environment().get_template("run.md.j2").render(view=view).rstrip("\n")

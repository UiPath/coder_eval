"""`run.html` and `task.html`: the run view and a replicate's task view through the HTML templates."""

from __future__ import annotations

from coder_eval.reports.run_view import RunView
from coder_eval.reports.task_view import TaskView
from coder_eval.reports.templating import html_environment


def render_run_html(view: RunView) -> str:
    """The text of `run.html`."""
    return html_environment().get_template("run.html.j2").render(view=view)


def render_task_html(view: TaskView) -> str:
    """The text of one `task.html`."""
    return html_environment().get_template("task.html.j2").render(view=view)

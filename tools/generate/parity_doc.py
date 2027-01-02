"""Generate the tables of ``docs/agents/HARNESS_PARITY.md``: what every registered harness honours
and reports.

The page is hand-written, apart from the region between ``START`` and ``END``, which is a
projection of the registry: it cannot drift from the contracts (R09), and a new plugin appears in
it the moment its entry point is installed. A kind of an unreleased package (`released_kinds`) is
not on the page: the page is public. Four refusals in
``resolve/contract.py`` and three ``run_limits`` descriptions send a reader here, so every row
those messages name — the gated fields, the permission modes, ``usage_granularity``,
``reports_cost`` and the canonical tool vocabulary — has a column.

The output is deterministic: rows sorted by kind, values sorted inside a cell, ``\\n`` endings.

Run it with ``make generate`` or ``python -m tools.generate.parity_doc``.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.harness.base import CliHarness, Harness
from coder_eval.harness.registry import registry
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES
from coder_eval.schema.inputs.harness_contract import HarnessContract, VersionRange
from tools.generate.markers import replace_between
from tools.workspace import released_kinds


DEFAULT_DOC = Path("docs/agents/HARNESS_PARITY.md")
START = "<!-- harness-parity:start -->"
END = "<!-- harness-parity:end -->"

_HONOURED = ("system_prompt", "plugin_skills", "permission_mode", "allowed_tools", "disallowed_tools")
"""The contract rows `resolve/contract.py::GATED_ROWS` gates an agent field on, in that order."""

_REPORTED = (
    "cooperative_stop",
    "reports_cost",
    "hidden_model_calls",
    "reports_first_output_latency",
    "honours_route",
    "empty_turn_exempt",
    "session_resume",
)
"""The contract's plain booleans, rendered as yes/no in the reporting table."""


def render_harness_parity() -> str:
    """The generated region: one table per question a refusal message asks of the page."""
    kinds = dict(sorted(released_kinds(registry()).items()))
    lines = [*_honoured_table(kinds), *_reporting_table(kinds), *_tools_table(kinds)]
    return "\n".join(lines).rstrip("\n")


def main(out_doc: Path = DEFAULT_DOC) -> None:
    """Rewrite the region of the page. A missing page or a missing marker pair raises."""
    page = out_doc.read_text(encoding="utf-8")
    out_doc.write_text(replace_between(page, START, END, render_harness_parity()), encoding="utf-8", newline="\n")


def _honoured_table(kinds: dict[str, type[Harness]]) -> list[str]:
    header = [
        "## What each harness honours",
        "",
        "`unset` is the kind config's `permission_mode` default: the mode a task runs with when no "
        + "layer sets one. An experiment you pass with `-e` can set another per kind, and `plan` shows the mode "
        + "a task runs with.",
        "",
        "| kind | " + " | ".join(_HONOURED) + " | permission modes | unset |",
    ]
    header.append("|---|" + "---|" * (len(_HONOURED) + 2))
    rows = [
        f"| `{kind}` | "
        + " | ".join(str(getattr(harness.contract, row).value) for row in _HONOURED)
        + f" | {_modes(harness.contract)} | {_unset_mode(harness)} |"
        for kind, harness in kinds.items()
    ]
    return [*header, *rows, ""]


def _reporting_table(kinds: dict[str, type[Harness]]) -> list[str]:
    columns = ("transport", "raw_kind", "timing_basis", "usage_granularity", *_REPORTED, "stall", "version range")
    header = ["## How each harness reports", "", "| kind | " + " | ".join(columns) + " |"]
    header.append("|---|" + "---|" * len(columns))
    rows: list[str] = []
    for kind, harness in kinds.items():
        contract = harness.contract
        cells = [
            _transport(harness),
            contract.raw_kind,
            contract.timing_basis.value,
            contract.usage_granularity.value,
            *(_yes_no(bool(getattr(contract, row))) for row in _REPORTED),
            "none" if contract.stall_seconds is None else f"{contract.stall_seconds}s",
            _range(contract.version_range),
        ]
        rows.append(f"| `{kind}` | " + " | ".join(cells) + " |")
    return [*header, *rows, ""]


def _tools_table(kinds: dict[str, type[Harness]]) -> list[str]:
    header = [
        "## The canonical tool vocabulary",
        "",
        "`agent.allowed_tools` and `agent.disallowed_tools` take canonical names. A name a harness",
        "has no tool for is listed here: setting it restricts nothing on that kind. A tool in the ungranted",
        "column cannot be in an allowlist: `plan --strict` refuses it, and `plan` drops it when the list",
        "holds another entry.",
        "",
        "The canonical names: " + ", ".join(f"`{name}`" for name in sorted(CANONICAL_TOOL_NAMES)) + ".",
        "",
        "| kind | mcp names | no equivalent | ungranted |",
        "|---|---|---|---|",
    ]
    rows: list[str] = []
    for kind, harness in kinds.items():
        tool_names = harness.tool_names
        if tool_names is None:
            rows.append(f"| `{kind}` | no | the kind honours no tool list | — |")
            continue
        absent = sorted(name for name, natives in tool_names.names.items() if not natives)
        rows.append(
            f"| `{kind}` | {_yes_no(tool_names.mcp_names)} | "
            + (", ".join(f"`{name}`" for name in absent) or "none")
            + " | "
            + (", ".join(f"`{name}`" for name in sorted(tool_names.ungranted)) or "none")
            + " |"
        )
    return [*header, *rows, ""]


def _transport(harness: type[Harness]) -> str:
    return "cli" if issubclass(harness, CliHarness) else "adapter"


def _modes(contract: HarnessContract) -> str:
    modes = contract.permission_modes
    return "none" if not modes else ", ".join(f"`{mode}`" for mode in sorted(str(mode) for mode in modes))


def _unset_mode(harness: type[Harness]) -> str:
    default = harness.config_model.model_fields["permission_mode"].default
    return "—" if default is None else f"`{default}`"


def _range(version_range: VersionRange | None) -> str:
    return "any" if version_range is None else str(version_range)


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


if __name__ == "__main__":
    main()

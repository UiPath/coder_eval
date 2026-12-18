"""``$VAR`` expansion, and the value it produces.

Moved whole from ``tests/unit/resolve/test_load.py`` with `expand_env_vars` itself: the rule is a
`schema/inputs/` leaf now, because `env` expands an ``extra_mounts`` entry with it and `resolve`
expands every path a YAML names (ADR 0009).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest

from coder_eval.schema.inputs.credentials import WITHHELD
from coder_eval.schema.inputs.env_expand import Expanded, env_names, expand_env_vars, undefined_env_names


class TestExpandEnvVars:
    def test_bare_and_brace_forms_expand(self) -> None:
        assert expand_env_vars("$A/${B}", {"A": "x", "B": "y"}).value == "x/y"

    def test_undefined_is_left_as_written(self) -> None:
        assert expand_env_vars("$NOPE/tail", {}).value == "$NOPE/tail"

    def test_a_row_reference_never_matches(self) -> None:
        assert expand_env_vars("${row.field}", {"row": "x"}).value == "${row.field}"


class TestAnExpandedValueRedactsItself:
    """The value may be a credential, so every way of turning it into text redacts."""

    _SECRET = "sk-ant-TOPSECRET"  # noqa: S105 — the fake value these tests prove never escapes

    def _expanded(self) -> Expanded:
        return expand_env_vars("$SECRET/tail", {"SECRET": self._SECRET})

    @pytest.mark.parametrize(
        "render",
        [str, repr, lambda value: f"{value}", lambda value: f"{value!s}", lambda value: f"{value!r}"],
        ids=["str", "repr", "f-string", "f-string-str", "f-string-repr"],
    )
    def test_every_rendering_redacts(self, render: Callable[[Expanded], str]) -> None:
        rendered = render(self._expanded())
        assert self._SECRET not in rendered
        assert "$SECRET" in rendered

    @pytest.mark.parametrize("spec", [">40", "<10", "^30", ".5", "s"], ids=lambda value: value)
    def test_a_format_spec_does_not_reach_the_value(self, spec: str) -> None:
        """The spec is ignored: padding the real value would be the leak in a fixed-width column."""
        rendered = format(self._expanded(), spec)
        assert self._SECRET not in rendered
        assert "$SECRET" in rendered

    def test_a_logged_expanded_value_is_redacted(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            logging.getLogger("test_load").warning("resolved %s", self._expanded())
        assert self._SECRET not in caplog.text
        assert "$SECRET" in caplog.text

    def test_the_real_value_is_reachable_through_value(self) -> None:
        assert self._expanded().value == f"{self._SECRET}/tail"

    def test_it_carries_the_authored_spelling(self) -> None:
        assert self._expanded().raw == "$SECRET/tail"

    def test_it_does_not_compare_equal_to_a_bare_string(self) -> None:
        """Neither to the value nor to the redaction: a comparison that quietly succeeded against
        the redaction would be the same defect one layer down."""
        expanded = self._expanded()
        assert expanded != f"{self._SECRET}/tail"
        assert expanded != str(expanded)

    def test_it_is_frozen(self) -> None:
        with pytest.raises(AttributeError):
            self._expanded().value = "anything"  # type: ignore[misc]


class TestEnvNames:
    def test_it_lists_every_name_in_order_without_duplicates(self) -> None:
        assert env_names("$A/${B}/$A/${C}") == ["A", "B", "C"]

    def test_a_string_with_no_reference_names_nothing(self) -> None:
        assert env_names("/plain/path") == []

    def test_a_dotted_reference_is_not_a_name(self) -> None:
        assert env_names("${row.field}") == []


class TestUndefinedEnvNames:
    def test_it_reports_only_what_the_mapping_lacks(self) -> None:
        assert undefined_env_names("$A/$B", {"A": "x"}) == ["B"]

    def test_a_fully_defined_string_reports_nothing(self) -> None:
        assert undefined_env_names("$A", {"A": "x"}) == []

    def test_an_empty_value_still_counts_as_defined(self) -> None:
        """``os.path.expandvars`` expands an empty value; only an absent name is undefined."""
        assert undefined_env_names("$A", {"A": ""}) == []


def test_the_withheld_clause_names_no_value() -> None:
    """It is the sentence every sink says instead of naming an expansion."""
    assert "credential" in WITHHELD

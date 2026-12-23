"""`toml_string`: the one TOML basic string every writer of TOML text uses."""

from __future__ import annotations

import tomllib

import pytest

from coder_eval.kernel.toml_text import toml_string


@pytest.mark.parametrize(
    "text", ["plain", 'a "quoted" \\ path', "two\nlines\ttab", "naïve — ünïcode", "\x00\x1f\x7f", "party 🎉"]
)
def test_it_is_a_basic_string_tomllib_reads_back(text: str) -> None:
    rendered = toml_string(text)
    assert "\n" not in rendered
    assert tomllib.loads(f"value = {rendered}\n") == {"value": text}


def test_del_is_escaped() -> None:
    """JSON leaves DEL literal, and TOML forbids it in a basic string."""
    assert toml_string("a\x7fb") == '"a\\u007fb"'


def test_a_character_past_the_basic_plane_is_written_as_itself() -> None:
    """A JSON surrogate pair is no TOML escape."""
    assert toml_string("\U0001f600") == '"\U0001f600"'

"""The one TOML basic string that every writer of TOML text uses."""

from __future__ import annotations

import json


def toml_string(value: str) -> str:
    """A TOML basic string. JSON escapes the quote, the backslash and every control character TOML
    forbids except DEL; non-ASCII text stays literal, since a JSON surrogate pair is not valid TOML."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

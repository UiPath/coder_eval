"""A generated region inside a hand-written file: the lines between a start and an end marker."""

import re


def _pattern(start: str, end: str) -> re.Pattern[str]:
    return re.compile(re.escape(start) + r"\n(.*?)\n?" + re.escape(end), re.DOTALL)


def _only_match(text: str, start: str, end: str) -> re.Match[str]:
    matches = list(_pattern(start, end).finditer(text))
    if not matches:
        raise ValueError(f"marker pair {start!r} .. {end!r} not found in the target file")
    if len(matches) > 1:
        raise ValueError(f"marker pair {start!r} .. {end!r} appears {len(matches)} times in the target file")
    return matches[0]


def replace_between(text: str, start: str, end: str, body: str) -> str:
    """``text`` with the lines between the ``start`` and ``end`` marker lines replaced by ``body``.

    The markers stay. Raises ``ValueError`` unless ``text`` holds the pair exactly once.
    """
    match = _only_match(text, start, end)
    return f"{text[: match.start()]}{start}\n{body}\n{end}{text[match.end() :]}"


def region(text: str, start: str, end: str) -> str:
    """The lines between the ``start`` and ``end`` marker lines. Raises ``ValueError`` unless the pair
    appears exactly once."""
    return _only_match(text, start, end).group(1)

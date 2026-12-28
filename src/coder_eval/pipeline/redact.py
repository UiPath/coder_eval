"""Redact credentials from every text the run store writes.

Two sources: the values of the run's credential-named variables, and the token shapes an issuer
stamps on a secret. One compiled alternation, longest value first, then the shapes.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property

from coder_eval.schema.inputs.credentials import is_credential_name
from coder_eval.schema.records.plan import Plan


REDACTED = "(REDACTED)"
"""What a secret becomes. No quote or backslash, so JSON still parses; no leading ``[`` or ``*``,
so a YAML plain scalar stays a string; no ``<``, so Markdown shows it."""

MIN_SECRET_CHARS = 8
"""A shorter value is not redacted: it would erase common words, such as a region name. An
all-digit value is not either: it can be a JSON number, and a redaction would tear the record."""


_JSON_ESCAPE_LETTERS = frozenset('bfnrtu"/\\')
"""The characters a JSON backslash escape can start with: a value that starts with one may be an
escape's own letter after a backslash."""


def _after_edge(literal_length: int, *, backslash: bool) -> str:
    """The assertion, placed right after a literal of ``literal_length`` characters, that the literal
    started at a word edge: no letter or digit before it (nor, with ``backslash``, a backslash, so a
    value that starts with a `_JSON_ESCAPE_LETTERS` letter never starts on a JSON escape's own
    letter), or a JSON ``\\n``, ``\\r`` or ``\\t`` escape, such as the line break of a listed file.
    Without ``backslash``, a value that does not start with an escape letter is redacted after a
    Windows path separator. The check follows the literal because a pattern that starts with a
    lookbehind makes ``re`` try every position of the text."""
    before = r"[A-Za-z0-9\\]" if backslash else "[A-Za-z0-9]"
    return rf"(?:(?<!{before}[\s\S]{{{literal_length}}})|(?<=\\[nrt][\s\S]{{{literal_length}}}))"


_PEM_BODY_CHARS = 8192
"""How far a private-key match looks for its END line, so a lone header cannot scan a whole file.
A header with no END line within it redacts the key body that follows it (base64, whitespace, an
encrypted key's ``Proc-Type:`` and ``DEK-Info:`` lines and JSON line escapes), at most that far:
a cap can cut the END line off."""

TOKEN_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "an anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "an openai key": re.compile(r"sk-" + _after_edge(3, backslash=False) + r"(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}"),
    "a vendor token": re.compile(
        r"gh[pousr]_(?:[0-9]+_eyJ[A-Za-z0-9_-]{17,}(?:\.[A-Za-z0-9_-]+)*|[A-Za-z0-9]{20,}[A-Za-z0-9_]*|"
        + _after_edge(4, backslash=False)
        + r"(?:[0-9]+_(?=[a-z_-]{0,64}[A-Z0-9])[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*|"
        + r"(?![0-9]+_)(?=[a-z_]{0,64}[A-Z0-9])[A-Za-z0-9_]{20,}))|github_pat_[A-Za-z0-9_]{20,}|"
        + r"xox[abcdeprs]-(?=[A-Za-z-]{0,64}[0-9])[A-Za-z0-9-]{10,}"
    ),
    "a cloud key": re.compile(
        r"(?:AKIA|ASIA)"
        + _after_edge(4, backslash=False)
        + r"[0-9A-Z]{16}(?![0-9A-Z])|"
        + r"AIza"
        + _after_edge(4, backslash=False)
        + r"[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"
    ),
    "a json web token": re.compile(r"eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+"),
    "a private key": re.compile(
        rf"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[\s\S]{{0,{_PEM_BODY_CHARS}}}?-----END [A-Z ]*PRIVATE KEY-----"
        + rf"|(?:[A-Za-z0-9+/=:,\s-]|\\[nr]){{0,{_PEM_BODY_CHARS}}})"
    ),
    "a url password": re.compile(r"(?<=://)[^\s/@:\"'`\\]+:[^\s/@\"'`\\]+(?=@)"),
}
"""The shapes an issuer stamps on a secret, by what each is. They apply whatever the environ held.
A URL's ``user:password`` is redacted whole and its host is kept; a user name alone is kept."""


_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_KEY_BODY = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\r\n")


def _redact_headless_key_bodies(text: str) -> str:
    """Each private-key END line left after the shapes, with the key body before it: a tail cut can
    drop the BEGIN header. One linear walk back from each END line, at most `_PEM_BODY_CHARS`; it
    takes base64, line breaks and a JSON ``\\n`` or ``\\r`` escape, so it never crosses a quote."""
    parts: list[str] = []
    last = 0
    for found in _KEY_END.finditer(text):
        start, floor = found.start(), max(last, found.start() - _PEM_BODY_CHARS)
        while start > floor:
            escape = text[start - 1] == "\\" and text[start] in "nr"
            if not (escape or text[start - 1] in _KEY_BODY):
                break
            start -= 1
        parts += [text[last:start], REDACTED]
        last = found.end()
    return "".join([*parts, text[last:]]) if parts else text


def _json_escaped(text: str, ascii_only: bool) -> str:
    return json.dumps(text, ensure_ascii=ascii_only)[1:-1]


@dataclass(frozen=True)
class Redactor:
    """The run's secret values; the token shapes are always part of it."""

    values: frozenset[str] = frozenset()

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> Redactor:
        """Every credential-named value of at least `MIN_SECRET_CHARS`, as written and JSON-escaped
        once and twice (a stream line holds JSON inside JSON), each escape with ``\\u`` for a
        non-ASCII character or with the character kept, as Pydantic and ``JSON.stringify`` write it."""
        values: set[str] = set()
        for name, value in environ.items():
            if is_credential_name(name) and len(value) >= MIN_SECRET_CHARS and not value.isdigit():
                once = {_json_escaped(value, ascii_only) for ascii_only in (True, False)}
                values |= {
                    value,
                    *once,
                    *(_json_escaped(text, ascii_only) for text in once for ascii_only in (True, False)),
                }
        return cls(frozenset(values))

    @cached_property
    def _pattern(self) -> re.Pattern[str]:
        literals = [
            re.escape(value) + _after_edge(len(value), backslash=value[0] in _JSON_ESCAPE_LETTERS) + r"(?![A-Za-z0-9])"
            for value in sorted(self.values, key=len, reverse=True)
        ]
        return re.compile("|".join([*literals, *(pattern.pattern for pattern in TOKEN_PATTERNS.values())]))

    def redact(self, text: str) -> str:
        return _redact_headless_key_bodies(self._pattern.sub(REDACTED, text))


CREDENTIAL_PATHS_SHOWN = 5
"""How many JSON paths an `InlineCredentialError` names before it says there are more."""


class InlineCredentialError(ValueError):
    """A plan holds a credential inline; the message names where, never the value."""


def refuse_inline_credentials(plan: Plan, redactor: Redactor) -> None:
    """Refuse a plan that holds a value ``redactor`` would change.

    ``plan.json`` is written unredacted, because its digest is its identity, so a credential in it
    must never reach it.

    Raises:
        InlineCredentialError: a string or a mapping key of the plan holds a credential value or a
            token shape. The message names the JSON path of each (a key by its mapping, never the
            key itself) and the fix.
    """
    leaves = list(_string_leaves(plan.model_dump(mode="json"), "$"))
    held = {text for text in {text for _, text in leaves} if redactor.redact(text) != text}
    found = [path for path, text in leaves if text in held]
    if found:
        more = " …" if len(found) > CREDENTIAL_PATHS_SHOWN else ""
        raise InlineCredentialError(
            "the plan holds a token or the value of a credential-named shell variable at "
            + f"{', '.join(found[:CREDENTIAL_PATHS_SHOWN])}{more}. Pass a credential through env_params, "
            + "env_passthrough or build.secrets, never inline; if a shell variable's value only happens "
            + "to equal task text, unset or rename that variable"
        )


def _string_leaves(value: object, path: str) -> Iterator[tuple[str, str]]:
    match value:
        case str():
            yield path, value
        case dict():
            for key, item in value.items():
                yield f"{path} (a key)", str(key)
                yield from _string_leaves(item, f"{path}.{key}")
        case list():
            for index, item in enumerate(value):
                yield from _string_leaves(item, f"{path}[{index}]")
        case _:
            pass


class RedactingFormatter(logging.Formatter):
    """Format a record as the base class does, the traceback included, then redact the text.

    The record's ``msg`` and ``args`` are not changed, so another handler still sees what was
    logged; the base class caches its unredacted traceback text on the record, as it always does.
    """

    def __init__(self, redactor: Redactor, fmt: str | None = None, datefmt: str | None = None) -> None:
        super().__init__(fmt, datefmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.redact(super().format(record))

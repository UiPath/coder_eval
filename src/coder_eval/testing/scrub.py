"""Turn one live ``stream.jsonl`` into a committed fixture: no host path, no host inventory, no id.

`scrub_stream` is a gate, not a convention. It masks every host path, gives every uuid a stable
stand-in, reduces the CLI's ``system/init`` line to the fields the decoder reads, replaces the
identifiers a stored line carries beside its text, re-stamps the lines evenly, puts the stamp's
date in place of every calendar date — and then re-reads its own output. A line, or a content
block reassembled from the fragments the CLI streamed it in, that still matches a leak pattern
raises `LeakError` instead of reaching the tree.

The joined text of a streamed block is what is scrubbed and checked, and it is cut back into the
same number of fragments. A run of fragments is keyed by its thread and its block index.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import tempfile
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from coder_eval.kernel.timing import EPOCH, at_ms, elapsed_ms
from coder_eval.pipeline.redact import TOKEN_PATTERNS
from coder_eval.schema.records.common import naive_utc
from coder_eval.testing import STAMP


__all__ = [
    "FIXTURE_SKILLS",
    "FIXTURE_TOOLS",
    "HOST_FILE_TEXT",
    "INIT_KEPT",
    "PLATFORM_TEMP",
    "SECRET_MARK",
    "STAND_IN_EPOCH_MS",
    "STAND_IN_ID_MARK",
    "STAND_IN_SIGNATURE",
    "STAND_IN_TIMESTAMP",
    "STAND_IN_WORKSPACE",
    "LeakError",
    "masked_paths",
    "refuse_leaks_in",
    "scrub_stream",
]


class LeakError(RuntimeError):
    """A scrubbed stream still carries something that identifies the recording host.

    It is also what an unattributable content block raises: a scrub that cannot tell whose
    fragments it is joining cannot say the joined text is clean, so it refuses rather than guesses.
    """


STAND_IN_WORKSPACE = "/workspace"
STAND_IN_HOST = "fixture-host"
STAND_IN_UID = "claude-uid"
STAND_IN_SIGNATURE = "c2NydWJiZWQtdGhpbmtpbmctc2lnbmF0dXJl"
"""What replaces any signature-shaped field: they all carry account-scoped provider state.

Claude's ``signature`` embeds the recording account's organisation id in its protobuf; Pi's
``thinkingSignature`` carries the provider's ``encrypted_content`` reasoning blob and its
``textSignature`` the message identity behind it. The rule is the field's shape — `_SIGNATURE_FIELD`
— and not one literal name, because a rule written for one spelling let the blob past the gate
once already."""

STAND_IN_ID_MARK = "scrubbed"
"""What every provider-prefixed id stand-in spells after its prefix, so a re-scrub can tell its own."""

SECRET_MARK = "<credential>"  # noqa: S105 — the stand-in, which is the opposite of one
"""What stands in for a credential value inside the message a `LeakError` carries."""

STAND_IN_PID_BASE = 4000
LINE_GAP_MS = 100
"""What an exported fixture's lines are spaced by, like every other Claude fixture's."""

STAND_IN_TIMESTAMP = f"{STAMP.isoformat(timespec='milliseconds')}Z"
"""What replaces the CLI's own ``timestamp``, so an embedded stamp shares the basis ``t`` is respaced on."""

STAND_IN_EPOCH_MS = int(elapsed_ms(EPOCH, STAMP))
"""The first epoch-millisecond stamp a fixture carries: `STAMP` itself, read through UTC.

A `CLI_EPOCH_MS` decoder reads its generation windows from such a stamp
(`coder_eval.spi.at_epoch_ms`, also through UTC), so a stand-in on another clock than the one
``t`` is respaced on would put every window outside the turn it belongs to. The stamps keep their
order: the nth distinct value a stream carries becomes the nth step of the same ladder, so a
decoder that swapped a start for an end still fails.
"""

DROPPED_TYPES = ("control_response", "rate_limit_event")
"""The line types a fixture never keeps. The decoder returns nothing for either, so a replay is unchanged.

``control_response`` answers the handshake with the host's command inventory. ``rate_limit_event``
is the recording account's plan state — which window it is in, how much of it is used and when it
resets — and its stamps are epoch SECONDS, which the epoch rule is deliberately too coarse to see.
"""

DROPPED_SUBTYPE_PREFIX = "hook_"
"""The ``system`` subtype family a fixture never keeps: what the recording HOST's own hooks wrote.

A ``SessionStart`` hook declared in a machine's managed or user settings runs inside every live
turn and republishes its own ``stdout`` and ``stderr`` on these lines. On one host that is a
marketplace clone, naming a git remote, a cache path and which token it could not find — the
machine's configuration, not anything the run produced, which is the class `DROPPED_TYPES` exists
for. `ClaudeDecoder._system` answers nothing for any ``system`` subtype but ``init``, so a replay
is unchanged.
"""

TEMP_ROOTS = ("/private/tmp", "/tmp")  # noqa: S108 — masked, never written  # nosec B108
"""The temp roots that carry no per-user token, so masking the prefix masks the whole of them.

macOS puts its temp tree under ``/var/folders/<pair>/<per-user token>/``, whose token IS the
identifier. That one is masked from `tempfile.gettempdir` and its parent, never as a prefix: a
half-masked ``/var/folders`` would strip the words and leave the token, so anything of that shape
the mask did not reach is a leak rather than a near miss."""

HOST_FILE_TEXT = "(a file of the recording host, outside the run)"
"""What replaces the text a Delegate ``ReadFile`` returned for a file outside every masked root.

A Delegate recording ran while the host still showed the desktop app's skills, and a model that
read one quoted the installed app's document back. That is the host's inventory, not
the run's.
"""

HOST_RESULT_KEPT = ("responseType",)
"""The only keys a masked host read keeps beside its stand-in ``content``: what the decoder reads its status from.

The read's text is not only in ``content``: the SDK also returns the file under ``attachments`` and
the skill's catalogue entry under ``metadata``, and the first recording's gate found ``/Users/`` in
the attachment. No decoder reads either, so dropping them changes no replay.
"""

INIT_KEPT = (
    "type",
    "subtype",
    "cwd",
    "session_id",
    "uuid",
    "model",
    "permissionMode",
    "claude_code_version",
    "mcp_servers",
)
"""The only ``system/init`` fields a fixture keeps: what the decoder and the live cases read.

Everything else on that line — the tool, command, skill, agent and capability lists, the output
style, the analytics flag, the memory paths and the messaging socket — is the recording host's own
product surface, which is the same payload class the ``control_response`` handshake is dropped for.
"""

FIXTURE_TOOLS = ("Bash", "Read", "Write", "Task", "mcp__fixture__ping")
"""The synthetic tool list a fixture carries, with one ``mcp__`` entry so `Applied.mcp_tools` fills."""

FIXTURE_SKILLS = ("fixture-skill",)
"""The synthetic skill list a fixture carries, so `Applied.skills_listed` stays exercised."""

_HOST_NAME_FLOOR = 6
_SIGNATURE_FLOOR = 32
_SECRET_FLOOR = 8
"""How long a credential value must be before the gate searches for it: a short one is a word."""
_EPOCH_MS_FLOOR = 1500000000000
_EPOCH_S_FLOOR = 1500000000
_EPOCH_S_FIELDS = frozenset({"started_at", "completed_at", "created_at", "updated_at", "recency_at"})
"""The names a CLI gives a stamp in epoch SECONDS. Codex's own ``turn`` carries two of them and its
``thread`` the other three.

Named, unlike the millisecond rule: a count of that size is not rare, and only its name says it is
a clock."""
_STREAMED_FIELDS = ("partial_json", "text", "thinking", "signature", "citation")
"""The delta fields the CLI streams a block's content in, a few characters at a time.

``signature`` is named here so a chunked one is joined, replaced and checked by the same rule a
whole one is, rather than caught incidentally by the per-fragment length floor. ``citation`` is an
object on 2.1.x, so joining it does nothing today and catches a string form if one ever arrives.
"""

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_STAND_IN_UUID = re.compile(r"00000000-0000-4000-8000-\d{12}")

_SIGNATURE_FIELD = re.compile(r"[Ss]ignature\Z")
"""Which field names carry a signature: ``signature``, ``thinkingSignature``, ``textSignature``."""

_PREFIXED_ID = re.compile(r"\b[A-Za-z]{2,6}_(?:[a-z]{3,5}_)?(?=[A-Za-z0-9]*\d|(?:[a-z0-9]*[A-Z]){3})[A-Za-z0-9]{16,}\b")
"""A provider-stamped id: a short prefix, an underscore, and sixteen or more base62 that look random.

``ses_``, ``msg_``, ``prt_``, ``call_``, ``resp_``, ``fc_`` and ``rs_`` are the ones the CLIs stamp,
and a uuid rule reaches none of them. A provider segment may follow the prefix (``toolu_vrtx_``).
Random base62 is a digit or three capitals: a body of 24 draws no digit about one time in seventy,
and Codex's first live recording carried two such call ids past a rule that asked for the digit
alone. The length floor and those two tests keep an ordinary ``input_tokens``-shaped word and a
camelCase name with fewer than three capitals (``is_notificationSupported``) out of it. A name with
three capitals and a body of sixteen or more (``test_ParseHTMLDocumentFromURL``) IS replaced, by one
stable stand-in per spelling, so a replay reads the same text at every mention of it."""

_STAND_IN_ID = re.compile(rf"[A-Za-z]{{2,6}}_{STAND_IN_ID_MARK}\d{{12}}")

_CALENDAR_DATE = re.compile(
    r"(?<![0-9])(?<![A-Za-z0-9]-)\d{4}([-/])[01]\d\1[0-3]\d(?![0-9])|(?<![0-9])\d{4}-[01]\d-[0-3]\d(?=T)"
)
"""A calendar date in text: a path the CLI named after the day, or a stamp in a message.

A date that ends a name (a dated API version or model id) is part of the name and stays,
unless a time follows it, as in Codex's ``rollout-<date>T<time>-<id>.jsonl``."""

_AGENT_PATH_KEYS = tuple(
    re.escape(f"{quote}agent_path{quote}:{space}{quote}") for quote in ('"', '\\"') for space in ("", " ")
)
"""A JSON ``agent_path`` key up to its value's opening quote, plain or escaped once, compact or spaced."""
_NOT_AFTER_AGENT_PATH = "".join(f"(?<!{key})" for key in _AGENT_PATH_KEYS)
_AFTER_AGENT_PATH = "(?:" + "|".join(f"(?<={key})" for key in _AGENT_PATH_KEYS) + ")"
_AGENT_TREE_TAIL = r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\\?"'
"""The rest of an agent-tree name after ``/root/``: one or more name segments, up to the closing quote."""
_ROOT_DIRECTORY = rf"{_NOT_AFTER_AGENT_PATH}/root/|{_AFTER_AGENT_PATH}/root/(?!{_AGENT_TREE_TAIL})"
"""``/root/`` anywhere but at the start of an agent-tree-shaped ``agent_path`` value.

Codex names a v2 sub-agent by its place in the agent tree, ``/root/<name>``: that value is a
name, not a host path, so it alone passes the root-directory pattern. A mask would change the
bytes the decoder reads."""

_LEAK: tuple[tuple[str, re.Pattern[str]], ...] = (
    # A home, a root account or a platform temp tree, in either the path or the "/"-as-"-" form
    # Claude Code names a project directory with.
    ("a home or root directory", re.compile(rf"/Users/|/home/[a-z]|{_ROOT_DIRECTORY}")),
    ("a platform temp root", re.compile(r"/var/folders|/private/var|/private/tmp|folders/\w{2}/\w{8,}")),
    ("a working directory spelled as a name", re.compile(r"-Users-|-home-|-var-folders-|-private-")),
    ("a percent-encoded host path", re.compile(r"%2F(?:Users|home|root|var%2Ffolders|private)%2F", re.IGNORECASE)),
    ("a tilde-relative path", re.compile(r"~/[A-Za-z0-9._]")),
    ("a windows path", re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\{1,4}(?![nrtbf\"\\/])[A-Za-z0-9_.$ -]|\\\\\?\\")),
    ("a per-user CLI directory", re.compile(r"claude-\d{3,6}\b")),
    # Whatever names the machine or how to reach it.
    ("a hostname", re.compile(r"\b[A-Za-z0-9][A-Za-z0-9-]{3,}\.local\b")),
    ("an ip address", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("a network endpoint", re.compile(r"https?://")),
    ("a git remote", re.compile(r"\bgit@[\w.-]+:|\bssh://")),
    ("an email address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    # Anything shaped like a secret, by the prefix its issuer stamps on it.
    ("a credential name", re.compile(r"sk-ant|OAUTH|[A-Z]+_API_KEY|AZURE_RESOURCE_NAME|AWS_|Bearer ")),
    *TOKEN_PATTERNS.items(),
    # The CLI surface inventory the init allowlist exists to drop, and the account state beside it.
    ("a CLI surface inventory", re.compile(r"slash_commands|analytics_disabled|memory_paths|messaging_socket_path")),
    ("an account's rate-limit state", re.compile(r"rate_limit_info|unifiedWindows|isUsingOverage")),
    # A session or message id the stand-in map did not reach.
    (
        "an unmasked uuid",
        re.compile(r"(?!00000000-0000-4000-8000-)\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"),
    ),
)
"""One pattern per class of thing a committed fixture must never carry, with the name it fails by."""


PLATFORM_TEMP = Path(tempfile.gettempdir())
"""Read at import, so a later change to ``tempfile.tempdir`` does not change what `masked_paths` masks."""

_NOT_HOST_PATHS = frozenset({"", "/", "/private", "/private/"})
"""What a temp root's parent can be that names no host: on Linux ``/tmp``'s parent is ``/``, whose
``/private`` form would mask every ``/private`` path that the gate must refuse."""


def masked_paths(*roots: str | Path) -> dict[str, str]:
    """Every host path and host name a stored line could carry, longest first so a prefix masks last."""
    platform_temp = (PLATFORM_TEMP, PLATFORM_TEMP.parent, PLATFORM_TEMP.resolve(), PLATFORM_TEMP.resolve().parent)
    found = {str(root) for root in (*roots, Path.home(), *platform_temp, *TEMP_ROOTS)}
    found |= {str(Path(root).resolve()) for root in roots}
    found |= {f"/private{root}" for root in found if not root.startswith("/private")}
    order = sorted(found, key=lambda root: (-len(root), root))
    masked = {root: STAND_IN_WORKSPACE for root in order if root not in _NOT_HOST_PATHS}
    host = platform.node()
    if len(host) >= _HOST_NAME_FLOOR:
        masked[host] = STAND_IN_HOST
        masked[host.split(".")[0]] = STAND_IN_HOST
    if sys.platform != "win32":
        masked[f"claude-{os.getuid()}"] = STAND_IN_UID
    return masked


def scrub_stream(source: Path, destination: Path, *, paths: Mapping[str, str], secrets: Sequence[str] = ()) -> Path:
    """Re-stamp ``source`` evenly, mask every host path and give each id a stable stand-in.

    Every `DROPPED_TYPES` line goes, and so does a stdout line that is not a JSON object (an SDK's
    console chatter, which names the host's loopback port); a ``system/init`` line is cut to
    `INIT_KEPT`. All of these are the recording host's or account's own state, and no decoder
    reads them.

    ``secrets`` is what the live session handed the child. No pattern can name an undelimited
    hex or base64 key, so the recorder passes the values of its own credential variables and the
    gate refuses a recording that quotes one back.

    Raises:
        LeakError: a scrubbed line, or a content block rejoined from its fragments, still matches
            a leak pattern or carries one of ``secrets``, or a block's fragments cannot be
            attributed to one thread.
    """
    __tracebackhide__ = True  # ``secrets`` is a local here, and --showlocals prints locals
    anonymise = _anonymiser(paths)
    stored = [item for item in _parse(source) if not _is_dropped(item)]
    stamps = _EpochLadder(stored)
    _mask_host_reads(stored, paths)
    for item in stored:
        if item.payload is not None:
            item.replace(_redact(_fixture_init(item.payload) if _is_init(item.payload) else item.payload, stamps))
    rejoined = _rejoin(stored, anonymise, stamps)
    pids: dict[int, int] = {}
    scrubbed = [_emit(item, ordinal, anonymise, pids) for ordinal, item in enumerate(stored)]
    _refuse_leaks([*scrubbed, *rejoined], secrets=secrets)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("".join(f"{text}\n" for text in scrubbed), encoding="utf-8")  # noqa: R02 reason: a recorded fixture is a test input, not a run-directory record docs/design/architecture.md#recording-scrub
    return destination


@dataclass
class _Stored:
    """One stored line: the record, the payload its ``line`` parses to, and whether it changed."""

    record: dict[str, Any]
    payload: dict[str, Any] | None
    edited: bool = False

    def replace(self, payload: dict[str, Any]) -> None:
        self.edited = self.edited or payload != self.payload
        self.payload = payload


_Run = list[tuple[_Stored, dict[str, Any]]]
_Key = tuple[str, str, int]
"""What names one content block: the session, the call that spawned its thread, and its index."""


def _parse(source: Path) -> list[_Stored]:
    records = [json.loads(text) for text in source.read_text(encoding="utf-8").splitlines() if text.strip()]
    return [_Stored(record=record, payload=_payload_of(record)) for record in records]


def _payload_of(record: dict[str, Any]) -> dict[str, Any] | None:
    """The JSON object ``line`` parses to, by the same test a decoder reads it with."""
    line = record.get("line")
    if not isinstance(line, str):
        return None
    try:
        payload = json.loads(line)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _is_dropped(item: _Stored) -> bool:
    payload = item.payload
    if payload is None:
        return item.record.get("src") == "stdout"
    return payload.get("type") in DROPPED_TYPES or _is_hook(payload)


def _is_hook(payload: Mapping[str, Any]) -> bool:
    subtype = payload.get("subtype")
    return payload.get("type") == "system" and isinstance(subtype, str) and subtype.startswith(DROPPED_SUBTYPE_PREFIX)


def _mask_host_reads(stored: list[_Stored], paths: Mapping[str, str]) -> None:
    """Replace the text of every Delegate read whose file lies outside every masked root."""
    roots = (STAND_IN_WORKSPACE, *(real for real, stand in paths.items() if stand == STAND_IN_WORKSPACE))
    outside: set[str] = set()
    for item in stored:
        payload = item.payload or {}
        args = payload.get("toolArgs")
        path = args.get("file_path") if payload.get("type") == "tool_call" and isinstance(args, dict) else None
        call = payload.get("toolId")
        if isinstance(path, str) and isinstance(call, str) and _is_outside(path, roots):
            outside.add(call)
        elif payload.get("type") == "tool_result" and call in outside:
            item.replace({**payload, "toolResult": _host_result(payload.get("toolResult"))})


def _is_outside(path: str, roots: Sequence[str]) -> bool:
    return path.startswith("/") and not any(path == root or path.startswith(f"{root}/") for root in roots)


def _host_result(result: Any) -> dict[str, Any]:
    """The stand-in text, with only the `HOST_RESULT_KEPT` keys the result carried."""
    found = result if isinstance(result, dict) else {}
    return {**{key: found[key] for key in HOST_RESULT_KEPT if key in found}, "content": HOST_FILE_TEXT}


def _is_init(payload: Mapping[str, Any]) -> bool:
    return payload.get("type") == "system" and payload.get("subtype") == "init"


def _fixture_init(payload: dict[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in payload.items() if key in INIT_KEPT}
    return {**kept, "tools": list(FIXTURE_TOOLS), "skills": list(FIXTURE_SKILLS)}


class _EpochLadder:
    """Where each epoch-millisecond stamp lands once the lines around it have been re-stamped.

    A line lands on the even ladder, `STAMP` plus its ordinal times `LINE_GAP_MS`. A stamp
    the CLI embedded lands BETWEEN the two lines it really arrived between, so its order against
    the runner's own ``t`` survives. That order is the whole content of a `CLI_EPOCH_MS` turn:
    the generation windows come from these stamps and the turn bracket comes from ``t``, and one
    stand-in for all of them — or a ladder of its own — puts a window outside the turn it
    belongs to and the four wall-clock buckets stop tiling.
    """

    def __init__(self, stored: list[_Stored]) -> None:
        lines = sorted(moment for moment in (_instant_of(item.record) for item in stored) if moment is not None)
        found: set[int] = set()
        found_s: set[int] = set()
        for item in stored:
            _collect_epochs(item.payload, found, found_s)
        self._placed = _place_between(lines, sorted(found))
        self._placed_s = _place_between(lines, sorted(found_s))

    def __call__(self, value: int) -> int:
        return self._placed.get(value, STAND_IN_EPOCH_MS)

    def seconds(self, value: int) -> int:
        """An epoch-SECONDS stamp, placed between the same lines as the millisecond it names but apart
        from the millisecond stamps, and read back in seconds."""
        return self._placed_s.get(value * 1000, STAND_IN_EPOCH_MS) // 1000  # noqa: R05 reason: an integer epoch-seconds field, which `common.seconds` would write as a float docs/design/architecture.md#recording-scrub


def _place_between(lines: list[datetime], values: list[int]) -> dict[int, int]:
    """Each stamp, spread evenly inside the gap between the two re-stamped lines it fell between.

    A stamp after the last line is pinned to it rather than run past it: the last line is the
    ``attempt_ended`` the bracket closes on, and nothing a decoder reads may sit outside it.
    """
    by_gap: dict[int, list[int]] = {}
    for value in values:
        by_gap.setdefault(bisect_right(lines, at_ms(EPOCH, value)), []).append(value)
    last = max(len(lines) - 1, 0)
    placed: dict[int, int] = {}
    for index, group in by_gap.items():
        ordinal = min(max(index - 1, 0), last)
        step = (LINE_GAP_MS if ordinal < last else 0) / (len(group) + 1)
        for offset, value in enumerate(group, start=1):
            placed[value] = STAND_IN_EPOCH_MS + int(ordinal * LINE_GAP_MS + step * offset)
    return placed


def _instant_of(record: dict[str, Any]) -> datetime | None:
    """The line's own ``t``, or ``None`` where it carries nothing a clock could read."""
    stamp = record.get("t")
    if not isinstance(stamp, str):
        return None
    try:
        return naive_utc(datetime.fromisoformat(stamp))
    except ValueError:
        return None


def _is_epoch_ms(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= _EPOCH_MS_FLOOR


def _is_epoch_s(key: str, value: Any) -> bool:
    return (
        key in _EPOCH_S_FIELDS
        and isinstance(value, int)
        and not isinstance(value, bool)
        and _EPOCH_S_FLOOR <= value < _EPOCH_MS_FLOOR
    )


def _collect_epochs(value: Any, found: set[int], found_s: set[int], key: str = "") -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            _collect_epochs(item, found, found_s, str(name))
    elif isinstance(value, list):
        for item in value:
            _collect_epochs(item, found, found_s)
    elif _is_epoch_ms(value):
        found.add(int(value))
    elif _is_epoch_s(key, value):
        found_s.add(int(value) * 1000)  # noqa: R05 reason: an integer epoch-seconds field, which `common.ms` would key as a float docs/design/architecture.md#recording-scrub


def _redact(value: Any, stamps: _EpochLadder) -> Any:
    if isinstance(value, dict):
        return {key: _redact_field(str(key), item, stamps) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, stamps) for item in value]
    return value


def _redact_field(key: str, value: Any, stamps: _EpochLadder) -> Any:
    if _SIGNATURE_FIELD.search(key) and isinstance(value, str) and len(value) >= _SIGNATURE_FLOOR:
        return STAND_IN_SIGNATURE
    if key == "timestamp" and isinstance(value, str):
        return STAND_IN_TIMESTAMP
    if _is_epoch_ms(value):
        return stamps(int(value))
    if _is_epoch_s(key, value):
        return stamps.seconds(int(value))
    return _redact(value, stamps)


def refuse_leaks_in(path: Path, *, secrets: Sequence[str] = ()) -> None:
    """Re-read a committed fixture the way a consumer does, and refuse it if anything survived.

    ``secrets`` masks the excerpt a refusal quotes, exactly as `scrub_stream`'s does. The
    read-time gate is the one a committed recording is refused BY, so it is the one whose
    message a terminal and a CI log see.

    Raises:
        LeakError: a line, or a content block rejoined from its fragments, still matches a
            leak pattern or carries one of ``secrets``.
    """
    __tracebackhide__ = True  # ``secrets`` is a local here, and --showlocals prints locals
    stored = _parse(path)
    joined = [text for run in _runs(stored) for _, text in _fragments_of(run)]
    _refuse_leaks([*path.read_text(encoding="utf-8").splitlines(), *joined], secrets=secrets)


def _fragments_of(run: _Run) -> list[tuple[str, str]]:
    """Each streamed field this block carries, as ``(field name, the text it joins to)``."""
    found: list[tuple[str, str]] = []
    for name in _STREAMED_FIELDS:
        pieces = [str(delta[name]) for _, delta in run if isinstance(delta.get(name), str)]
        if pieces:
            found.append((name, "".join(pieces)))
    return found


def _rejoin(stored: list[_Stored], anonymise: Callable[[str], str], stamps: _EpochLadder) -> list[str]:
    """Scrub each content block as the whole text it was streamed in pieces of, and hand it back."""
    joined: list[str] = []
    for run in _runs(stored):
        for name, original in _fragments_of(run):
            scrubbed = str(_redact_field(name, anonymise(original), stamps))
            joined.append(scrubbed)
            if scrubbed == original:
                continue
            fragments = [(item, delta) for item, delta in run if isinstance(delta.get(name), str)]
            for (item, delta), piece in zip(fragments, _shares(scrubbed, len(fragments)), strict=True):
                delta[name] = piece
                item.edited = True
    return joined


def _runs(stored: list[_Stored]) -> list[_Run]:
    """Every content block's own delta list, keyed by the thread that streamed it and by its index.

    A ``content_block_start`` opens a run and a ``content_block_stop`` ends it. The index alone is
    not the block: a sub-agent streams its own index 0 while the main thread streams one too, and
    a run keyed by index alone takes both threads' fragments. The joined text is then interleaved
    from two producers, so no host path in it is contiguous, no mask reaches it and no pattern
    matches it — the stream passes the gate and reassembles perfectly for whoever splits it back.

    Raises:
        LeakError: one thread opened an index it had not closed, which leaves every fragment after
            it unattributable. The scrub refuses the recording rather than join a guess.
    """
    runs: list[_Run] = []
    opened: dict[_Key, _Run] = {}
    for item in stored:
        event = _stream_event(item.payload)
        if event is None or item.payload is None or not isinstance(event.get("index"), int):
            continue
        key: _Key = (*_producer(item.payload), int(event["index"]))
        kind = event.get("type")
        if kind == "content_block_stop":
            opened.pop(key, None)
        elif kind in ("content_block_start", "content_block_delta"):
            if kind == "content_block_start" and key in opened:
                raise LeakError(f"a content block reopened {key} before it closed, so its fragments cannot be joined")
            if key not in opened:
                opened[key] = []
                runs.append(opened[key])
            delta = event.get("delta")
            if isinstance(delta, dict):
                opened[key].append((item, delta))
    return runs


def _producer(payload: Mapping[str, Any]) -> tuple[str, str]:
    """The thread a stream event came from: its session, and the tool call that spawned it if any."""
    return (str(payload.get("session_id")), str(payload.get("parent_tool_use_id")))


def _stream_event(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if payload is None or payload.get("type") != "stream_event":
        return None
    event = payload.get("event")
    return event if isinstance(event, dict) else None


def _shares(text: str, count: int) -> list[str]:
    """``text`` cut into ``count`` pieces, so a rewritten block keeps the stream's own shape."""
    size = max(1, -(-len(text) // count))
    pieces = [text[at : at + size] for at in range(0, len(text), size)]
    return [*pieces, *[""] * (count - len(pieces))][:count]


def _emit(item: _Stored, ordinal: int, anonymise: Callable[[str], str], pids: dict[int, int]) -> str:
    """One scrubbed line: re-stamped, its pid replaced, and the WHOLE record anonymised.

    A runner event carries no ``line``, but `AttemptEnded.error` can quote a path out of a
    stderr tail, so the scrub reads the serialised record rather than the harness line alone.
    """
    record = dict(item.record)
    record["t"] = at_ms(STAMP, ordinal * LINE_GAP_MS).isoformat()
    pid = record.get("pid")
    if isinstance(pid, int):
        record["pid"] = pids.setdefault(pid, STAND_IN_PID_BASE + len(pids))
    if item.edited and item.payload is not None:
        record["line"] = json.dumps(item.payload, separators=(",", ":"))
    return anonymise(json.dumps(record))


def _anonymiser(paths: Mapping[str, str]) -> Callable[[str], str]:
    """One idempotent text scrub, with an id stand-in map shared by every call it makes.

    Both id shapes are mapped here rather than per field: a session id reaches a stored line
    inside a composite value (``call_<id>|fc_<id>``) and inside free text as well as under its
    own key, and one map keeps every spelling of one id on one stand-in, which is what the
    call-to-result correlation a replay folds depends on.
    """
    ids: dict[str, str] = {}

    def stand_in(found: re.Match[str]) -> str:
        text = found.group()
        if _STAND_IN_UUID.fullmatch(text):
            return text
        return ids.setdefault(text, f"00000000-0000-4000-8000-{len(ids):012d}")

    def prefixed_stand_in(found: re.Match[str]) -> str:
        text = found.group()
        if _STAND_IN_ID.fullmatch(text):
            return text
        prefix, _, _ = text.partition("_")
        return ids.setdefault(text, f"{prefix}_{STAND_IN_ID_MARK}{len(ids):012d}")

    def anonymise(text: str) -> str:
        for real, replacement in paths.items():
            for spelling, stand in _spellings(real, replacement):
                text = text.replace(spelling, stand)
        text = _CALENDAR_DATE.sub(_stamp_date, text)
        return _PREFIXED_ID.sub(prefixed_stand_in, _UUID.sub(stand_in, text))

    return anonymise


def _stamp_date(found: re.Match[str]) -> str:
    """`STAMP`'s date, in the separator the found date was written with."""
    separator = found.group(1) or "-"
    return STAMP.strftime(f"%Y{separator}%m{separator}%d")


def _spellings(real: str, replacement: str) -> list[tuple[str, str]]:
    """The four ways a path reaches a stored line, longest spelling first.

    Claude Code names a project directory after the working directory with every ``/`` AND every
    ``_`` turned into ``-``, so neither the path nor the plain dashed form matches it. A CLI can also
    name a folder after the working directory with every ``/`` percent-encoded.
    """
    dashed = (real.replace("/", "-"), replacement.replace("/", "-"))
    flattened = (dashed[0].replace("_", "-"), dashed[1])
    encoded = (quote(real, safe=""), quote(replacement, safe=""))
    return sorted({(real, replacement), dashed, flattened, encoded}, key=lambda pair: len(pair[0]), reverse=True)


def _secret_mask(secrets: Sequence[str]) -> Callable[[str], str]:
    """Replace every credential value in the text a refusal is about to quote.

    Case-insensitively, for the reason the search itself is: a host reaches the gate lowercased
    by `urlparse` and quoted back by a CLI however the URL spelled it.
    """
    __tracebackhide__ = True
    patterns = [re.compile(re.escape(secret), re.IGNORECASE) for secret in secrets if len(secret) >= _SECRET_FLOOR]

    def mask(text: str) -> str:
        __tracebackhide__ = True
        for pattern in patterns:
            text = pattern.sub(SECRET_MARK, text)
        return text

    return mask


def _refuse_leaks(texts: Iterable[str], *, secrets: Sequence[str] = ()) -> None:
    """Refuse a leak pattern, or a secret in any case: a host is lowercased by `urlparse`, not by its quoter.

    A refusal may not publish what it refused. The excerpt that diagnoses the recording is
    masked first — a credential-name pattern matches the NAME and the 300 characters around it
    hold the value — and the frame is hidden from a pytest traceback, because it holds every
    value the session handed the child, and a run with ``--showlocals`` prints them.
    """
    __tracebackhide__ = True
    wanted = [secret.casefold() for secret in secrets if len(secret) >= _SECRET_FLOOR]
    masked = _secret_mask(secrets)
    for text in texts:
        for name, pattern in _LEAK:
            found = pattern.search(text)
            if found is not None:
                raise LeakError(
                    f"a scrubbed stream still carries {name}: {masked(found.group())!r} in {masked(text)[:300]!r}"
                )
        folded = text.casefold()
        for secret in wanted:
            if secret in folded:
                raise LeakError(
                    f"a scrubbed stream still carries a live credential's own value in {masked(text)[:300]!r}"
                )

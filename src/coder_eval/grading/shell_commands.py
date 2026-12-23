"""Split a recorded shell command string into the simple commands it runs.

Backs ``command_executed`` with ``match_on: simple_commands``: `simple_commands` returns the
argv, quotes resolved, of each simple command the shell would run, so a pattern can tell a
command from a mention of it in a heredoc body, a string or a comment. Leading wrappers
(``timeout``, ``sudo``, ``nohup``, ...) are stripped; assignments and ``env`` stay. ``$(...)``,
backticks, ``sh -c`` strings and heredocs fed to a shell are parsed as commands. Not a shell:
nothing is expanded or resolved. `simple_command_texts` is what the matcher reads: each simple
command as one string, or the reason the text is matched raw (PowerShell, ``cmd``, a text that
does not split).

Standard library only and pure. Linear in the length of the text: each nesting level re-scans
only its own substring, and nesting is capped at ``_MAX_DEPTH``.

Also owns shell identification for ``match_on: command_text`` (`looks_like_shell`,
`command_flag_index`). The splitter's own ``-c`` detector, `_script_index`, reads the options as
the shell does, before and after ``-c``, so ``bash -o pipefail -c '...'`` and
``bash -c -e '...'`` are unwrapped.

Rationale: docs/adr/0013-criteria-and-judges.md#match-on-simple-commands
"""

from __future__ import annotations

import logging
import re
import shlex
from functools import lru_cache


logger = logging.getLogger(__name__)


SUBST = "__SUBST__"
"""What a substitution becomes in the text of the command around it; a user's pattern sees it."""

NON_POSIX_SHELLS = frozenset({"pwsh", "powershell", "cmd"})
"""The programs whose command is not POSIX shell, so the caller matches its raw text."""

NOT_POSIX = "not POSIX shell"
"""The fallback reason for PowerShell or ``cmd`` text, or a call from a PowerShell tool."""

_UNPARSEABLE = "not splittable into simple commands"

_MAX_DEPTH = 6
_SEP_CHARS = ";&|()\n"
_PROTECTED = {ch: chr(0xE000 + k) for k, ch in enumerate(_SEP_CHARS + "<>")}
"""A private-use stand-in for each quoted or escaped operator or redirection character.

The scan swaps one in, so `shlex` cannot split on the character and it is not read as a
redirection; it is swapped back once the redirections are stripped."""

_MARK = "\ue0ff"
_OWN_MARKS = re.compile(f"[{''.join(_PROTECTED.values())}{_MARK}]")
"""The stand-ins and the heredoc mark, which must not come from the text: a text that holds one is
not split. Only these: agents do write other private-use code points (citation marks)."""

_PROTECT = str.maketrans(_PROTECTED)
_UNPROTECT = str.maketrans({v: k for k, v in _PROTECTED.items()})
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([A-Za-z0-9_.\-]+))")
_HEREDOC_MARK = re.compile(f"^{_MARK}(\\d+){_MARK}$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
_REDIRECT_OP = re.compile(r"^\d*(>>?|<<<|<>|<)$")
"""A redirection operator alone; its target is the next token."""

_REDIRECT_WITH_TARGET = re.compile(r"^\d*(>>?|<<<|<>|<)(?=.)")
_POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "mksh", "yash", "fish"})
_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "esac", "coproc", "function"}
)
_HEADER_KEYWORDS = frozenset({"for", "select", "case"})
_COMPOUND_STARTS = _HEADER_KEYWORDS | {"{", "while", "until", "if", "[["}
"""The words that open a compound command: after ``coproc NAME``, one makes ``NAME`` the coprocess's name."""

_SHELL_OPTIONS_WITH_ARGUMENT = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_PLAIN_WRAPPERS = frozenset({"nohup", "exec", "command", "builtin"})
_FLAG_WRAPPERS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "--user", "--group"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "time": frozenset({"-f", "-o"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-a", "-E", "-s", "--delimiter", "--max-args", "--max-procs"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
}
"""Each wrapper and its options that take a separate argument."""

_NON_POSIX_NAME = rf"(?:{'|'.join(sorted(NON_POSIX_SHELLS))})(?:\.exe)?"
_NON_POSIX_WORD = "|".join(
    (
        rf'"(?:[^"\n]{{0,260}}[\\/])?{_NON_POSIX_NAME}"',
        rf"'(?:[^'\n]{{0,260}}[\\/])?{_NON_POSIX_NAME}'",
        rf"(?:\S{{0,260}}[\\/])?{_NON_POSIX_NAME}",
    )
)
_NON_POSIX_PREFIX = re.compile(rf"\s*(?:{_NON_POSIX_WORD})(?:\s|$)", re.IGNORECASE)
"""A first word that is a PowerShell or ``cmd`` program: bare, with a path, or quoted with a path
that holds spaces (``"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command ...``)."""

_POWERSHELL_ENV = re.compile(r"\$env:\w")
"""PowerShell text without its wrapper, as Codex on Windows records it: a word of a simple command
that starts with an ``$env:NAME`` reference, or one anywhere in a text that does not split."""

_POWERSHELL_CMDLET = re.compile(r"[A-Z][a-z]+-[A-Z][A-Za-z]+")
"""A ``Verb-Noun`` cmdlet as a command's program: PowerShell text without its wrapper."""


class ShellSplitError(ValueError):
    """The text is not shell this module can split (an unterminated quote, ``$(`` or backtick)."""


def program_name(arg0: str) -> str:
    """``arg0``'s basename, lowercased and without ``.exe``; ``/`` and ``\\`` both separate."""
    base = re.split(r"[\\/]", arg0)[-1].lower()
    return base.removesuffix(".exe")


def simple_commands(text: str) -> list[list[str]]:
    """The argv of each simple command ``text`` runs, in no particular order.

    Raises `ShellSplitError` when the text cannot be split.
    """
    if _OWN_MARKS.search(text):
        raise ShellSplitError("holds a private-use code point the splitter uses as a mark")
    return _commands(text, 0)


@lru_cache(maxsize=1024)
def simple_command_texts(text: str) -> tuple[str, ...] | str:
    """Each simple command ``text`` runs, as its argv joined by single spaces, or why it is matched raw.

    The ``str`` is the reason: the text is PowerShell or ``cmd``, it does not split, or the
    splitter failed. Any exception of the splitter is such a reason, logged, and never raised.
    Memoized, because the live verdict asks again on every event.
    """
    if _NON_POSIX_PREFIX.match(text):
        return NOT_POSIX
    try:
        argvs = simple_commands(text)
    except ShellSplitError:
        return NOT_POSIX if _POWERSHELL_ENV.search(text) else _UNPARSEABLE
    except Exception as error:  # noqa: BLE001 — a splitter defect must not score the call 0.0 or disarm the live stop
        logger.warning("simple_commands failed on a %d-char command: %r", len(text), error)
        return f"splitter error {type(error).__name__}"
    if any(
        program_name(argv[0]) in NON_POSIX_SHELLS
        or _POWERSHELL_CMDLET.fullmatch(argv[0])
        or any(_POWERSHELL_ENV.match(word) for word in argv)
        for argv in argvs
    ):
        return NOT_POSIX
    return tuple(" ".join(argv) for argv in argvs)


def _commands(text: str, depth: int) -> list[list[str]]:
    if depth > _MAX_DEPTH:
        raise ShellSplitError("nested deeper than the limit")
    top, substitutions, heredocs = _scan(text)
    result: list[list[str]] = []
    for index, argv in enumerate(_split(top)):
        fed = [heredocs[int(m.group(1))] for t in argv if (m := _HEREDOC_MARK.match(t))]
        words = _strip_redirections([t for t in argv if not _HEREDOC_MARK.match(t)])
        argv = [t.translate(_UNPROTECT) for t in words]
        result.extend(_argv_commands(argv, fed, depth, joined=depth == 0 and index == 0))
    for sub in substitutions:
        result.extend(_commands(sub, depth + 1))
    return result


def _argv_commands(argv: list[str], fed: list[tuple[bool, str]], depth: int, *, joined: bool) -> list[list[str]]:
    """The commands one split-out argv runs: itself unwrapped, its scripts, ``find -exec`` actions and fed heredocs.

    ``joined``: the argv starts the recorded text, so a shell ``-c`` may be in the argv-joined form.
    """
    if depth > _MAX_DEPTH:
        raise ShellSplitError("nested deeper than the limit")
    argv, scripts, actions = _unwrap(argv, joined=joined)
    result: list[list[str]] = []
    feeds_a_script = _feeds_a_script(argv)
    for quoted, body in fed:
        if feeds_a_script:
            result.extend(_commands(body, depth + 1))
        elif not quoted:
            for sub in _body_substitutions(body):
                result.extend(_commands(sub, depth + 1))
    for script in scripts:
        result.extend(_commands(script, depth + 1))
    for action in actions:
        result.extend(_argv_commands(action, [], depth + 1, joined=False))
    if argv:
        result.append(argv)
    return result


def _feeds_a_script(argv: list[str]) -> bool:
    """True if ``argv``'s stdin is a script: its program, after assignments and ``env``, is a shell without ``-c``."""
    program = argv[_assignment_prefix_len(argv) :]
    return bool(program) and _is_posix_shell(program[0]) and _script_index(program) is None


def _scan(text: str) -> tuple[str, list[str], list[tuple[bool, str]]]:
    """Remove comments, lift substitutions out and cut heredoc bodies.

    Returns the remaining text, the substitution bodies, and ``(quoted, body)`` per heredoc.
    Each heredoc operator is replaced by a ``<mark>k<mark>`` word (``_MARK``), so the caller
    knows which command it feeds.
    """
    out: list[str] = []
    substitutions: list[str] = []
    heredocs: list[tuple[bool, str]] = []
    pending: list[tuple[int, bool, str]] = []  # (index, strip tabs, delimiter); bodies start after the newline
    i, n = 0, len(text)
    quote: str | None = None
    while i < n:
        c = text[i]
        if quote == "'":
            out.append(_PROTECTED.get(c, c))
            quote = None if c == "'" else quote
            i += 1
        elif c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            out.append(
                "" if nxt == "\n" else _PROTECTED[nxt] if quote is None and nxt in _PROTECTED else text[i : i + 2]
            )
            i += 2
        elif (c == "'" and quote is None) or c == '"':
            quote = None if quote == c else c
            out.append(c)
            i += 1
        elif (sub := _substitution_at(text, i, quote)) is not None:
            i, body, word = sub
            if body is not None:
                substitutions.append(body)
            out.append(word)
        elif quote is not None:
            out.append(_PROTECTED.get(c, c))
            i += 1
        elif (op := _unquoted_operator_at(text, i, heredocs, pending)) is not None:
            i, word = op
            out.append(word)
        elif c == "\n" and pending:
            out.append("\n")
            i = _read_heredoc_bodies(text, i + 1, pending, heredocs)
            pending = []
        else:
            out.append(c)
            i += 1
    if quote is not None:
        raise ShellSplitError("unterminated quote")
    return "".join(out), substitutions, heredocs


def _unquoted_operator_at(
    text: str, i: int, heredocs: list[tuple[bool, str]], pending: list[tuple[int, bool, str]]
) -> tuple[int, str] | None:
    """An unquoted two-character redirection, ``#`` comment or ``<<`` heredoc at ``text[i]``: (index after it, word).

    ``>&``, ``&>`` and ``>|`` become ``>``, and ``<&`` becomes ``<``, so the redirection and its
    target are stripped and its ``|`` or ``&`` does not split the command. A heredoc operator
    registers its body in ``heredocs`` and ``pending``; a comment's word is empty.
    """
    if text.startswith((">&", "&>", ">|"), i):
        return i + 2, ">"
    if text.startswith("<&", i):
        return i + 2, "<"
    if text[i] == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
        j = text.find("\n", i)
        return (len(text) if j < 0 else j), ""
    if text.startswith("<<", i) and not text.startswith("<<<", i) and (m := _HEREDOC.match(text, i)):
        quoted = m.group(2) is not None or m.group(3) is not None or m.group(4) == "\\"
        delimiter = next(g for g in (m.group(2), m.group(3), m.group(5)) if g is not None)
        pending.append((len(heredocs), m.group(1) == "-", delimiter))
        heredocs.append((quoted, ""))
        return m.end(), f" {_MARK}{len(heredocs) - 1}{_MARK} "
    return None


def _substitution_at(text: str, i: int, quote: str | None) -> tuple[int, str | None, str] | None:
    """A substitution starting at ``text[i]``: (index after it, body to parse or None, word for the outer command).

    Backticks and ``$(...)`` expand inside double quotes too; ``<(...)`` / ``>(...)`` only
    outside quotes. ``$((...))`` is arithmetic: one word, nothing to parse.
    """
    c = text[i]
    if c == "`":
        j = _closing_backtick(text, i + 1)
        return j + 1, text[i + 1 : j], SUBST
    if c == "$" and text.startswith("((", i + 1):
        j = _closing_paren(text, i + 1)
        return j + 1, None, text[i : j + 1].translate(_PROTECT)
    if (c == "$" or (c in "<>" and quote is None)) and text.startswith("(", i + 1):
        j = _closing_paren(text, i + 1)
        return j + 1, text[i + 2 : j], SUBST
    return None


def _read_heredoc_bodies(
    text: str, i: int, pending: list[tuple[int, bool, str]], heredocs: list[tuple[bool, str]]
) -> int:
    """Read the body of each pending heredoc from ``text[i]`` on, store it, and return the index after the last one."""
    n = len(text)
    for k, strip_tabs, delimiter in pending:
        body: list[str] = []
        while i < n:
            j = text.find("\n", i)
            line = text[i:] if j < 0 else text[i:j]
            i = n if j < 0 else j + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
            body.append(line)
        heredocs[k] = (heredocs[k][0], "\n".join(body))
    return i


def _closing_backtick(text: str, start: int) -> int:
    i = start
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    raise ShellSplitError("unterminated backtick")


def _closing_paren(text: str, open_idx: int) -> int:
    """Index of the ``)`` that closes the ``(`` at ``open_idx``, skipping quoted text."""
    depth = 0
    i = open_idx
    quote: str | None = None
    while i < len(text):
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 1
        elif c == "'" and quote is None:
            quote = "'"
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif quote is None and c == "(":
            depth += 1
        elif quote is None and c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ShellSplitError("unbalanced $(")


def _body_substitutions(body: str) -> list[str]:
    """The ``$(...)`` and backtick contents of an unquoted heredoc body: the only part the shell runs."""
    subs: list[str] = []
    i = 0
    try:
        while i < len(body):
            c = body[i]
            if c == "\\":
                i += 2
                continue
            if c == "`":
                j = _closing_backtick(body, i + 1)
                subs.append(body[i + 1 : j])
                i = j + 1
                continue
            if c == "$" and body.startswith("(", i + 1) and not body.startswith("((", i + 1):
                j = _closing_paren(body, i + 1)
                subs.append(body[i + 2 : j])
                i = j + 1
                continue
            i += 1
    except ShellSplitError:
        pass  # prose with a stray backtick or `$(`: keep what was found
    return subs


def _split(top: str) -> list[list[str]]:
    """Tokenize with shell quoting and cut the tokens into commands at the operators."""
    lexer = shlex.shlex(top, posix=True, punctuation_chars=_SEP_CHARS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError as e:
        raise ShellSplitError(str(e)) from e
    commands: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok and all(ch in _SEP_CHARS for ch in tok):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        commands.append(current)
    return commands


def _strip_redirections(argv: list[str]) -> list[str]:
    result: list[str] = []
    skip = False
    for tok in argv:
        if skip:
            skip = False
        elif _REDIRECT_OP.fullmatch(tok):
            skip = True
        elif not _REDIRECT_WITH_TARGET.match(tok):
            result.append(tok)
    return result


def _is_posix_shell(arg0: str) -> bool:
    return program_name(arg0) in _POSIX_SHELLS


def looks_like_shell(arg0: str) -> bool:
    """True if ``arg0``'s basename ends in ``sh``: the open shell test of ``match_on: command_text``.

    Open, not the `_POSIX_SHELLS` allowlist: ``command_text`` keeps the raw text as a haystack, so
    a false shell costs no recall. The splitter uses the allowlist, because it replaces a shell's
    argv by its script, and a false shell (``ssh``, ``./publish``) would lose its own command.
    """
    return arg0.rsplit("/", 1)[-1].endswith("sh")


def _is_c_cluster(tok: str) -> bool:
    return len(tok) >= 2 and tok[0] == "-" and tok[1] != "-" and tok[1:].isalpha() and "c" in tok[1:]


def command_flag_index(argv: list[str]) -> int | None:
    """Index of a shell's ``-c`` option cluster in ``argv`` (``-c``, ``-lc``, ``-ic``), or None.

    Options before it are skipped; the first positional word ends the search. ``--long``
    and ``-o=val`` forms are not a ``-c`` cluster.
    """
    for i, tok in enumerate(argv[1:], 1):
        if _is_c_cluster(tok):
            return i
        if not tok.startswith("-"):
            return None
    return None


def _script_index(argv: list[str]) -> int | None:
    """Index of the script word of a shell's ``-c`` in ``argv``, ``len(argv)`` if it has none; None without ``-c``.

    The options are read as the shell reads them, before and after the ``-c`` cluster: the script
    is the first word that is not an option. ``-o``/``+o``/``-O``/``+O``, a short cluster that ends
    in one (``-eo pipefail``, ``-co pipefail``), ``--rcfile`` and ``--init-file`` take the next
    word, and ``--`` ends the options.
    """
    i, has_c = 1, False
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return i + 1 if has_c else None
        if len(tok) < 2 or not tok.startswith(("-", "+")):
            return i if has_c else None
        has_c = has_c or _is_c_cluster(tok)
        takes_argument = tok in _SHELL_OPTIONS_WITH_ARGUMENT or (tok[1:].isalpha() and tok[-1] in "oO")
        i += 2 if takes_argument else 1
    return len(argv) if has_c else None


def _skip_options(argv: list[str], start: int, with_argument: frozenset[str]) -> int:
    """Index of the first non-option word from ``start`` on; an option in ``with_argument`` takes the next word."""
    i = start
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        i += 2 if argv[i] in with_argument else 1
    return i


def _unwrap(argv: list[str], *, joined: bool) -> tuple[list[str], list[str], list[list[str]]]:
    """Strip keywords and wrappers. Returns (argv, scripts to parse, ``find -exec`` actions).

    With ``joined``, every word after a leading shell's ``-c`` is the script: Codex rollout
    recovery records argv joined without re-quoting (``bash -lc uip flow debug``). Anywhere
    else only the next word is the script, as in the shell (``sh -c 'cmd "$1"' _ {}``).
    """
    scripts: list[str] = []
    extra: list[list[str]] = []
    i = 0  # walk an index and slice once: re-slicing per wrapper is quadratic in the wrapper run
    while i < len(argv):
        name = program_name(argv[i])
        if argv[i] in _KEYWORDS or name in _PLAIN_WRAPPERS:
            i += _keyword_width(argv, i)
        elif argv[i] in _HEADER_KEYWORDS:
            return [], scripts, extra  # `for x in a b` lists words, it runs nothing
        elif name in _FLAG_WRAPPERS:
            i = _skip_options(argv, i + 1, _FLAG_WRAPPERS[name])
            if name == "timeout":
                i += 1
        elif name == "eval":
            scripts.append(" ".join(argv[i + 1 :]))
            return [], scripts, extra
        elif _is_posix_shell(argv[i]) and (k := _script_index(argv[i:])) is not None:
            rest = argv[i + k :] if joined else argv[i + k : i + k + 1]
            if rest:
                scripts.append(" ".join(rest))
            return [], scripts, extra
        else:
            break
    argv = argv[i:]
    prefix = _assignment_prefix_len(argv)
    program = argv[prefix:]
    if split := _env_split_strings(argv[:prefix]):
        scripts.append(" ".join([*split, *map(shlex.quote, program)]))
    if program and _is_posix_shell(program[0]) and (k := _script_index(program)) is not None:
        scripts.extend(program[k : k + 1])
        argv = [*argv[: prefix + k], SUBST]
    elif program and program_name(program[0]) == "find":
        kept, extra = _split_find_exec(program)
        argv = argv[:prefix] + kept
    return argv, scripts, extra


def _keyword_width(argv: list[str], i: int) -> int:
    """How many words the keyword or wrapper at ``argv[i]`` takes: ``function NAME`` and ``coproc NAME``
    before a compound command (``{``, ``while``, ``if``, ``for``, ``[[``, ...) take two.

    Bash runs no command named ``NAME`` there. A ``coproc`` before a simple command runs that
    command, and one before ``( ... )`` keeps ``NAME`` as a command (the safe side for a guard).
    """
    names_a_body = argv[i] == "function" or (
        argv[i] == "coproc" and i + 2 < len(argv) and argv[i + 2] in _COMPOUND_STARTS
    )
    return 2 if names_a_body else 1


def _env_split_strings(words: list[str]) -> list[str]:
    """The arguments of ``env -S``/``--split-string`` in ``words``: env splits each, then appends the words after it."""
    strings: list[str] = []
    for k, word in enumerate(words):
        if word in ("-S", "--split-string") and k + 1 < len(words):
            strings.append(words[k + 1])
        elif word.startswith("--split-string="):
            strings.append(word.partition("=")[2])
        elif word.startswith("-S") and len(word) > 2:
            strings.append(word[2:])
    return strings


def _assignment_prefix_len(argv: list[str]) -> int:
    """How many leading words are assignments or ``env`` with its options and assignments."""
    i = 0
    while i < len(argv):
        if _ASSIGNMENT.match(argv[i]):
            i += 1
        elif program_name(argv[i]) == "env":
            i += 1
            while i < len(argv) and (argv[i].startswith("-") or _ASSIGNMENT.match(argv[i])):
                i += 2 if argv[i] in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string") else 1
        else:
            break
    return i


def _split_find_exec(argv: list[str]) -> tuple[list[str], list[list[str]]]:
    """``find`` without its ``-exec CMD ;`` actions, and each ``CMD`` as a command of its own."""
    kept: list[str] = []
    commands: list[list[str]] = []
    i = 0
    while i < len(argv):
        if argv[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            j = i + 1
            while j < len(argv) and argv[j] not in (";", "+"):
                j += 1
            commands.append(argv[i + 1 : j])
            i = j + 1
        else:
            kept.append(argv[i])
            i += 1
    return kept, commands

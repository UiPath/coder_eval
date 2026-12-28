"""The redactor: which values and shapes it removes, and the formatter that applies it to a log.

Every sample is built at runtime, so no secret-shaped literal is committed.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.cli.stream import StreamRenderer
from coder_eval.kernel.errors import cut_tail
from coder_eval.pipeline.legacy.run import migrate_run
from coder_eval.pipeline.redact import (
    CREDENTIAL_PATHS_SHOWN,
    MIN_SECRET_CHARS,
    REDACTED,
    TOKEN_PATTERNS,
    InlineCredentialError,
    RedactingFormatter,
    Redactor,
    refuse_inline_credentials,
)
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.plan import SkippedTask
from coder_eval.schema.records.stream import HarnessLine
from tests import factories
from tests.unit.pipeline.conftest import KEY_A, plan_for
from tools.workspace import EXTENSION_TREES


REPO = Path(__file__).resolve().parents[3]
SHIPPED = (REPO / "src" / "coder_eval", *(REPO / tree for tree in EXTENSION_TREES))


SAMPLES: dict[str, tuple[str, ...]] = {
    "an anthropic key": ("sk-ant-" + "a" * 30,),
    "an openai key": ("sk-" + "B" * 40,),
    "a vendor token": (
        *(f"gh{kind}_" + "c" * 30 for kind in "pousr"),
        "ghs_" + "12345_" * 6,
        *(f"xox{kind}-" + "1" * 20 for kind in "bapers"),
    ),
    "a cloud key": ("AKIA" + "D" * 16, "AIza" + "e" * 35),
    "a json web token": ("eyJ" + "f" * 12 + "." + "g" * 12,),
    "a private key": ("-----BEGIN RSA PRIVATE KEY-----\nMIIE" + "h" * 20 + "\n-----END RSA PRIVATE KEY-----",),
    "a url password": ("https://u:pw12345678@host",),
}
"""At least one synthetic sample per token shape, by the shape's name."""

NON_ASCII_SECRET = "Zürich" + '"' + "Pa55word"
"""A value with a non-ASCII letter and a quote, so each JSON writer escapes it its own way."""

REDACTED_FORM = {"a url password": f"https://{REDACTED}@host"}
"""What a sample becomes where the shape keeps part of it; every other sample becomes `REDACTED`."""


def test_every_shape_has_a_sample() -> None:
    assert set(SAMPLES) == set(TOKEN_PATTERNS)


@pytest.mark.parametrize(
    ("shape", "sample"), [(shape, sample) for shape, samples in SAMPLES.items() for sample in samples]
)
def test_each_token_shape_is_redacted_with_no_environ(shape: str, sample: str) -> None:
    assert Redactor().redact(f"before {sample} after") == f"before {REDACTED_FORM.get(shape, REDACTED)} after"


@pytest.mark.parametrize(
    "name",
    [
        "highs_and_lows_for_each_month",
        "weighs_the_result_of_each_task",
        "ghs_and_lows_for_each_month",
        "highs_2024_monthly_temperature_by_city",
        "highs_2024_01_monthly_temperature_by_city",
        "weighs_10_samples_of_each_result",
        "ghs_2024_monthly_temperature_by_city",
        "xoxo-hugs-and-kisses",
        "xoxb-your-bot-token-here",
    ],
)
def test_a_name_of_words_is_not_a_vendor_token(name: str) -> None:
    assert Redactor().redact(f"def {name}():") == f"def {name}():"


@pytest.mark.parametrize("before", ["", " ", "token", "\x1b[0m"])
@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + "c" * 36,
        "ghs_" + "a" * 20 + "_" + "b" * 40,
        "ghs_12345_eyJ" + "f" * 30 + "." + "g-_" * 12 + "." + "h-_" * 12,
    ],
    ids=["plain", "late-underscore", "app-id-and-jwt"],
)
def test_a_vendor_token_is_redacted_to_its_end(before: str, token: str) -> None:
    assert Redactor().redact(f"{before}{token} after") == f"{before}{REDACTED} after"


@pytest.mark.parametrize("last", ["1", "D"])
@pytest.mark.parametrize("start", ["ghs_abc_", "ghs_12345_"])
def test_a_vendor_token_with_an_early_underscore_is_redacted_at_a_word_edge(start: str, last: str) -> None:
    token = start + "d" * 30 + last
    assert Redactor().redact(f'"{token}"') == f'"{REDACTED}"'
    assert Redactor().redact(f"hi{token}") == f"hi{token}"


class TestTheUrlPassword:
    def test_the_user_and_password_go_and_the_host_stays(self) -> None:
        assert Redactor().redact("https://u:pw12345678@h/r") == f"https://{REDACTED}@h/r"

    @pytest.mark.parametrize("url", ["https://user@host/x", "https://host:8080/x", "git@github.com:org/repo.git"])
    def test_a_url_with_no_password_is_unchanged(self, url: str) -> None:
        assert Redactor().redact(url) == url


@pytest.mark.parametrize(
    "result",
    [
        CommandResult(command="curl http://localhost:8080", stderr="git@github.com: denied"),
        CommandResult(command="x", stdout="-----BEGIN RSA PRIVATE KEY-----\nMIIEab+/cd\nzz", stderr="after"),
        CommandResult(command="git clone https://u:pw12345678@h/r", stderr="fatal: https://u:pw12345678@h/r"),
    ],
    ids=["a-url-and-an-at-in-two-fields", "an-unterminated-private-key", "a-url-password"],
)
def test_a_redacted_record_still_parses_with_every_field(result: CommandResult) -> None:
    """A shape never runs past the closing quote of the JSON string it starts in."""
    parsed = json.loads(Redactor().redact(result.model_dump_json()))
    assert set(parsed) == set(CommandResult.model_fields)
    assert parsed["exit_code"] is None


def test_an_encrypted_private_key_whose_end_line_was_cut_off_redacts_its_headers_and_body() -> None:
    cut = "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B\n\nMIIEow" + "h" * 64
    assert Redactor().redact(f"log: {cut}") == f"log: {REDACTED}"


def test_a_tail_cut_inside_a_private_key_leaves_no_body_line() -> None:
    """A tail starts at a separator, and a newline inside the key is one: the header is gone."""
    body = "".join(f"{'Q' * 63}{index}\n" for index in range(20))
    key = f"-----BEGIN RSA PRIVATE KEY-----\n{body}-----END RSA PRIVATE KEY-----"
    kept = cut_tail(f"{'x ' * 300}{key}\ndone", 700)
    assert "BEGIN" not in kept
    assert "Q" * 63 not in Redactor().redact(kept)


def test_a_large_body_with_no_end_line_is_redacted_in_linear_time() -> None:
    """The headless-body walk starts only at an END line, so a big base64 log costs one pass."""
    blob = ("A" * 64 + "\n") * 20_000
    assert Redactor().redact(blob) == blob
    ended = Redactor().redact(f"keep {blob}-----END RSA PRIVATE KEY-----")
    assert ended.startswith("keep ")
    assert ended.endswith(REDACTED)


def test_a_private_key_whose_end_line_was_cut_off_redacts_the_body() -> None:
    """A cap can cut the END line off; the header alone still redacts what follows it."""
    cut = "log: -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA" + "h" * 64
    assert Redactor().redact(cut) == f"log: {REDACTED}"


def test_the_value_source_keeps_only_long_credential_values() -> None:
    environ = {
        "ANTHROPIC_API_KEY": "k" * MIN_SECRET_CHARS,
        "MY_SERVICE_TOKEN": "t" * 12,
        "AWS_REGION": "us-east-1",
        "SHORT_KEY": "k" * (MIN_SECRET_CHARS - 1),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    assert Redactor.from_environ(environ).values == {"k" * MIN_SECRET_CHARS, "t" * 12}


def test_a_value_is_redacted_where_it_appears() -> None:
    secret = "plain-" + "v" * 10
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": secret})
    assert redactor.redact(f"token={secret};") == f"token={REDACTED};"


def test_the_json_escaped_form_of_a_value_is_matched() -> None:
    secret = 'quo"te\\slash' + "w" * 4
    redactor = Redactor.from_environ({"CUSTOM_SECRET": secret})
    line = json.dumps({"message": f"the key is {secret}"})
    redacted = redactor.redact(line)
    assert secret not in json.loads(redacted)["message"]
    assert json.loads(redacted)["message"] == f"the key is {REDACTED}"


def test_the_longest_value_wins_over_a_prefix() -> None:
    short, long = "p" * 10, "p" * 10 + "q" * 10
    redactor = Redactor.from_environ({"A_KEY": short, "B_KEY": long})
    assert redactor.redact(long) == REDACTED


def test_a_text_with_no_secret_is_unchanged() -> None:
    text = '{"event": "attempt_ended", "outcome": "COMPLETED"}'
    assert Redactor.from_environ({"PATH": "/bin"}).redact(text) == text


def test_the_formatter_redacts_the_arguments_and_the_traceback_and_keeps_the_record() -> None:
    secret = "r" * 16
    formatter = RedactingFormatter(Redactor.from_environ({"CUSTOM_TOKEN": secret}), "%(message)s")
    try:
        raise ValueError(f"bad key {secret}")
    except ValueError:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "using %s", (secret,), sys.exc_info())
    text = formatter.format(record)
    assert secret not in text
    assert text.count(REDACTED) == 2
    assert (record.msg, record.args) == ("using %s", (secret,))


def test_an_all_digit_value_is_not_redacted_so_a_json_number_survives() -> None:
    redactor = Redactor.from_environ({"ACCOUNT_KEY": "1234567890"})
    assert redactor.values == frozenset()


def test_a_value_inside_a_longer_word_is_left_alone() -> None:
    secret = "abcdefgh" + "12"
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": secret})
    assert redactor.redact(f"x{secret}y and {secret}.") == f"x{secret}y and {REDACTED}."


def test_a_value_after_a_json_escape_is_redacted_and_the_line_still_parses() -> None:
    secret = "n" + "z" * 12
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": secret})
    line = json.dumps({"text": f"a\n{secret}\\{secret}"})
    parsed = json.loads(redactor.redact(line))
    assert parsed["text"] == f"a\n{REDACTED}\\{secret}"


def test_the_double_escaped_form_of_a_value_is_matched() -> None:
    secret = 'quo"te' + "w" * 6
    redactor = Redactor.from_environ({"CUSTOM_SECRET": secret})
    line = json.dumps({"line": json.dumps({"text": secret})})
    assert secret not in json.loads(json.loads(redactor.redact(line))["line"])["text"]


@pytest.mark.parametrize(("inner_ascii", "outer_ascii"), [(False, True), (False, False)])
def test_a_non_ascii_value_that_needs_an_escape_is_matched_however_the_json_keeps_unicode(
    inner_ascii: bool, outer_ascii: bool
) -> None:
    redactor = Redactor.from_environ({"DB_PASSWORD": NON_ASCII_SECRET})
    once = json.dumps({"text": NON_ASCII_SECRET}, ensure_ascii=inner_ascii)
    twice = json.dumps({"line": once}, ensure_ascii=outer_ascii)
    assert json.loads(redactor.redact(once))["text"] == REDACTED
    assert json.loads(json.loads(redactor.redact(twice))["line"])["text"] == REDACTED


def test_a_stream_line_that_holds_a_non_ascii_value_is_redacted_on_disk(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "run", redactor=Redactor.from_environ({"DB_PASSWORD": NON_ASCII_SECRET}))
    store.write_plan(plan_for(KEY_A))
    said = json.dumps({"content": f"connected with {NON_ASCII_SECRET}"}, ensure_ascii=False)
    for line in (f"password is {NON_ASCII_SECRET}", said):
        store.append_stream_line(
            KEY_A, HarnessLine(t=datetime(2026, 1, 1, tzinfo=UTC), turn=1, attempt=1, src="stdout", line=line)
        )
    assert "Zürich" not in store.stream_path(KEY_A).read_text(encoding="utf-8")


@pytest.mark.parametrize("prefix", ["sk-proj-", "sk-svcacct-"])
def test_the_scoped_openai_keys_are_redacted(prefix: str) -> None:
    assert Redactor().redact(f"key {prefix}{'m' * 40}") == f"key {REDACTED}"


def test_a_token_after_a_json_newline_escape_is_redacted() -> None:
    line = json.dumps({"text": "ls\n" + "AKIA" + "D" * 16})
    assert json.loads(Redactor().redact(line))["text"] == f"ls\n{REDACTED}"


def test_a_lone_private_key_header_is_redacted_without_scanning_the_whole_text() -> None:
    text = "-----BEGIN RSA PRIVATE KEY-----" + "x" * 200_000
    assert Redactor().redact(text).startswith(REDACTED)


def test_a_yaml_transcript_that_starts_a_value_with_a_secret_still_loads() -> None:
    secret = "yaml-" + "y" * 12
    text = yaml.safe_dump({"judge_prompt": f"{secret} and more", "reply": secret})
    loaded = yaml.safe_load(Redactor.from_environ({"CUSTOM_TOKEN": secret}).redact(text))
    assert loaded == {"judge_prompt": f"{REDACTED} and more", "reply": REDACTED}


@pytest.mark.parametrize(
    "writer",
    [RunStore.__init__, StreamRenderer.__init__, migrate_run],
    ids=["RunStore", "StreamRenderer", "migrate_run"],
)
def test_no_writer_has_a_default_redactor(writer: Callable[..., Any]) -> None:
    parameter = inspect.signature(writer).parameters["redactor"]
    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def _empty_redactors(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Redactor"
        and not node.args
        and not node.keywords
    ]


def test_no_shipped_module_builds_a_redactor_without_values() -> None:
    """A writer gets the values its caller holds; ``Redactor()`` is for a store that only reads,
    which no shipped module builds.
    """
    found = [
        f"{path.relative_to(REPO)}:{line}"
        for root in SHIPPED
        for path in sorted(root.rglob("*.py"))
        for line in _empty_redactors(path)
    ]
    assert not found, f"these build a Redactor with no values: {found}"


INLINE = "sk-ant-" + "i" * 30


class TestRefuseInlineCredentials:
    def test_a_clean_plan_passes(self) -> None:
        refuse_inline_credentials(factories.plan(), Redactor())

    def test_each_path_is_named_and_the_value_never_is(self) -> None:
        plan = factories.plan(
            skipped=[SkippedTask(path="a.yaml", reason="fine"), SkippedTask(path="b.yaml", reason=f"key {INLINE}")],
            tasks=[factories.task_plan(load_error=f"it held {INLINE}")],
        )
        with pytest.raises(InlineCredentialError) as raised:
            refuse_inline_credentials(plan, Redactor())
        message = str(raised.value)
        assert "$.tasks[0].load_error" in message
        assert "$.skipped[1].reason" in message
        assert "$.skipped[0]" not in message
        assert INLINE not in message
        assert "env_params, env_passthrough or build.secrets" in message
        assert "unset or rename that variable" in message

    def test_a_shell_value_is_refused_too(self) -> None:
        value = "plain-" + "v" * 12
        plan = factories.plan(skipped=[SkippedTask(path="a.yaml", reason=value)])
        with pytest.raises(InlineCredentialError, match=r"\$\.skipped\[0\]\.reason"):
            refuse_inline_credentials(plan, Redactor.from_environ({"CUSTOM_TOKEN": value}))

    def test_a_mapping_key_that_holds_a_credential_is_refused_without_naming_it(self) -> None:
        plan = factories.plan(tasks=[factories.task_plan(authored={INLINE: "x"})])
        with pytest.raises(InlineCredentialError) as raised:
            refuse_inline_credentials(plan, Redactor())
        assert "(a key)" in str(raised.value)
        assert INLINE not in str(raised.value)

    def test_more_than_five_paths_end_in_an_ellipsis(self) -> None:
        skipped = [SkippedTask(path=f"{index}.yaml", reason=INLINE) for index in range(CREDENTIAL_PATHS_SHOWN + 1)]
        with pytest.raises(InlineCredentialError) as raised:
            refuse_inline_credentials(factories.plan(skipped=skipped), Redactor())
        assert f"$.skipped[{CREDENTIAL_PATHS_SHOWN - 1}].reason …. " in str(raised.value)
        assert f"$.skipped[{CREDENTIAL_PATHS_SHOWN}]" not in str(raised.value)


EDGE_PREFIXES = ("", " ", "a", "Z", "1", "\\", "\\n", "\\t", "\\r", "\\\\n", "x\\n", '"', "\n", "-", "_", "é")
EDGE_SUFFIXES = ("", " ", "a", "1", "_", "-", '"', "é")


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _starts_at_edge(prefix: str, *, backslash: bool) -> bool:
    """The edge rule in plain words: nothing before, or no letter or digit (nor, for a value that
    starts with a JSON escape letter, a backslash) before, or a JSON ``\\n``, ``\\r`` or ``\\t``
    escape before."""
    if not prefix or (prefix[-2:-1] == "\\" and prefix[-1] in "nrt"):
        return True
    return not (_ascii_alnum(prefix[-1]) or (backslash and prefix[-1] == "\\"))


@pytest.mark.parametrize("value", ["s3cretVALUE99", "nightlyKEY99"])
@pytest.mark.parametrize("suffix", EDGE_SUFFIXES)
@pytest.mark.parametrize("prefix", EDGE_PREFIXES)
def test_a_value_is_redacted_exactly_at_a_word_edge(prefix: str, suffix: str, value: str) -> None:
    redacted = _starts_at_edge(prefix, backslash=value[0] in 'bfnrtu"/\\') and not (suffix and _ascii_alnum(suffix[0]))
    expected = prefix + (REDACTED if redacted else value) + suffix
    assert Redactor(frozenset({value})).redact(prefix + value + suffix) == expected


@pytest.mark.parametrize(
    "token", ["sk-" + "a" * 40, "sk-proj-" + "b" * 40, "AKIA" + "C" * 16, "ASIA" + "D" * 16, "AIza" + "e" * 35]
)
@pytest.mark.parametrize("prefix", EDGE_PREFIXES)
def test_an_openai_and_a_cloud_key_start_only_at_a_word_edge(prefix: str, token: str) -> None:
    expected = prefix + (REDACTED if _starts_at_edge(prefix, backslash=False) else token)
    assert Redactor().redact(prefix + token) == expected


AFTER_A_SEPARATOR = "sinkcanary0run"


def test_a_value_after_a_windows_path_separator_is_redacted() -> None:
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": AFTER_A_SEPARATOR})
    assert redactor.redact(rf"C:\x\{AFTER_A_SEPARATOR}") == rf"C:\x\{REDACTED}"


def test_a_value_after_a_json_windows_path_separator_is_redacted_and_the_line_still_parses() -> None:
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": AFTER_A_SEPARATOR})
    line = redactor.redact(json.dumps({"p": rf"C:\x\{AFTER_A_SEPARATOR}"}))
    assert json.loads(line) == {"p": rf"C:\x\{REDACTED}"}


def test_a_value_that_starts_with_a_json_escape_letter_after_a_backslash_is_kept() -> None:
    """The residual (backlog): ``\\n`` may be a JSON escape, so redacting there could tear it."""
    redactor = Redactor.from_environ({"CUSTOM_TOKEN": "nightlyKEY99"})
    assert redactor.redact("C:\\nightlyKEY99") == "C:\\nightlyKEY99"


def test_a_long_value_is_redacted() -> None:
    value = "v" * 4999 + "1"
    redactor = Redactor(frozenset({value}))
    assert redactor.redact(value) == REDACTED
    assert redactor.redact(f"the key is {value}.") == f"the key is {REDACTED}."

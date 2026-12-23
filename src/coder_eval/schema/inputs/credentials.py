"""Which environment variables a task must never be able to expand into anything it authors.

Two rules, because neither subsumes the other: the names `Settings` declares a credential (and
their aliases), and the `*_KEY` / `*_TOKEN` / `*_SECRET` / `*_PASSWORD` shape a host variable this
project has never heard of takes.

It lives beside `env_expand` rather than in `resolve/` because both layers that expand a
task-authored string need it. `resolve` expands every path a YAML names; `env` expands an
``extra_mounts`` entry and a ``--build-arg`` value, and its `EnvSpec.environ` is the *full* host
mapping — it has to be, or `docker run --env NAME` would forward nothing. Leaving the predicate a
layer above would have meant `env` expanding secrets into a mount path and into an image layer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from coder_eval.schema.settings import CREDENTIAL_FIELDS, Settings, environment_names


WITHHELD = "(the expanded path is withheld deliberately: it may hold a credential)"
"""Said the same way at every sink that had to stop naming an expanded value."""

_CREDENTIAL_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
"""What a host variable this project has never heard of is named when it holds a credential."""


def credential_names() -> frozenset[str]:
    """Every environment name ``Settings`` declares a credential, and every ``AliasChoices`` name.

    Read off `CREDENTIAL_FIELDS` rather than retyped: a field marked
    ``json_schema_extra=CREDENTIAL`` is covered here the moment it is marked.
    :func:`coder_eval.schema.settings.environment_names` is what turns one field into the names
    the environment can feed it under.
    """
    return frozenset(
        env_name for name in CREDENTIAL_FIELDS for env_name in environment_names(name, Settings.model_fields[name])
    )


def is_credential_name(name: str) -> bool:
    """Whether resolution must never see this variable. The one predicate both callers read."""
    upper = name.upper()
    return upper in credential_names() or upper.endswith(_CREDENTIAL_SUFFIXES)


def credential_free_environ(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` without the variables a task has no business expanding into a path.

    Two rules, because neither subsumes the other: the names ``Settings`` declares (and their
    aliases), and the ``*_KEY``/``*_TOKEN``/``*_SECRET``/``*_PASSWORD`` shape a host variable this
    project has never heard of takes. Matching is case-insensitive; POSIX names are
    case-sensitive, so folding is what keeps a lower-case spelling from slipping past.
    """
    return {name: value for name, value in environ.items() if not is_credential_name(name)}


def withheld_hint(names: Sequence[str]) -> str:
    """The clause that tells an author a name was dropped on purpose, not simply never set.

    Resolution reads :func:`credential_free_environ`, so a credential-named variable reaches it
    as undefined and looks exactly like a typo. Empty when none of ``names`` is one.
    """
    withheld = [name for name in names if is_credential_name(name)]
    if not withheld:
        return ""
    spelled = ", ".join(f"${name}" for name in withheld)
    verb = "is" if len(withheld) == 1 else "are"
    return (
        f" {spelled} {verb} withheld from task resolution deliberately: coder-eval drops a "
        + "credential-named variable before any path is expanded, so a task cannot expand a "
        + "secret into a path, a message or a log."
    )

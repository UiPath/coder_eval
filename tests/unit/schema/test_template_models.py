"""The template sources: the discriminator, the mount-point rule and the include patterns."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from coder_eval.schema.inputs.templates import (
    RepoSource,
    StarterFile,
    StarterFilesSource,
    TemplateDirSource,
    TemplateSource,
)


ADAPTER = TypeAdapter(TemplateSource)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"type": "template_dir", "path": "t"}, TemplateDirSource),
        ({"type": "starter_files", "files": [{"path": "a.py", "content": "x"}]}, StarterFilesSource),
        ({"type": "repo", "url": "https://example.test/r.git"}, RepoSource),
    ],
    ids=["dir", "starter", "repo"],
)
def test_the_discriminator_picks_the_source(payload: dict[str, object], expected: type) -> None:
    assert isinstance(ADAPTER.validate_python(payload), expected)


def test_an_unknown_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"type": "tarball", "path": "t"})


def test_a_missing_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"path": "t"})


def test_an_unknown_key_is_rejected() -> None:
    with pytest.raises(ValidationError, match="pth"):
        ADAPTER.validate_python({"type": "template_dir", "path": "t", "pth": "u"})


def test_the_mount_point_defaults_to_the_sandbox_root() -> None:
    assert TemplateDirSource(path="t").mount_point == "."


@pytest.mark.parametrize("mount_point", ["", "/abs", "\\abs", "a/../../b", ".."])
def test_a_mount_point_that_leaves_the_sandbox_is_rejected(mount_point: str) -> None:
    with pytest.raises(ValidationError, match="mount_point"):
        TemplateDirSource(path="t", mount_point=mount_point)


@pytest.mark.parametrize("mount_point", ["sub", "a/b", "./a"])
def test_a_relative_mount_point_is_accepted(mount_point: str) -> None:
    assert TemplateDirSource(path="t", mount_point=mount_point).mount_point == mount_point


@pytest.mark.parametrize("pattern", ["", "/abs", "\\abs", "a/../b"])
def test_an_include_pattern_that_leaves_the_template_is_rejected(pattern: str) -> None:
    with pytest.raises(ValidationError, match="include_patterns"):
        TemplateDirSource(path="t", include_patterns=[pattern])


def test_include_patterns_default_to_empty() -> None:
    assert TemplateDirSource(path="t").include_patterns == []


def test_a_starter_file_needs_a_path_and_content() -> None:
    with pytest.raises(ValidationError):
        StarterFile(path="a.py")


def test_a_repo_source_keeps_an_optional_commit() -> None:
    assert RepoSource(url="u").commit is None
    assert RepoSource(url="u", commit="abc").commit == "abc"


@pytest.mark.parametrize(
    "source",
    [
        TemplateDirSource(path="t", mount_point="sub", include_patterns=["!.git"]),
        StarterFilesSource(files=[StarterFile(path="a.py", content="x")]),
        RepoSource(url="u", commit="abc"),
    ],
    ids=["dir", "starter", "repo"],
)
def test_a_directly_built_source_keeps_its_tag_through_an_unset_only_dump(source: object) -> None:
    dumped = source.model_dump(exclude_unset=True)  # type: ignore[attr-defined]
    assert "type" in dumped
    assert ADAPTER.validate_python(dumped) == source

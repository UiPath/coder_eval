"""The template sources a sandbox is initialised from: a directory, inline files, or a repo."""

from __future__ import annotations

from abc import ABC
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator

from coder_eval.schema.inputs.base import Input


class StarterFile(Input):
    """A file to create in the sandbox before agent starts."""

    path: str = Field(description="Relative path in sandbox (e.g., 'src/main.py')")
    content: str = Field(description="File content")


class BaseTemplateSource(Input, ABC):
    """The union's base. Each subclass declares its own ``type`` Literal; there is none here."""

    def model_post_init(self, _context: Any, /) -> None:
        """Pin the tag so it survives a ``model_dump(exclude_unset=True)`` round trip."""
        self.__pydantic_fields_set__.add("type")


class TemplateDirSource(BaseTemplateSource):
    """Copy files from a local directory into the sandbox."""

    type: Literal["template_dir"] = "template_dir"
    path: str = Field(description="Path to template directory (relative to task YAML or absolute)")
    mount_point: str = Field(
        default=".",
        description=(
            "Destination subdirectory inside the sandbox where the template contents are copied. "
            "Defaults to '.' (sandbox root). Must be a relative path that stays within the sandbox."
        ),
    )
    include_patterns: list[str] = Field(
        default_factory=list,
        description=(
            "Template-relative glob patterns to copy even when the path matches a default sandbox "
            "ignore pattern. Author-controlled — re-including sensitive directories such as `.git` "
            "or `.env` is possible, so review patterns when writing tasks. `*` does not stop at `/`."
        ),
    )

    @field_validator("mount_point")
    @classmethod
    def _validate_mount_point(cls, v: str) -> str:
        if not v:
            raise ValueError("mount_point must not be empty")
        if Path(v).is_absolute() or v.startswith(("/", "\\")):
            raise ValueError(f"mount_point must be a relative path, got: {v!r}")
        parts = v.replace("\\", "/").split("/")
        if any(p == ".." for p in parts):
            raise ValueError(f"mount_point must not contain '..' segments, got: {v!r}")
        return v

    @field_validator("include_patterns")
    @classmethod
    def _validate_include_patterns(cls, v: list[str]) -> list[str]:
        for pattern in v:
            if not pattern:
                raise ValueError("include_patterns entries must not be empty")
            if Path(pattern).is_absolute() or pattern.startswith(("/", "\\")):
                raise ValueError(f"include_patterns entries must be relative, got: {pattern!r}")
            parts = pattern.replace("\\", "/").split("/")
            if any(p == ".." for p in parts):
                raise ValueError(f"include_patterns entries must not contain '..' segments, got: {pattern!r}")
        return v


class StarterFilesSource(BaseTemplateSource):
    """Create inline files from YAML definitions."""

    type: Literal["starter_files"] = "starter_files"
    files: list[StarterFile] = Field(description="List of files to create")


class RepoSource(BaseTemplateSource):
    """Clone files from a git repository."""

    type: Literal["repo"] = "repo"
    url: str = Field(description="Git repository URL")
    commit: str | None = Field(default=None, description="Specific commit SHA to checkout")


TemplateSource = Annotated[
    TemplateDirSource | StarterFilesSource | RepoSource,
    Field(discriminator="type"),
]
"""The ``type`` tag is required in YAML: a missing or unknown one is a discriminator error, never
a smart-union coercion."""

"""The version setter and its agreement check, over a copy of the versioned files."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.set_version import REPO, check, manifests, project_version, versioned_files, write


def test_fourteen_files_carry_the_version() -> None:
    assert len(versioned_files(REPO)) == 14
    assert len(manifests(REPO)) == 11


def test_a_changed_literal_is_named(versioned_copy: Path) -> None:
    repo = versioned_copy
    assert check(repo) == []
    init = repo / "src" / "coder_eval" / "__init__.py"
    init.write_text(init.read_text(encoding="utf-8").replace(project_version(repo), "9.9.9"), encoding="utf-8")
    assert [problem.split(":")[0] for problem in check(repo)] == ["src/coder_eval/__init__.py"]


def test_an_unpinned_sibling_is_named(versioned_copy: Path) -> None:
    repo = versioned_copy
    manifest = repo / "harnesses" / "coder_eval_none" / "pyproject.toml"
    pinned = f'"coder-eval=={project_version(repo)}"'
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(pinned, '"coder-eval"'), encoding="utf-8")
    [problem] = check(repo)
    assert problem.startswith("harnesses/coder_eval_none/pyproject.toml")
    assert "is not pinned" in problem


def test_write_makes_every_file_agree_at_the_new_version(versioned_copy: Path) -> None:
    repo = versioned_copy
    write(repo, "1.2.3")
    assert project_version(repo) == "1.2.3"
    assert check(repo) == []
    assert '"coder-eval==1.2.3"' in (repo / "harnesses" / "coder_eval_none" / "pyproject.toml").read_text()
    assert 'name = "coder-eval"' in (repo / "pyproject.toml").read_text(), "the package name is no pin"


@pytest.mark.parametrize(
    "version",
    [
        "1.0",
        "v1.0.0",
        "1.0.0-beta",
        "0.20.0.dev0",
        "0.20.0rc1",
        "0.20.0a1",
        "00.20.0",
        "0.020.0",
        "0.20.01",
        "1\u0661.0.0",
    ],
)
def test_write_refuses_a_version_that_is_not_final(versioned_copy: Path, version: str) -> None:
    repo = versioned_copy
    with pytest.raises(ValueError, match=r"not a final X\.Y\.Z"):
        write(repo, version)


def test_check_names_a_root_version_that_is_not_final(versioned_copy: Path) -> None:
    repo = versioned_copy
    root = repo / "pyproject.toml"
    root.write_text(
        root.read_text(encoding="utf-8").replace(f'version = "{project_version(repo)}"', 'version = "0.21.0rc1"', 1),
        encoding="utf-8",
    )
    assert any("is not a final X.Y.Z" in problem for problem in check(repo))

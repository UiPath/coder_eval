"""driver: floo config validation and runner helpers (no live Floo calls)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coder_eval.isolation.floo_runner import (
    FlooRunError,
    _download_tree,
    _require_api_key,
    _upload_tree,
)
from coder_eval.models import FlooDriverConfig, SandboxConfig


def test_floo_driver_requires_image() -> None:
    with pytest.raises(ValidationError, match="sandbox.floo.image"):
        SandboxConfig.model_validate({"driver": "floo"})


def test_floo_driver_accepts_image_and_defaults() -> None:
    cfg = SandboxConfig.model_validate({"driver": "floo", "floo": {"image": "ghcr.io/acme/agent:1"}})
    assert cfg.driver == "floo"
    assert cfg.floo.app_name == "coder-eval"
    assert cfg.floo.api_key_env == "FLOO_API_KEY"
    assert cfg.floo.network == "bridge"


def test_floo_egress_allowlist_rejected_with_network_none() -> None:
    with pytest.raises(ValidationError, match="egress_allowlist needs network: bridge"):
        FlooDriverConfig(image="ghcr.io/acme/agent:1", network="none", egress_allowlist=["api.anthropic.com"])


def test_require_api_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLOO_API_KEY", raising=False)
    with pytest.raises(FlooRunError, match="FLOO_API_KEY"):
        _require_api_key(FlooDriverConfig(image="ghcr.io/acme/agent:1"))


def test_require_api_key_copies_custom_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_FLOO_KEY", "test-key")
    monkeypatch.delenv("FLOO_API_KEY", raising=False)
    _require_api_key(FlooDriverConfig(image="ghcr.io/acme/agent:1", api_key_env="MY_FLOO_KEY"))
    import os

    assert os.environ["FLOO_API_KEY"] == "test-key"


class _FakeFilesystem:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}
        self.dirs: list[str] = []

    def make_directory(self, remote: str) -> None:
        self.dirs.append(remote)

    def copy_from_local(self, local: Path, remote: str) -> None:
        self.uploads[remote] = Path(local).read_bytes()

    def list_files(self, remote: str) -> list[SimpleNamespace]:
        if remote == "/work/output":
            return [
                SimpleNamespace(
                    name="task.json", path="/work/output/task.json", is_dir=lambda: False, is_file=lambda: True
                ),
                SimpleNamespace(
                    name="artifacts", path="/work/output/artifacts", is_dir=lambda: True, is_file=lambda: False
                ),
            ]
        if remote == "/work/output/artifacts":
            return [
                SimpleNamespace(
                    name="out.txt", path="/work/output/artifacts/out.txt", is_dir=lambda: False, is_file=lambda: True
                )
            ]
        raise FileNotFoundError(remote)

    def copy_to_local(self, remote: str, local: Path) -> None:
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        Path(local).write_bytes(f"content of {remote}".encode())


def test_upload_and_download_tree(tmp_path: Path) -> None:
    src = tmp_path / "input"
    (src / "nested").mkdir(parents=True)
    (src / "task.yaml").write_text("task_id: t\n")
    (src / "nested" / "context.json").write_text("{}")
    fs = _FakeFilesystem()
    _upload_tree(fs, src, "/work/input")
    assert fs.uploads == {"/work/input/nested/context.json": b"{}", "/work/input/task.yaml": b"task_id: t\n"}

    dest = tmp_path / "run"
    _download_tree(fs, "/work/output", dest)
    assert (dest / "task.json").read_bytes() == b"content of /work/output/task.json"
    assert (dest / "artifacts" / "out.txt").read_bytes() == b"content of /work/output/artifacts/out.txt"

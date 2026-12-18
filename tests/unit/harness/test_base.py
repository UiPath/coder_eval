"""`Harness` and its two bases: the answers a harness gets without writing them.

See ADR 0003#harness-builds-exactly-one.
"""

from __future__ import annotations

import importlib.metadata
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, cast

import pytest

from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import AdapterFiles
from coder_eval.harness.base import AdapterHarness, adapter_files_of
from coder_eval.harness.launch import AdapterLaunch
from coder_eval.harness.protocol import installed_version, version_number
from coder_eval.harness.registry import HarnessRegistryError, validate_registration
from coder_eval.harness.session import AdapterTurn
from coder_eval.spi import (
    SPI_VERSION,
    AttemptOutcome,
    BaseAgentConfig,
    CliHarness,
    CliLaunch,
    Fact,
    HarnessContract,
    HarnessLine,
    LaunchSpec,
    Outcome,
    PreflightProblem,
    SessionId,
    Settings,
    TurnEnded,
)
from tests.unit.harness.conftest import install_fake
from tests.unit.harness.fake_adapter_harness import ADAPTER_KIND, PACKAGE_DIR, FakeAdapterHarness
from tests.unit.harness.fake_harness import FAKE_EXECUTABLE, FAKE_VERSION, FakeAgentConfig, fake_contract


KIND = "fake-cli-kind"
WHEN = datetime(2026, 3, 14, 9, 0, 0)  # noqa: DTZ001 — a naive UTC stamp, as the stream stores it


@dataclass
class Recording:
    """A decoder that answers with what it was handed, so a case sees the call reach it."""

    lines: list[HarnessLine] = field(default_factory=list)
    outcomes: list[AttemptOutcome] = field(default_factory=list)

    def decode(self, line: HarnessLine) -> Iterable[Fact]:
        self.lines.append(line)
        return [SessionId(line.line)]

    def finish(self, outcome: AttemptOutcome) -> Iterable[Fact]:
        self.outcomes.append(outcome)
        return [TurnEnded(stop_reason=str(outcome))]


class Minimal(CliHarness[Recording]):
    """A `cli` harness that writes only what has no default."""

    kind: ClassVar[str] = KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = fake_contract()
    config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig

    def __init__(self) -> None:
        super().__init__(Recording())

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        del spec
        return None


class Probed(Minimal):
    executable: ClassVar[str | None] = FAKE_EXECUTABLE


class Adapted(AdapterHarness[Recording]):
    """An adapter harness that writes only its `launch`: the turn's data for its adapter."""

    kind: ClassVar[str] = KIND
    spi_version: ClassVar[int] = SPI_VERSION
    contract: ClassVar[HarnessContract] = fake_contract(sdk_package="coder-eval")
    config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig

    def __init__(self) -> None:
        super().__init__(Recording())

    def launch(self, spec: LaunchSpec) -> AdapterLaunch:
        del spec
        return AdapterLaunch(request={})


class TestTheDefaults:
    @pytest.mark.parametrize("harness_cls", [Minimal, Adapted], ids=["cli", "adapter"])
    def test_a_minimal_subclass_registers(self, harness_cls: type[Minimal | Adapted]) -> None:
        validate_registration(KIND, harness_cls)

    def test_a_subclass_the_runner_cannot_construct_is_refused(self) -> None:
        class NoInit(CliHarness[Recording]):
            kind: ClassVar[str] = KIND
            spi_version: ClassVar[int] = SPI_VERSION
            contract: ClassVar[HarnessContract] = fake_contract()
            config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig

            def launch(self, spec: LaunchSpec) -> CliLaunch | None:
                del spec
                return None

        with pytest.raises(HarnessRegistryError, match=r"NoInit cannot be constructed with no arguments.*__init__"):
            validate_registration(KIND, NoInit)

    def test_an_adapter_subclass_without_launch_is_refused(self) -> None:
        class Unlaunched(AdapterHarness[Recording]):
            kind: ClassVar[str] = KIND
            spi_version: ClassVar[int] = SPI_VERSION
            contract: ClassVar[HarnessContract] = fake_contract(sdk_package="coder-eval")
            config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig

            def __init__(self) -> None:
                super().__init__(Recording())

        with pytest.raises(HarnessRegistryError, match=re.escape("Unlaunched does not implement ['launch']")):
            validate_registration(KIND, Unlaunched)

    def test_the_class_vars_the_base_sets(self) -> None:
        assert (Minimal.tool_names, Minimal.executable) == (None, None)

    def test_the_spi_exports_the_two_bases(self) -> None:
        from coder_eval import spi

        assert {"AdapterHarness", "CliHarness"} <= set(spi.__all__)
        assert "SdkHarness" not in spi.__all__
        assert not hasattr(spi, "SdkHarness")

    def test_a_subclass_that_declares_no_spi_version_is_refused(self) -> None:
        """The base gives no SPI version, so a core that moves on refuses a harness it never saw."""

        class Unversioned(CliHarness[Recording]):
            kind: ClassVar[str] = KIND
            contract: ClassVar[HarnessContract] = fake_contract()
            config_model: ClassVar[type[BaseAgentConfig]] = FakeAgentConfig

            def __init__(self) -> None:
                super().__init__(Recording())

            def launch(self, spec: LaunchSpec) -> CliLaunch | None:
                del spec
                return None

        with pytest.raises(HarnessRegistryError, match=r"Unversioned declares no `spi_version`"):
            validate_registration(KIND, Unversioned)

    @pytest.mark.parametrize("harness_cls", [Minimal, Adapted], ids=["cli", "adapter"])
    def test_no_in_process_tool_and_no_preflight_problem(self, harness_cls: type[Minimal | Adapted]) -> None:
        assert harness_cls.hosts_in_process_tools is False
        assert harness_cls.preflight(FakeAgentConfig(), Settings(), None) == []

    @pytest.mark.parametrize("model", [None, "a-model"], ids=["no-model", "a-model"])
    def test_the_effective_model_is_the_configs_own(self, model: str | None) -> None:
        assert Minimal.effective_model(FakeAgentConfig(model=model), None, None) == model

    def test_decode_and_finish_reach_the_one_decoder(self) -> None:
        harness = Minimal()
        line = HarnessLine(t=WHEN, turn=1, attempt=1, src="stdout", line="s-1")
        assert list(harness.decode(line)) == [SessionId("s-1")]
        assert list(harness.finish(Outcome.COMPLETED)) == [TurnEnded(stop_reason=str(Outcome.COMPLETED))]
        assert (harness._decoder.lines, harness._decoder.outcomes) == ([line], [Outcome.COMPLETED])

    def test_each_instance_has_its_own_decoder(self) -> None:
        assert Minimal()._decoder is not Minimal()._decoder


class TestTheProbe:
    async def test_no_executable_and_no_sdk_package_is_unmeasured(self) -> None:
        assert await Minimal().probe(None) is None  # type: ignore[arg-type]

    async def test_an_executable_answers_its_own_version(self, env: LocalEnvironment, fake_dir: Path) -> None:
        install_fake(fake_dir, "clean")
        assert await Probed().probe(env, path_prepend=[str(fake_dir)]) == FAKE_VERSION

    async def test_an_executable_the_environment_lacks_is_unmeasured(self, env: LocalEnvironment) -> None:
        assert await Probed().probe(env) is None

    async def test_no_executable_reads_the_installed_sdk_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("importlib.metadata.version", _installed({"coder-eval": "9.9.9"}))
        assert await Adapted().probe(None) == "9.9.9"  # type: ignore[arg-type]

    async def test_an_sdk_package_that_is_not_installed_is_unmeasured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("importlib.metadata.version", _installed({}))
        assert await Adapted().probe(None) is None  # type: ignore[arg-type]


class Pinned(Minimal):
    pinned: ClassVar[Mapping[str, str]] = MappingProxyType({"first-sdk": "1.0.0", "second-bin": "2.0.0"})


def _installed(versions: Mapping[str, str]) -> Callable[[str], str]:
    def version(name: str) -> str:
        if name not in versions:
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    return version


class TestThePins:
    def test_matching_pins_are_no_problem(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("importlib.metadata.version", _installed({"first-sdk": "1.0.0", "second-bin": "2.0.0"}))
        assert Pinned.preflight(FakeAgentConfig(), Settings(), None) == []

    def test_each_drifted_pin_is_one_problem_in_mapping_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("importlib.metadata.version", _installed({"first-sdk": "1.1.0"}))
        assert Pinned.preflight(FakeAgentConfig(), Settings(), None) == [
            PreflightProblem("first-sdk 1.1.0 is installed; this harness was verified against 1.0.0"),
            PreflightProblem("second-bin is not installed; this harness needs 2.0.0"),
        ]

    def test_a_harness_pins_nothing_by_default(self) -> None:
        assert dict(Minimal.pinned) == {}

    def test_a_missing_distribution_has_no_installed_version(self) -> None:
        assert installed_version("no-such-distribution-c8") is None
        assert installed_version("pydantic") is not None


class TestTheVersionNumber:
    @pytest.mark.parametrize(
        ("text", "number"),
        [("codex-cli 0.156.1", "0.156.1"), ("v1.2.3", "1.2.3"), ("2.1.278 (Claude Code)", "2.1.278"), ("1.2", "1.2")],
    )
    def test_it_is_the_first_dotted_number(self, text: str, number: str) -> None:
        assert version_number(text) == number

    @pytest.mark.parametrize("text", ["nightly", "build 7", ""])
    def test_a_text_with_no_dotted_number_is_unchanged(self, text: str) -> None:
        assert version_number(text) == text


class TestTheAdapterBase:
    """`AdapterHarness`'s defaults, and the files `adapter_files_of` finds without importing them."""

    async def test_during_and_after_do_nothing_by_default(self) -> None:
        harness = FakeAdapterHarness()
        assert await AdapterHarness.during(harness, cast(AdapterTurn, None)) is None
        assert await AdapterHarness.after(harness, cast(AdapterTurn, None)) is None

    def test_a_cli_harness_runs_no_adapter(self) -> None:
        assert adapter_files_of(Minimal) is None

    def test_an_adapter_harness_names_its_packages_adapter_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = tmp_path / "coder_eval_fakeplugin"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "adapter.py").write_text("raise RuntimeError('never imported')\n", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        plugin = type("PluginHarness", (FakeAdapterHarness,), {"__module__": "coder_eval_fakeplugin.harness"})
        files = adapter_files_of(plugin)
        assert files == AdapterFiles(package_dir=PACKAGE_DIR, module_file=package / "adapter.py")
        assert (files.package_dir / "run.py").is_file()

    def test_a_subclass_in_a_plain_module_runs_its_bases_adapter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A third-party kind that subclasses a plugin's harness from a one-file module runs that plugin's adapter."""
        package = tmp_path / "coder_eval_fakebase"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "adapter.py").write_text("raise RuntimeError('never imported')\n", encoding="utf-8")
        (tmp_path / "byoa_like.py").write_text("", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        plugin = type("PluginHarness", (FakeAdapterHarness,), {"__module__": "coder_eval_fakebase.harness"})
        demo = type("DemoHarness", (plugin,), {"__module__": "byoa_like"})
        files = adapter_files_of(demo)
        assert files is not None
        assert files.module_file == package / "adapter.py"

    def test_an_adapter_harness_without_its_module_is_refused(self) -> None:
        with pytest.raises(ModuleNotFoundError, match=r"tests\.adapter is not installed"):
            adapter_files_of(FakeAdapterHarness)

    def test_the_registry_takes_it_as_a_base(self) -> None:
        validate_registration(ADAPTER_KIND, FakeAdapterHarness)

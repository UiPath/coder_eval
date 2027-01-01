"""The SPI and the testing kit's frozen surfaces: every name is a promise to a harness package."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from coder_eval import spi, testing
from coder_eval.testing import bench, conformance, goldens, scrub
from tools.workspace import EXTENSION_TREES


KIT = [
    "FAKE_ADAPTER_NAME",
    "FAKE_REQUESTS_NAME",
    "FOLLOW_WRITER",
    "GRANULARITY_REFUSAL",
    "STAMP",
    "ReducerError",
    "UserTurn",
    "agent_extension",
    "assert_buckets",
    "assert_followed",
    "assert_identities",
    "assert_turn_outcomes",
    "harness_line",
    "parse_stream_line",
    "read_fake_requests",
    "replay",
    "stored_stream",
    "write_fake_adapter",
]
"""What ``coder_eval.testing`` exports. Adding a name is a deliberate act."""

CONFORMANCE = [
    "ADAPTER_STOP_EVENTS",
    "AUDIT_NAME",
    "CONFIG_FILES_VAR",
    "AdapterFiles",
    "Audit",
    "BelowRange",
    "Conformance",
    "ConformanceKit",
    "ContainerShapedEnvironment",
    "HostSteps",
    "PROMPT",
    "ReplayCase",
    "RunnerBudgets",
    "STAGED_ROOT",
    "STOP_EVENTS",
    "STOP_ROW",
    "STOP_SIGNAL",
    "adapter_turn",
    "assert_every_enforced_row_probed",
    "assert_replays_to_the_stored_trajectory",
    "assert_the_turn_stopped",
    "conformance_environment",
    "conformance_scenarios",
    "enforced_rows",
    "conformance_spec",
    "credentials_message",
    "host_turn_request",
    "judge_spec",
    "read_audit",
    "require_audit",
    "run_conformance",
    "write_fake_cli",
    "write_program",
]
"""What ``coder_eval.testing.conformance`` exports. Imported by its own name and never
re-exported from the package, so the kit's frozen export list holds for every importer."""

BENCH = ["BenchReport", "PROBES", "RowResult", "Verdict", "bench"]
"""What ``coder_eval.testing.bench`` exports, imported by its own name like ``conformance``."""

GOLDENS = [
    "REGENERATE",
    "DecodeCase",
    "assert_decode_case",
    "assert_stream_golden",
    "decode_cases",
    "regenerating",
]
"""What ``coder_eval.testing.goldens`` exports, imported by its own name like ``bench``."""

SCRUB = [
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
"""What ``coder_eval.testing.scrub`` exports, imported by its own name like ``goldens``."""


THIRD_PARTY = "tests/third_party"
"""The criterion that stands for a package outside this repository."""


def _plugin_spi_names() -> set[str]:
    """Every name that a plugin, its tests or the third-party criterion imports from the SPI."""
    root = Path(__file__).resolve().parent.parent
    return {
        alias.name
        for package in (*EXTENSION_TREES, THIRD_PARTY)
        for path in (root / package).rglob("*.py")
        if "__pycache__" not in path.parts
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom) and node.module == "coder_eval.spi"
        for alias in node.names
    }


def test_the_spi_declares_version_one() -> None:
    assert spi.SPI_VERSION == 1


def test_the_spi_names_the_reference_variable_and_no_task_directory() -> None:
    assert spi.REFERENCE_DIR_VAR == "REFERENCE_DIR"
    assert "REFERENCE_DIR_VAR" in spi.__all__
    assert not [name for name in dir(spi) if name.startswith("TASK_DIR")]


def test_the_spi_exports_exactly_the_names_a_plugin_imports() -> None:
    """A name is in the SPI exactly when a plugin imports it: no unused promise, no gap."""
    exported, imported = set(spi.__all__), _plugin_spi_names()
    assert exported == imported, (
        f"exported, imported by no plugin: {sorted(exported - imported)}; "
        f"imported, not exported: {sorted(imported - exported)}"
    )


def test_the_plugin_scan_reads_an_import_from_a_plugin_test() -> None:
    assert "CostTag" in _plugin_spi_names()


def test_the_third_party_criterion_imports_only_the_spi() -> None:
    root = Path(__file__).resolve().parent / "third_party"
    modules = {
        name
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in ([node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
        if name.split(".")[0].startswith(("coder_eval", "tests"))
    }
    assert modules == {"coder_eval.spi"}


def test_every_spi_name_resolves() -> None:
    for name in spi.__all__:
        assert hasattr(spi, name), f"{name} is exported but not defined"


def test_the_kit_exports_exactly_the_frozen_list() -> None:
    assert sorted(testing.__all__) == sorted(KIT)


def test_every_exported_name_exists() -> None:
    for name in KIT:
        assert hasattr(testing, name), f"{name} is exported but not defined"


def test_the_kit_imports_no_pytest() -> None:
    """A harness package calls these from whatever suite it has; every check raises plainly."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(testing))
    imported = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert "pytest" not in imported


def test_the_conformance_kit_exports_exactly_the_pinned_list() -> None:
    assert sorted(conformance.__all__) == sorted(CONFORMANCE)


def test_every_conformance_name_resolves() -> None:
    for name in CONFORMANCE:
        assert hasattr(conformance, name), f"{name} is exported but not defined"


def test_the_conformance_submodule_is_not_re_exported_from_the_package() -> None:
    """The frozen export list is about ``coder_eval.testing`` itself; the submodule is imported by name."""
    assert not set(CONFORMANCE) & set(testing.__all__)


def test_the_bench_exports_exactly_the_pinned_list() -> None:
    assert sorted(bench.__all__) == sorted(BENCH)
    assert all(hasattr(bench, name) for name in BENCH)


def test_the_bench_is_not_re_exported_and_shares_no_name() -> None:
    assert not set(BENCH) & (set(testing.__all__) | set(CONFORMANCE))


def test_the_goldens_export_exactly_the_pinned_list() -> None:
    assert sorted(goldens.__all__) == sorted(GOLDENS)
    assert all(hasattr(goldens, name) for name in GOLDENS)
    assert not set(GOLDENS) & (set(testing.__all__) | set(CONFORMANCE) | set(BENCH))


def test_the_scrub_exports_exactly_the_pinned_list() -> None:
    assert sorted(scrub.__all__) == sorted(SCRUB)
    assert all(hasattr(scrub, name) for name in SCRUB)
    assert not set(SCRUB) & (set(testing.__all__) | set(CONFORMANCE) | set(BENCH) | set(GOLDENS))


def test_the_kit_reaches_no_higher_than_the_kernel() -> None:
    """It must not drag a runner or an environment into a plugin's test run.

    Past the kernel it reads two product modules, the replay and the live-case data, and those
    read the kernel and the schema alone.
    """
    import ast
    import inspect

    from coder_eval.grading import live_cases
    from coder_eval.harness import replay
    from coder_eval.testing import contract

    below_the_kit = ("coder_eval.kernel", "coder_eval.schema")
    kit = (*below_the_kit, "coder_eval.testing", "coder_eval.harness.replay", "coder_eval.grading.live_cases")
    admitted = {testing: kit, contract: kit, goldens: kit, replay: below_the_kit, live_cases: below_the_kit}
    for module, allowed in admitted.items():
        tree = ast.parse(inspect.getsource(module))
        imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        inside = {name for name in imported if name.startswith("coder_eval.")}
        assert inside, module.__name__
        for name in inside:
            assert name.startswith(allowed), f"{module.__name__} imports {name}, above what it may read"


def test_the_guide_imports_only_names_that_the_spi_exports() -> None:
    guide = (Path(__file__).resolve().parent.parent / "docs" / "EXTENDING.md").read_text(encoding="utf-8")
    blocks = re.findall(r"from coder_eval\.spi import (\([^)]*\)|[^\n]+)", guide)
    names = {name for block in blocks for name in re.findall(r"\w+", re.sub(r"#.*| as \w+", "", block))}
    assert "CriterionEntry" in names
    assert names <= set(spi.__all__)

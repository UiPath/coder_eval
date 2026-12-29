"""Whole-tree structural checks: no layer directory is git-ignored, every written layer chain matches
the contract, every package is in exactly one required layer, only named sites in the package call
``shutil.rmtree``, only named sites outside the store write a file, no two plugin test helpers share
a basename, and no plugin source spells a name of the adapter protocol.

An ``ENV/`` pattern matches ``src/coder_eval/env/`` on a case-insensitive filesystem and leaves
the env layer untracked. The layer names are the layers of the ``import-linter`` contract.

``CLAUDE.md`` is the one document that writes the chain, and it must write the order ``import-linter``
holds. Every other document names the contract instead of copying it.
"""

import ast
import re
import shutil
import subprocess
import tomllib
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import grimp
import pytest

from coder_eval_adapter import base
from tests.lint.rules.base import callee
from tests.lint.rules.r02_filenames_only_in_run_store import is_raw_write
from tests.lint.runner import PACKAGES, PLUGIN_TESTS
from tools.workspace import EXTENSION_TREES, extension_packages


pytestmark = pytest.mark.lint

REPO = Path(__file__).resolve().parents[1]
GIT = shutil.which("git") or "git"
LAYERS = (
    "schema",
    "resolve",
    "kernel",
    "env",
    "harness",
    "grading",
    "pipeline",
    "reports",
    "cli",
    "harnesses",
    "vendors",
)


def ignored_paths(repo_root: Path, paths: list[str]) -> list[str]:
    result = subprocess.run(
        [GIT, "-C", repo_root.as_posix(), "check-ignore", "--no-index", *paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return result.stdout.split()


def test_no_layer_directory_is_ignored() -> None:
    candidates = [f"src/coder_eval/{layer}/__init__.py" for layer in LAYERS]
    candidates += [f"src/coder_eval/{layer}/{layer.upper()}/x.py" for layer in LAYERS]
    assert ignored_paths(REPO, candidates) == []


def test_ignored_path_is_reported(tmp_path: Path) -> None:
    subprocess.run([GIT, "init", "-q", tmp_path.as_posix()], check=True, timeout=30)
    (tmp_path / ".gitignore").write_text("env/\n", encoding="utf-8")
    assert ignored_paths(tmp_path, ["src/pkg/env/x.py", "src/pkg/kernel/x.py"]) == ["src/pkg/env/x.py"]


CHAIN_DOCS = ("CLAUDE.md",)
"""The one document that writes the chain. A superseded layer-order ADR keeps the order it recorded."""

CHAIN = re.compile(r"schema(?: \u2192 [a-z]+)+")


def contract_layers(pyproject: str) -> list[str]:
    """The layers of the ``import-linter`` layer contract, top layer first, as the contract spells them."""
    contracts = tomllib.loads(pyproject)["tool"]["importlinter"]["contracts"]
    return next(one for one in contracts if one["type"] == "layers")["layers"]


def enforced_chain(pyproject: str) -> str:
    """The layer order ``import-linter`` holds, written bottom layer first."""
    return " \u2192 ".join(reversed([name.removeprefix("coder_eval.") for name in contract_layers(pyproject)]))


OUTSIDE_THE_LAYERS = {"__init__", "spi", "testing"}
"""The direct parts of the package that no layer holds: the SPI and the test kit sit beside the layers."""


def layer_drift(layers: list[str], package: Path) -> list[str]:
    """Each layer that ``import-linter`` may find missing, and each direct subpackage or module of
    ``package`` that is not in exactly one layer.

    A layer in parentheses is optional: the contract passes when that package is gone.
    """
    drift = [f"optional layer {layer}" for layer in layers if layer.startswith("(")]
    parts = {path.stem for path in package.iterdir() if path.suffix == ".py" or (path / "__init__.py").is_file()}
    counts = Counter(layer.strip("()").removeprefix(f"{package.name}.") for layer in layers)
    drift += [f"{part} is in {counts[part]} layers" for part in sorted(parts - OUTSIDE_THE_LAYERS) if counts[part] != 1]
    return drift


def test_every_package_is_in_exactly_one_required_layer() -> None:
    assert layer_drift(contract_layers((REPO / "pyproject.toml").read_text(encoding="utf-8")), PACKAGE) == []


def test_an_optional_or_unlisted_layer_is_reported() -> None:
    layers = [f"coder_eval.{name}" for name in ("cli", "reports", "pipeline", "resolve", "grading", "harness")]
    layers += ["(coder_eval.env)", "coder_eval.schema"]
    assert layer_drift(layers, PACKAGE) == ["optional layer (coder_eval.env)", "kernel is in 0 layers"]


NON_PLUGIN_ROOTS = {"coder_eval", "coder_eval_adapter", "tools", "tests"}
PLUGIN_CONTRACT = "A plugin imports only the SPI"
TEST_KIT_CONTRACT = "No core layer imports the test kit or the SPI"
SDK_CONTRACT = "Vendor SDKs only in adapters"


def plugin_list_drift(pyproject: dict[str, Any], packages: set[str]) -> list[str]:
    """Where the plugin packages, ``root_packages``, the plugin contract and the SDK contract (beside
    `coder_eval`) disagree, and where the test-kit contract's sources or the plugin contract's
    forbidden modules are not the layers."""
    importlinter = pyproject["tool"]["importlinter"]
    contracts = {contract["name"]: contract for contract in importlinter["contracts"]}
    roots = set(importlinter["root_packages"]) - NON_PLUGIN_ROOTS
    sources = set(contracts[PLUGIN_CONTRACT]["source_modules"])
    sdk_sources = set(contracts[SDK_CONTRACT]["source_modules"]) ^ {"coder_eval"}
    layers = set(next(c for c in contracts.values() if c["type"] == "layers")["layers"])
    listed = (("root_packages", roots), (PLUGIN_CONTRACT, sources), (SDK_CONTRACT, sdk_sources))
    drift = [f"{name}: {found ^ packages}" for name, found in listed]
    drift += [f"{TEST_KIT_CONTRACT}: {set(contracts[TEST_KIT_CONTRACT]['source_modules']) ^ layers}"]
    forbidden = set(contracts[PLUGIN_CONTRACT]["forbidden_modules"])
    drift += [f"{PLUGIN_CONTRACT} forbidden: {forbidden ^ (layers | {'coder_eval.testing'})}"]
    return [line for line in drift if not line.endswith(": set()")]


def plugin_packages(repo_root: Path) -> set[str]:
    """Every plugin package of a workspace tree: a ``coder_eval_*`` directory with an ``__init__.py``."""
    return {path.name for path in extension_packages(repo_root)}


def test_the_plugin_lists_agree() -> None:
    """import-linter takes no ``coder_eval_*`` wildcard, so the two lists are tied to the tree here."""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert plugin_list_drift(pyproject, plugin_packages(REPO)) == []


@pytest.mark.parametrize("name", [PLUGIN_CONTRACT, SDK_CONTRACT])
def test_a_plugin_missing_from_one_list_is_reported(name: str) -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    contract = next(c for c in pyproject["tool"]["importlinter"]["contracts"] if c["name"] == name)
    contract["source_modules"].remove("coder_eval_pi")
    assert plugin_list_drift(pyproject, plugin_packages(REPO)) == [f"{name}: {{'coder_eval_pi'}}"]


HARNESS_TESTS = "!harnesses/*/tests/**"
"""The one ``per-file-ignores`` pattern that switches ``TID251`` off: everywhere but the harness tests.
The tests of ``vendors/`` and ``internal/`` test the core's integration, so they are not held."""


def harness_test_ban_drift(pyproject: dict[str, Any]) -> list[str]:
    """Where ruff's ``banned-api`` list is not the plugin contract's core layers, where no
    ``select`` code turns ``TID251`` on, where an ``ignore`` code turns it off everywhere, and where
    a per-file pattern other than `HARNESS_TESTS` turns it off, or that one does not. A code turns
    ``TID251`` on or off when it is a prefix of it; the keys are read from ``[tool.ruff.lint]`` and
    ``[tool.ruff]``."""
    ruff = pyproject["tool"]["ruff"]
    tables = (ruff, ruff["lint"])
    banned = set(ruff["lint"].get("flake8-tidy-imports", {}).get("banned-api", {}))
    contract = next(c for c in pyproject["tool"]["importlinter"]["contracts"] if c["name"] == PLUGIN_CONTRACT)
    drift = [f"banned-api: {banned ^ (set(contract['forbidden_modules']) - {'coder_eval.testing'})}"]

    def codes(*keys: str) -> list[str]:
        return [code for table in tables for key in keys for code in table.get(key, []) if "TID251".startswith(code)]

    drift += [] if codes("select", "extend-select") else ["TID251 is not selected"]
    ignored = sorted(codes("ignore", "extend-ignore"))
    drift += [f"the codes that switch TID251 off everywhere: {ignored}"] if ignored else []
    per_file = [table.get(key, {}) for table in tables for key in ("per-file-ignores", "extend-per-file-ignores")]
    off = sorted(
        pattern
        for patterns in per_file
        for pattern, found in patterns.items()
        if any("TID251".startswith(code) for code in found)
    )
    drift += [] if off == [HARNESS_TESTS] else [f"the patterns that switch TID251 off: {off}"]
    return [line for line in drift if not line.endswith(": set()")]


def test_the_harness_test_ban_is_the_plugin_contract() -> None:
    """A harness's tests are no package, so ruff holds them to the SPI and the kit
    (ADR 0020#one-contract-holds-eight)."""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert harness_test_ban_drift(pyproject) == []


def test_a_layer_missing_from_the_ban_is_reported() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    contract = next(c for c in pyproject["tool"]["importlinter"]["contracts"] if c["name"] == PLUGIN_CONTRACT)
    contract["forbidden_modules"].append("coder_eval.extra")
    assert harness_test_ban_drift(pyproject) == ["banned-api: {'coder_eval.extra'}"]


def test_the_ban_switched_off_elsewhere_is_reported() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject["tool"]["ruff"]["lint"]["per-file-ignores"]["tests/**"].append("TID")
    assert harness_test_ban_drift(pyproject) == [
        f"the patterns that switch TID251 off: {sorted([HARNESS_TESTS, 'tests/**'])}"
    ]


def test_the_ban_not_selected_is_reported() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject["tool"]["ruff"]["lint"]["select"].remove("TID")
    assert harness_test_ban_drift(pyproject) == ["TID251 is not selected"]


@pytest.mark.parametrize("key", ["ignore", "extend-ignore"])
def test_the_ban_ignored_everywhere_is_reported(key: str) -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject["tool"]["ruff"]["lint"][key] = ["TID251"]
    assert harness_test_ban_drift(pyproject) == ["the codes that switch TID251 off everywhere: ['TID251']"]


def test_the_ban_switched_off_through_extend_per_file_ignores_is_reported() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject["tool"]["ruff"]["extend-per-file-ignores"] = {"vendors/**": ["TID2"]}
    assert harness_test_ban_drift(pyproject) == [
        f"the patterns that switch TID251 off: {sorted([HARNESS_TESTS, 'vendors/**'])}"
    ]


def adapter_modules(pyproject: dict[str, Any]) -> set[str]:
    """The modules the SDK contract lets import a vendor SDK: the importer side of its ``ignore_imports``."""
    contract = next(c for c in pyproject["tool"]["importlinter"]["contracts"] if c["name"] == SDK_CONTRACT)
    return {edge.split(" -> ")[0] for edge in contract["ignore_imports"]}


def is_test_module(name: str) -> bool:
    return name == "tests" or name.startswith("tests.") or ".tests." in name or name.endswith(".tests")


def host_imports_of_adapters(pyproject: dict[str, Any]) -> list[str]:
    """Every import of an adapter module from outside it and outside the tests.

    import-linter drops an ignored edge from the graph it checks, so the SDK contract alone passes
    a host module that reaches the SDK through its plugin's adapter.
    """
    graph = grimp.build_graph(*pyproject["tool"]["importlinter"]["root_packages"], cache_dir=None)
    found: list[str] = []
    for adapter in sorted(adapter_modules(pyproject)):
        own = {adapter, *graph.find_descendants(adapter)}
        for module in sorted(own):
            importers = graph.find_modules_that_directly_import(module) - own
            found += [f"{importer} -> {module}" for importer in sorted(importers) if not is_test_module(importer)]
    return found


def test_no_host_module_imports_an_adapter() -> None:
    """A host import of an adapter module would load its vendor SDK into the runner."""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    adapters = adapter_modules(pyproject)
    assert adapters
    assert all(name.endswith(".adapter") for name in adapters)
    assert host_imports_of_adapters(pyproject) == []


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("tests.unit.harness.test_kill", True),
        ("coder_eval_claude.tests.test_conformance", True),
        ("tests", True),
        ("coder_eval_claude.harness", False),
        ("coder_eval.testing.conformance", False),
    ],
)
def test_only_a_test_module_may_import_an_adapter(name: str, expected: bool) -> None:
    assert is_test_module(name) is expected


def written_chains(text: str) -> list[str]:
    """Every layer chain a document writes, with a wrapped one joined up again."""
    return CHAIN.findall(" ".join(text.split()))


def ignored_fixture_files(repo_root: Path) -> list[str]:
    """Files under ``fixtures/`` that git ignores: a test reads them here, and a clean checkout lacks them."""
    result = subprocess.run(
        [GIT, "-C", repo_root.as_posix(), "ls-files", "--others", "--ignored", "--exclude-standard", "fixtures/"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return result.stdout.splitlines()


def test_no_fixture_file_is_ignored() -> None:
    assert ignored_fixture_files(REPO) == []


def test_an_ignored_fixture_file_is_reported(tmp_path: Path) -> None:
    subprocess.run([GIT, "init", "-q", tmp_path.as_posix()], check=True, timeout=30)
    (tmp_path / ".gitignore").write_text("fixtures/**/artifacts/\n", encoding="utf-8")
    workspace = tmp_path / "fixtures" / "run" / "artifacts"
    workspace.mkdir(parents=True)
    (workspace / "proof.txt").write_text("done\n", encoding="utf-8")
    assert ignored_fixture_files(tmp_path) == ["fixtures/run/artifacts/proof.txt"]


def test_every_written_layer_chain_matches_the_contract() -> None:
    expected = enforced_chain((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    wrong = [
        f"{rel}: {chain}"
        for rel in CHAIN_DOCS
        for chain in written_chains((REPO / rel).read_text(encoding="utf-8"))
        if chain != expected
    ]
    assert wrong == []


def test_no_other_document_writes_the_chain() -> None:
    """The other documents name the contract; a second written chain is the copy that drifts."""
    tracked = subprocess.run(
        [GIT, "-C", REPO.as_posix(), "ls-files", "*.md"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    ).stdout.split()
    writers = [rel for rel in tracked if written_chains((REPO / rel).read_text(encoding="utf-8"))]
    assert writers == list(CHAIN_DOCS)


def test_the_scan_finds_a_chain_in_every_document() -> None:
    silent = [rel for rel in CHAIN_DOCS if not written_chains((REPO / rel).read_text(encoding="utf-8"))]
    assert silent == []


def test_a_drifted_chain_is_reported() -> None:
    assert written_chains("layers `schema \u2192 kernel \u2192 grading \u2192 env`") == [
        "schema \u2192 kernel \u2192 grading \u2192 env"
    ]


def test_a_wrapped_chain_is_joined() -> None:
    assert written_chains("**Layer order `schema \u2192 kernel \u2192\n   env`**") == [
        "schema \u2192 kernel \u2192 env"
    ]


PACKAGE = REPO / "src" / "coder_eval"
RMTREE_SITES = {
    "env/host.py::remove_tree": 1,
    "env/host.py::remove_tree.open_and_retry": 1,
    "env/protocol.py::staging_dir": 1,
    "env/protocol.py::stage_tree": 1,
    "env/protocol.py::stage_config_files": 1,
    "env/steps.py::_clear": 1,
    "env/workspace.py::_move_and_grant": 1,
    "reports/harbor/write.py::_remove": 1,
}
"""Every ``shutil.rmtree`` in the package, by module and function, as it is today. A tree that the
agent wrote can hold read-only entries, and ``rmtree(..., ignore_errors=True)`` leaves them in place
without a word. A new removal calls ``env.host.remove_tree``; a new site here is a review decision.
"""


SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def scoped_sites(source: str, module: str, is_site: Callable[[ast.AST], bool]) -> Counter[str]:
    """Each node of ``source`` where ``is_site`` holds, keyed ``<module>::<scope>`` by its enclosing
    functions and classes."""
    sites: Counter[str] = Counter()

    def walk(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, SCOPES):
            scope = (*scope, node.name)
        if is_site(node):
            sites[f"{module}::{'.'.join(scope)}"] += 1
        for child in ast.iter_child_nodes(node):
            walk(child, scope)

    walk(ast.parse(source), ())
    return sites


def _shutil_rmtree(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "rmtree"
        and isinstance(node.value, ast.Name)
        and node.value.id == "shutil"
    )


def rmtree_sites(source: str, module: str) -> Counter[str]:
    """Each ``shutil.rmtree`` reference and ``from shutil import rmtree``, keyed by its enclosing scope."""
    sites = scoped_sites(source, module, _shutil_rmtree)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "rmtree" for alias in node.names):
            sites[f"{module}::from shutil import rmtree"] += 1
    return sites


def test_only_the_named_sites_call_rmtree() -> None:
    found: Counter[str] = Counter()
    for path in sorted(PACKAGE.rglob("*.py")):
        found += rmtree_sites(path.read_text(encoding="utf-8"), path.relative_to(PACKAGE).as_posix())
    assert dict(found) == RMTREE_SITES


def test_an_added_rmtree_is_reported() -> None:
    source = "import shutil\nfrom shutil import rmtree\nasync def drop(p):\n    shutil.rmtree(p, ignore_errors=True)\n"
    assert rmtree_sites(source, "x.py") == {"x.py::from shutil import rmtree": 1, "x.py::drop": 1}


WRITE_SITES = {
    "harnesses/coder_eval_codex/coder_eval_codex/adapter.py::place_copy": 1,
    "src/coder_eval/cli/console.py::configure_logging": 1,
    "src/coder_eval/cli/init_command.py::_write_new_file": 1,
    "src/coder_eval/cli/telemetry.py::_write_config": 1,
    "src/coder_eval/env/docker_files.py::_extract": 1,
    "src/coder_eval/env/home.py::_copy_file": 1,
    "src/coder_eval/env/home.py::_write_login_shell_home": 1,
    "src/coder_eval/env/home.py::_write_profiles": 2,
    "src/coder_eval/env/host.py::copy_tree": 2,
    "src/coder_eval/env/plugins.py::_copy_skill": 1,
    "src/coder_eval/env/plugins.py::_write_manifest": 1,
    "src/coder_eval/env/recorder.py::_materialise": 2,
    "src/coder_eval/env/recorder.py::write_windows_twin": 1,
    "src/coder_eval/env/steps.py::_place": 1,
    "src/coder_eval/env/steps.py::_stage_starter_files": 1,
    "src/coder_eval/env/workspace.py::_move_and_grant": 1,
    "src/coder_eval/grading/agent_judge.py::copy_reference_files": 1,
    "src/coder_eval/reports/harbor/write.py::write_tree": 2,
}
"""Every direct file write outside the store that `write_sites` sees, by module and function, as it
is today (ADR 0020#every-file-write-named-site): a new site here is a review decision.

It does not see ``Path.rename``/``Path.replace``, ``symlink_to``/``hardlink_to``, ``os.fdopen`` with a
write mode, ``os.open`` with a write flag but no ``O_CREAT``, a ``tempfile`` creation, a write call
spelled through an alias import (``from shutil import copyfile``, ``import shutil as sh``), or
``extract``.
"""

OUTSIDE_THE_WRITE_SCOPE = ("src/coder_eval/pipeline/run_store.py", "src/coder_eval/pipeline/run_layout.py")
"""The store, which owns its writes (R02). ``src/coder_eval/testing/`` is out too: the kit writes
into a caller's test directory, never into a tree that an agent wrote."""


def _writes(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        is_raw_write(node) or (callee(node) or "").endswith("FileHandler") or callee(node) == "extractall"
    )


def write_sites(source: str, module: str) -> Counter[str]:
    """Each call that writes a file (R02's write calls, a ``*FileHandler``, an ``extractall``), keyed by
    its enclosing scope."""
    return scoped_sites(source, module, _writes)


def test_only_the_named_sites_write_a_file() -> None:
    found: Counter[str] = Counter()
    for package in PACKAGES:
        for path in sorted(package.rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel not in OUTSIDE_THE_WRITE_SCOPE and not rel.startswith("src/coder_eval/testing/"):
                found += write_sites(path.read_text(encoding="utf-8"), rel)
    assert dict(found) == WRITE_SITES


def test_an_added_write_is_reported() -> None:
    source = (
        "import logging\ndef save(path, x):\n    path.write_text(x)\ndef log(p):\n    return logging.FileHandler(p)\n"
        "def unpack(archive, d):\n    archive.extractall(d)\n"
    )
    assert write_sites(source, "x.py") == {"x.py::save": 1, "x.py::log": 1, "x.py::unpack": 1}


def shared_basenames(paths: Sequence[Path]) -> dict[str, list[str]]:
    """Each basename that two or more of ``paths`` hold, with those paths relative to the repository, sorted."""
    by_name: dict[str, list[str]] = {}
    for path in paths:
        by_name.setdefault(path.name, []).append(path.relative_to(REPO).as_posix())
    return {name: sorted(held) for name, held in by_name.items() if len(held) > 1}


def test_every_plugin_test_helper_has_its_own_basename() -> None:
    """A helper (``conformance_body.py``, ``uipath_trees.py``) is imported by its bare name, and pytest's
    prepend import mode puts each plugin's ``tests/`` on ``sys.path``, so two helpers with one name make
    an import reach the other plugin's file. pytest itself refuses two collected test modules with one
    basename."""
    helpers = [
        path
        for tests in PLUGIN_TESTS
        for path in sorted(tests.rglob("*.py"))
        if not path.name.startswith("test_") and path.name not in {"conftest.py", "__init__.py"}
    ]
    assert shared_basenames(helpers) == {}


def test_a_shared_basename_is_named() -> None:
    paths = [REPO / "harnesses/a/tests/helper.py", REPO / "vendors/b/tests/helper.py", REPO / "vendors/b/tests/own.py"]
    assert shared_basenames(paths) == {"helper.py": ["harnesses/a/tests/helper.py", "vendors/b/tests/helper.py"]}


PLUGIN_ROOTS = tuple(REPO / tree for tree in EXTENSION_TREES)


def protocol_literals(source: str) -> list[str]:
    """Each string literal, f-string parts included, that starts in the adapter protocol's namespace."""
    starts = (base.NAMESPACE, base.CONTROL_PREFIX)
    return [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(starts)
    ]


def test_no_plugin_spells_a_protocol_name() -> None:
    """A plugin's notification in the protocol's namespace is consumed by the host as a control line;
    the protocol's names come from `coder_eval_adapter.base` only. A test module may spell one."""
    found = {
        path.relative_to(REPO).as_posix(): literals
        for root in PLUGIN_ROOTS
        for path in sorted(root.rglob("*.py"))
        if "tests" not in path.relative_to(root).parts
        and (literals := protocol_literals(path.read_text(encoding="utf-8")))
    }
    assert found == {}


def test_a_plugin_notification_in_the_protocol_namespace_is_reported() -> None:
    idle, method, ready = f"{base.NAMESPACE}idle", f"{base.NAMESPACE}{{x}}", f'{base.CONTROL_PREFIX}ready"}}'
    source = f"IDLE = {idle!r}\ndef method(x):\n    return f{method!r}\nREADY = {ready!r}\nOWN = 'coder_eval/idle'\n"
    assert sorted(protocol_literals(source)) == sorted([idle, base.NAMESPACE, ready])


TREE_LISTS: dict[str, tuple[str, ...]] = {
    "ruff per-file-ignores": ("tool", "ruff", "lint", "per-file-ignores"),
    "pyright include": ("tool", "pyright", "include"),
    "pyright exclude": ("tool", "pyright", "exclude"),
    "pytest testpaths": ("tool", "pytest", "ini_options", "testpaths"),
    "coverage source": ("tool", "coverage", "run", "source"),
}
"""The tooling lists of the root ``pyproject.toml`` that name the workspace trees one by one."""


def missing_tree_entries(entries: list[str], trees: tuple[str, ...]) -> list[str]:
    """Each entry the first tree has and another tree lacks, spelled for the tree that lacks it."""
    first, *rest = trees
    named = [entry for entry in entries if entry.split("/")[0] == first]
    return [
        f"{tree}{entry[len(first) :]}"
        for entry in named
        for tree in rest
        if f"{tree}{entry[len(first) :]}" not in entries
    ]


@pytest.mark.parametrize("name", sorted(TREE_LISTS))
def test_a_tooling_list_names_every_workspace_tree_as_it_names_the_first(name: str) -> None:
    """A tree added to the workspace needs its line in each list, or its tests escape a gate."""
    found: Any = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    for key in TREE_LISTS[name]:
        found = found[key]
    assert missing_tree_entries(list(found), EXTENSION_TREES) == [], name


def test_a_tree_without_its_line_is_named() -> None:
    entries = ["a/*/tests/**", "b/*/tests/**", "a"]
    assert missing_tree_entries(entries, ("a", "b", "c")) == ["c/*/tests/**", "b", "c"]

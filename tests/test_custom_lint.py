"""Custom architectural lint rules for coder_eval.

Each test enforces one rule across the entire src/ tree.  A violation means
the code breaks a project-specific architectural constraint that Ruff cannot
express.  Fix the violation or add `# noqa: CE<id>` to suppress it locally
with a comment explaining why.

Run just these tests:
    uv run pytest tests/test_custom_lint.py -v
    make lint
"""

import json
import re
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from tests.lint.rules._layers import is_core_path
from tests.lint.runner import ALL_RULES, check_paths


SRC = Path(__file__).parent.parent / "src"


# Rules whose defect class lives in the TEST tree, not in src/. CE048's whole
# subject is an in-process call to a Typer command, and the only place that
# happens is a test — scanning src/ alone would leave the rule permanently green
# while the bug it exists for sat five lines away. CE016's dropped kwarg makes a
# test fixture silently build zero input, so the assertion passes on another cell.
_ALSO_SCAN_TESTS = {"CE016", "CE048"}


@pytest.mark.lint
@pytest.mark.parametrize("rule_class", ALL_RULES, ids=[r.id for r in ALL_RULES])
def test_no_violations(rule_class: type) -> None:
    import sys

    mod_doc = (getattr(sys.modules.get(rule_class.__module__), "__doc__", "") or "").splitlines()[0].strip()
    paths = [SRC, Path(__file__).parent] if rule_class.id in _ALSO_SCAN_TESTS else [SRC]
    violations = check_paths(paths, rules=[rule_class])
    assert not violations, (
        f"\n{len(violations)} violation(s) for {rule_class.id} ({mod_doc}):\n\n"
        + "\n".join(f"  {v}" for v in violations)
        + f"\n\nFix the violation or add `# noqa: {rule_class.id}` to the offending line with a comment explaining why."
    )


@pytest.mark.lint
class TestNoTestReadsThePinnedTimingCorpus:
    """`scripts/timing/corpus/` is stale BY DESIGN, so no test may read it.

    Two of its five records deliberately preserve defects the live code no
    longer has — claude-code reconciling at -481 ms (the pre-subtraction
    defect) and a `0.0` head on two harnesses (the clamped inversion). Its
    README says outright that it exists to carry wall-clock MAGNITUDES for
    `scripts/timing/decompose_run.py`, and that re-recording it after a change
    would destroy the only thing it is good for.

    A test pointed at it would pin a fixed defect as expected behaviour, and it
    would look entirely reasonable while doing so — a green assertion over real
    recorded numbers. Moving it out of `tests/_fixtures/` removes the
    invitation; this removes the possibility. The rule lived only in the
    README, which is the shape this repo converts to a check.
    """

    #: The rule is about `tests/` reading the corpus. `decompose_run.py` is its
    #: intended reader and the README documents that invocation, so `scripts/`
    #: and the README itself are out of scope by construction — this only walks
    #: the test tree.
    _CORPUS = "scripts/timing/corpus"

    def test_the_corpus_exists_where_the_rule_says_it_does(self):
        """A rule guarding a directory that has moved guards nothing."""
        corpus = Path(__file__).parents[1] / self._CORPUS
        assert corpus.is_dir(), f"{self._CORPUS} is gone; move this rule with it or retire it"
        assert list(corpus.glob("*.json")), f"{self._CORPUS} holds no records"

    def test_no_test_module_references_it(self):
        tests_root = Path(__file__).parent
        offenders = [
            str(path.relative_to(tests_root))
            for path in tests_root.rglob("*.py")
            if path != Path(__file__) and self._CORPUS in path.read_text(encoding="utf-8")
        ]
        assert not offenders, (
            f"{offenders} reads {self._CORPUS}, which is stale by design: two of its records "
            "preserve defects the live code no longer has, so an assertion over them pins a "
            "fixed defect as expected behaviour. Point the test at a fixture that moves with "
            "the code — tests/_fixtures/golden_streams/ for a replay, or "
            "tests/test_timing_identity_contract.py for a magnitude."
        )

    def test_the_readme_still_states_the_rule(self):
        """The prose and the check have to agree, or one of them is wrong."""
        readme = (Path(__file__).parents[1] / self._CORPUS / "README.md").read_text(encoding="utf-8")
        assert "NO TEST MAY READ THIS DIRECTORY" in readme


@pytest.mark.lint
class TestCE016NoComputedTokenUsageKwargs:
    """CE016 fires on TokenUsage(input_tokens=/total_tokens=) but not elsewhere."""

    @staticmethod
    def _run(src: str):
        import ast

        from tests.lint.rules.ce016_no_computed_tokenusage_kwargs import NoComputedTokenUsageKwargs

        return NoComputedTokenUsageKwargs("<test>").check(ast.parse(src))

    @pytest.mark.parametrize("kw", ["input_tokens", "total_tokens"])
    def test_flags_computed_kwarg_on_tokenusage(self, kw: str):
        assert self._run(f"TokenUsage({kw}=10, output_tokens=5)")

    def test_allows_uncached_input_tokens(self):
        assert not self._run("TokenUsage(uncached_input_tokens=10, output_tokens=5)")

    def test_ignores_input_tokens_on_other_models(self):
        # AssistantMessage / ReconciliationMessage DO have a settable input_tokens.
        assert not self._run("AssistantMessage(input_tokens=10)")
        assert not self._run("ReconciliationMessage(input_tokens=-5)")


@pytest.mark.lint
class TestCE043NoCommandOutputTruncation:
    """CE043 flags truncation of captured command output inside agents/, only."""

    @staticmethod
    def _run(src: str, *, in_agents: bool = True):
        import ast

        from tests.lint.rules.ce043_no_command_output_truncation import NoCommandOutputTruncation

        path = "src/coder_eval/agents/codex_agent.py" if in_agents else "src/coder_eval/reports/html.py"
        return NoCommandOutputTruncation(path).check(ast.parse(src))

    @pytest.mark.parametrize(
        "expr",
        [
            "output[:100]",
            "aggregated_output[:512]",
            "command_item.aggregated_output[:100]",
            "proc_stdout[:80]",
            "result.stderr[:200]",
            'f"Output: {output[:100]}"',
        ],
    )
    def test_flags_output_truncation_in_agents(self, expr: str):
        assert self._run(f"x = {expr}"), f"expected CE043 to flag {expr!r}"

    def test_allows_untruncated_output(self):
        assert not self._run('summary = f"Output: {output}"')
        assert not self._run("summary = aggregated_output")

    def test_ignores_non_output_slices(self):
        # Legit error/orchestration summaries that are NOT captured command output.
        assert not self._run("detail = summary.result[:200]")
        assert not self._run("msg = content_str[:200]")
        assert not self._run("s = '; '.join(messages)[:200]")

    def test_scoped_to_agents_only(self):
        # The same pattern outside agents/ is not this rule's concern (display code).
        assert not self._run("preview = output[:100]", in_agents=False)


@pytest.mark.lint
class TestCE046EnvInfoSpreadsSuper:
    """CE046 flags a get_environment_info override that drops the base spread."""

    @staticmethod
    def _run(src: str):
        import ast

        from tests.lint.rules.ce046_env_info_spreads_super import EnvInfoSpreadsSuper

        return EnvInfoSpreadsSuper("<test>").check(ast.parse(src))

    def test_flags_bare_dict_override(self):
        src = "class FooAgent:\n    def get_environment_info(self):\n        return {'foo_model': self.model}"
        assert self._run(src)

    def test_allows_super_spread(self):
        src = (
            "class FooAgent:\n    def get_environment_info(self):\n"
            "        return {**super().get_environment_info(), 'foo_model': self.model}"
        )
        assert not self._run(src)

    def test_allows_super_spread_via_dict_call(self):
        src = (
            "class FooAgent:\n    def get_environment_info(self):\n"
            "        info = dict(super().get_environment_info())\n        return info"
        )
        assert not self._run(src)

    def test_allows_base_that_emits_marker_directly(self):
        # The base Agent.get_environment_info is the marker's source, not an override.
        src = (
            "class Agent:\n    def get_environment_info(self):\n"
            "        return {'system_prompt_semantics': self.system_prompt_semantics}"
        )
        assert not self._run(src)

    def test_ignores_classes_without_the_method(self):
        assert not self._run("class FooAgent:\n    def other(self):\n        return {}")


@pytest.mark.lint
class TestCE057SidecarShimStdlibOnly:
    """CE057 flags a non-stdlib import in a module copied beside a generated shim."""

    @staticmethod
    def _run(src: str, *, sidecar: bool = True):
        import ast

        from tests.lint.rules.ce057_sidecar_shim_stdlib_only import SidecarShimStdlibOnly

        path = "src/coder_eval/argv_match.py" if sidecar else "src/coder_eval/invocation_log.py"
        return SidecarShimStdlibOnly(path).check(ast.parse(src))

    def test_flags_package_import(self):
        assert self._run("from coder_eval.models import FlagMatch")
        assert self._run("import coder_eval.models")

    def test_flags_third_party_import(self):
        assert self._run("import pydantic")
        assert self._run("from pydantic import BaseModel")

    def test_flags_relative_import(self):
        assert self._run("from .models import FlagMatch")

    def test_flags_a_future_import(self):
        """The likeliest accidental addition -- and the one whose generic message
        would have been actively misleading, since widening STDLIB_ALLOWED to admit
        `__future__` retires the guard instead of fixing the import."""
        violations = self._run("from __future__ import annotations")
        assert violations
        assert "drop the line" in violations[0].message

    def test_allows_stdlib(self):
        assert not self._run("import re\nimport json")

    def test_ignores_files_that_are_not_a_sidecar(self):
        # invocation_log.py renders the shim; it is not itself copied beside one.
        assert not self._run("from coder_eval.models import RecordedCli", sidecar=False)

    def test_the_rule_guards_a_file_that_actually_exists(self):
        """A rule matching nothing passes vacuously while reading as a guarantee --
        which is what a move of the sidecar module would otherwise cause."""
        from pathlib import Path

        from coder_eval.models import SIDECAR_MODULES
        from tests.lint.rules.ce057_sidecar_shim_stdlib_only import SidecarShimStdlibOnly

        package = Path(__file__).resolve().parents[1] / "src" / "coder_eval"
        for module in SIDECAR_MODULES:
            target = package / module
            assert target.is_file(), f"SIDECAR_MODULES names {module}, which does not exist"
            assert SidecarShimStdlibOnly(str(target))._sidecar, f"CE057 does not match {target}"


@pytest.mark.lint
class TestCE017ModelsLazyAgentImports:
    """CE017 flags only module-level agents/plugins imports inside models/."""

    @staticmethod
    def _run(src: str, *, in_models: bool = True):
        import ast

        from tests.lint.rules.ce017_models_lazy_agent_imports import ModelsLazyAgentImports

        path = "src/coder_eval/models/agent_config.py" if in_models else "src/coder_eval/orchestration/x.py"
        return ModelsLazyAgentImports(path).check(ast.parse(src))

    def test_flags_module_level_agents_import_in_models(self):
        assert self._run("from coder_eval.agents.registry import AgentRegistry")
        assert self._run("import coder_eval.plugins")

    def test_allows_function_local_import_in_models(self):
        src = "def f():\n    from coder_eval.agents.registry import AgentRegistry\n    return AgentRegistry"
        assert not self._run(src)

    def test_allows_type_checking_guarded_import_in_models(self):
        src = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import coder_eval.plugins"
        assert not self._run(src)

    def test_ignores_files_outside_models(self):
        assert not self._run("from coder_eval.agents.registry import AgentRegistry", in_models=False)


@pytest.mark.lint
class TestCE018NoFinalStatusNameDenylist:
    """CE018 fires on string comparisons against FinalStatus member names."""

    @staticmethod
    def _run(src: str):
        import ast

        from tests.lint.rules.ce018_no_final_status_name_denylist import NoFinalStatusNameDenylist

        return NoFinalStatusNameDenylist("<test>").check(ast.parse(src))

    @pytest.mark.parametrize(
        "src",
        [
            's == "SUCCESS"',
            's != "ERROR"',
            '"ERROR" == s',  # reversed
            's in ("FAILURE", "TIMEOUT")',
            's not in ("TOKEN_BUDGET_EXCEEDED", "COST_BUDGET_EXCEEDED")',
            's in ("succeeded", "MAX_TURNS_EXHAUSTED")',  # tuple mixes a member name in
            's in ["SUCCESS", "FAILURE"]',  # list literal
            's in {"ERROR"}',  # set literal
        ],
    )
    def test_flags_member_name_comparisons(self, src: str):
        assert self._run(src), f"expected CE018 to fire on: {src}"

    @pytest.mark.parametrize(
        "src",
        [
            'x == "succeeded"',  # a category VALUE, not a member name
            'x == "failed"',
            'x == "hello"',  # unrelated string
            'x in ("succeeded", "failed")',  # category values, not member names
            'x in ["succeeded", "failed"]',  # list of category values
            "isinstance(x, FinalStatus)",  # not a Compare against a literal
        ],
    )
    def test_ignores_non_member_comparisons(self, src: str):
        assert not self._run(src), f"expected CE018 NOT to fire on: {src}"

    def test_denylist_stays_in_sync_with_enum(self):
        """The rule's hardcoded name set must track FinalStatus (AST rules can't import it)."""
        from coder_eval.models import FinalStatus
        from tests.lint.rules.ce018_no_final_status_name_denylist import _FINAL_STATUS_NAMES

        assert {s.value for s in FinalStatus} == _FINAL_STATUS_NAMES


@pytest.mark.lint
class TestCE019TelemetryNonFatal:
    """CE019 flags unguarded telemetry public functions; allows guarded ones."""

    @staticmethod
    def _run(src: str, *, in_telemetry: bool = True):
        import ast

        from tests.lint.rules.ce019_telemetry_non_fatal import TelemetryNonFatal

        path = "src/coder_eval/telemetry.py" if in_telemetry else "src/coder_eval/orchestrator.py"
        return TelemetryNonFatal(path).check(ast.parse(src))

    def test_flags_unguarded_public_function(self):
        src = "def track_event(name):\n    do_work()\n    more_work()"
        assert self._run(src)

    def test_allows_guarded_function(self):
        src = "def track_event(name):\n    try:\n        do_work()\n    except Exception:\n        pass"
        assert not self._run(src)

    def test_allows_bare_except(self):
        src = "def flush_telemetry():\n    try:\n        do_work()\n    except:\n        pass"
        assert not self._run(src)

    def test_flags_narrow_handler(self):
        # A narrow `except ValueError` is not broad → must be flagged.
        src = "def track_event(name):\n    try:\n        do_work()\n    except ValueError:\n        pass"
        assert self._run(src)

    def test_flags_try_without_except(self):
        # try/finally with no except handler → must be flagged.
        src = "def track_event(name):\n    try:\n        do_work()\n    finally:\n        cleanup()"
        assert self._run(src)

    def test_flags_unguarded_async_function(self):
        # The invariant must hold for async defs too (rule must not be defeatable
        # by converting a function to `async def`).
        src = "async def track_event(name):\n    do_work()"
        assert self._run(src)

    def test_allows_leading_docstring_global_and_guards(self):
        src = (
            "def init_telemetry(v):\n"
            '    """doc."""\n'
            "    global x\n"
            "    if x is None:\n"
            "        return\n"
            "    try:\n"
            "        do_work()\n"
            "    except Exception:\n"
            "        pass"
        )
        assert not self._run(src)

    def test_ignores_private_helpers_and_decorator(self):
        # _coerce_props / track_command are out of scope (not in the allowlist).
        assert not self._run("def _coerce_props(p):\n    return p")
        assert not self._run("def track_command(name):\n    return name")

    def test_ignores_non_telemetry_files(self):
        src = "def track_event(name):\n    do_work()"
        assert not self._run(src, in_telemetry=False)


@pytest.mark.lint
class TestCE020NoSdkTypedBaseAgentFields:
    """CE020 flags claude_agent_sdk-typed fields on BaseAgentConfig; allows them elsewhere."""

    @staticmethod
    def _run(src: str, *, in_target: bool = True):
        import ast

        from tests.lint.rules.ce020_no_sdk_typed_base_agent_fields import NoSdkTypedBaseAgentFields

        path = "src/coder_eval/models/agent_config.py" if in_target else "src/coder_eval/models/other.py"
        return NoSdkTypedBaseAgentFields(path).check(ast.parse(src))

    def test_flags_sdk_typed_field_on_base(self):
        src = (
            "from claude_agent_sdk import SettingSource\n"
            "class BaseAgentConfig:\n"
            "    setting_sources: list[SettingSource] | None = None\n"
        )
        assert self._run(src)

    def test_flags_aliased_sdk_typed_field_on_base(self):
        src = (
            "from claude_agent_sdk import SdkPluginConfig as P\n"
            "class BaseAgentConfig:\n"
            "    plugins: list[P] | None = None\n"
        )
        assert self._run(src)

    def test_allows_local_typed_field_on_base(self):
        src = (
            "from claude_agent_sdk import ClaudeAgentOptions\n"
            "_FIELDS = ClaudeAgentOptions\n"  # module-level use — not flagged
            "class BaseAgentConfig:\n"
            "    plugins: list[LocalPluginConfig] | None = None\n"
        )
        assert not self._run(src)

    def test_flags_submodule_import_field_on_base(self):
        src = (
            "from claude_agent_sdk.types import SettingSource\n"
            "class BaseAgentConfig:\n"
            "    setting_sources: list[SettingSource] | None = None\n"
        )
        assert self._run(src)

    def test_flags_module_attribute_field_on_base(self):
        src = (
            "import claude_agent_sdk as sdk\n"
            "class BaseAgentConfig:\n"
            "    setting_sources: list[sdk.SettingSource] | None = None\n"
        )
        assert self._run(src)

    def test_ignores_unrelated_lookalike_module(self):
        src = (
            "from claude_agent_sdkx import SettingSource\n"  # not the SDK
            "class BaseAgentConfig:\n"
            "    setting_sources: list[SettingSource] | None = None\n"
        )
        assert not self._run(src)

    def test_allows_sdk_typed_field_on_subclass(self):
        src = (
            "from claude_agent_sdk import SettingSource\n"
            "class ClaudeCodeAgentConfig:\n"
            "    setting_sources: list[SettingSource] | None = None\n"
        )
        assert not self._run(src)

    def test_ignores_files_outside_target(self):
        src = (
            "from claude_agent_sdk import SettingSource\n"
            "class BaseAgentConfig:\n"
            "    setting_sources: list[SettingSource] | None = None\n"
        )
        assert not self._run(src, in_target=False)

    def test_no_violations_on_real_agent_config(self):
        """Phase 1 cleanup satisfies CE020: the real module has zero SDK-typed base fields."""
        from tests.lint.rules.ce020_no_sdk_typed_base_agent_fields import NoSdkTypedBaseAgentFields

        agent_config = SRC / "coder_eval" / "models" / "agent_config.py"
        assert not check_paths([agent_config], rules=[NoSdkTypedBaseAgentFields])


@pytest.mark.lint
def test_rule_ids_unique() -> None:
    """No two lint rules may share a CE id (anti-shadow: a noqa keys on the id).

    Mirrors the AgentRegistry / register_pricing anti-shadow invariant. pytest
    silently auto-suffixes duplicate parametrize ids, so without this a duplicate
    CE number (e.g. two in-flight branches claiming the next number) would not
    fail the suite on its own.
    """
    ids = [r.id for r in ALL_RULES]
    assert len(set(ids)) == len(ids), f"duplicate CE rule id(s): {sorted({i for i in ids if ids.count(i) > 1})}"


@pytest.mark.lint
class TestCE021GuardedEvaluationResultParse:
    """CE021 flags unguarded EvaluationResult.model_validate_json; allows guarded ones."""

    @staticmethod
    def _run(src: str):
        import ast

        from tests.lint.rules.ce021_guarded_evaluationresult_parse import GuardedEvaluationResultParse

        return GuardedEvaluationResultParse("<test>").check(ast.parse(src))

    def test_flags_unguarded_call(self):
        assert self._run("result = EvaluationResult.model_validate_json(text)")

    def test_allows_guarded_by_value_error(self):
        src = "try:\n    r = EvaluationResult.model_validate_json(text)\nexcept ValueError:\n    pass"
        assert not self._run(src)

    def test_allows_guarded_by_exception(self):
        src = "try:\n    r = EvaluationResult.model_validate_json(text)\nexcept Exception:\n    pass"
        assert not self._run(src)

    def test_allows_guarded_by_bare_except(self):
        src = "try:\n    r = EvaluationResult.model_validate_json(text)\nexcept:\n    pass"
        assert not self._run(src)

    def test_allows_guarded_by_tuple_with_value_error(self):
        # recover_task_results uses `except (OSError, ValueError)` — the tuple member guards.
        src = "try:\n    r = EvaluationResult.model_validate_json(text)\nexcept (OSError, ValueError):\n    pass"
        assert not self._run(src)

    def test_flags_unrelated_handler_only(self):
        # `except OSError` does NOT catch ValidationError/JSONDecodeError → still flagged.
        src = "try:\n    r = EvaluationResult.model_validate_json(text)\nexcept OSError:\n    pass"
        assert self._run(src)

    def test_flags_call_in_finally_body(self):
        # A parse in the finally is not protected by that try's handlers → flagged.
        src = (
            "try:\n    do_work()\nexcept ValueError:\n    pass\n"
            "finally:\n    r = EvaluationResult.model_validate_json(text)"
        )
        assert self._run(src)

    def test_flags_call_in_except_body(self):
        # A parse in the except handler is not protected by that try → flagged.
        src = "try:\n    do_work()\nexcept ValueError:\n    r = EvaluationResult.model_validate_json(text)"
        assert self._run(src)

    def test_flags_call_in_else_body(self):
        # The else clause runs only after the body succeeds; an exception there
        # propagates UNCAUGHT (not protected by this try's except) → flagged.
        src = (
            "try:\n    do_work()\nexcept ValueError:\n    pass\n"
            "else:\n    r = EvaluationResult.model_validate_json(text)"
        )
        assert self._run(src)

    def test_ignores_other_models(self):
        # Narrow to EvaluationResult — other models' parses are out of scope.
        assert not self._run("r = TaskDefinition.model_validate_json(text)")

    def test_nested_try_propagates_guard(self):
        src = (
            "try:\n"
            "    try:\n"
            "        r = EvaluationResult.model_validate_json(text)\n"
            "    except OSError:\n"
            "        pass\n"
            "except ValueError:\n"
            "    pass"
        )
        # Inner body is guarded by the OUTER try's except ValueError.
        assert not self._run(src)


@pytest.mark.lint
class TestCE022SimulationDialogLoopStatementCap:
    """CE022 bounds the regrowth of the noqa'd _simulation_dialog_loop.

    The whole-tree zero-violations guarantee (the live function is at/under the cap)
    is asserted by the parametrized ``test_no_violations`` above; these pin that the
    rule actually fires on regrowth and stays narrow.
    """

    @staticmethod
    def _run(src: str, *, path: str = "src/coder_eval/orchestrator.py"):
        import ast

        from tests.lint.rules.ce022_dialog_loop_statement_cap import SimulationDialogLoopStatementCap

        return SimulationDialogLoopStatementCap(path).check(ast.parse(src))

    @staticmethod
    def _padded_loop(name: str, n_statements: int) -> str:
        body = "\n".join(f"    x{i} = {i}" for i in range(n_statements))
        return f"async def {name}(self, initial_prompt, sandbox_dir):\n{body}"

    def test_flags_oversized_dialog_loop(self):
        """A _simulation_dialog_loop padded well past the cap fires exactly once."""
        violations = self._run(self._padded_loop("_simulation_dialog_loop", 200))
        assert len(violations) == 1
        assert violations[0].rule_id == "CE022"

    def test_allows_small_dialog_loop(self):
        """A short _simulation_dialog_loop body is under the cap → no violation."""
        assert not self._run("async def _simulation_dialog_loop(self, initial_prompt, sandbox_dir):\n    return True")

    def test_ignores_other_function_names(self):
        """The rule is narrow: a different oversized function is ruff's job, not CE022's."""
        assert not self._run(self._padded_loop("some_other_async_method", 200))

    def test_ignores_dialog_loop_outside_orchestrator(self):
        """File-scoped to orchestrator.py — a same-named function elsewhere is ignored."""
        assert not self._run(self._padded_loop("_simulation_dialog_loop", 200), path="src/coder_eval/other.py")

    def test_basename_match_ignores_sibling_suffix_file(self):
        """Exact-basename scoping: a sibling like x_orchestrator.py must NOT match."""
        assert not self._run(self._padded_loop("_simulation_dialog_loop", 200), path="src/coder_eval/x_orchestrator.py")

    def test_flags_oversized_sync_dialog_loop(self):
        """A future async→sync conversion must not silently drop the guard."""
        body = "\n".join(f"    x{i} = {i}" for i in range(200))
        src = f"def _simulation_dialog_loop(self, initial_prompt, sandbox_dir):\n{body}"
        assert len(self._run(src)) == 1


@pytest.mark.lint
class TestCE024DiscriminatedUnions:
    """CE024 flags bare module-level unions of same-file `type: Literal`-tagged models."""

    _TAGGED_CLASSES = (
        "from typing import Annotated, Literal, Union\n"
        "from pydantic import BaseModel, Discriminator, Field\n"
        "class A(BaseModel):\n"
        '    type: Literal["a"] = "a"\n'
        "class B(BaseModel):\n"
        '    type: Literal["b"] = "b"\n'
        "class U(BaseModel):\n"
        "    name: str\n"
        "class V(BaseModel):\n"
        "    name: str\n"
    )

    @staticmethod
    def _run(src: str, *, path: str = "src/coder_eval/models/fake.py"):
        import ast

        from tests.lint.rules.ce024_discriminated_unions import DiscriminatedUnions

        return DiscriminatedUnions(path).check(ast.parse(src))

    def test_flags_bare_union_of_tagged_classes(self):
        assert self._run(self._TAGGED_CLASSES + "X = A | B")

    def test_flags_parenthesized_multiline_union(self):
        assert self._run(self._TAGGED_CLASSES + "X = (\n    A\n    | B\n)")

    def test_flags_union_subscript_form(self):
        assert self._run(self._TAGGED_CLASSES + "X = Union[A, B]")

    def test_flags_annotated_union_without_discriminator(self):
        assert self._run(self._TAGGED_CLASSES + 'X = Annotated[A | B, Field(description="d")]')

    def test_allows_annotated_field_discriminator(self):
        assert not self._run(self._TAGGED_CLASSES + 'X = Annotated[A | B, Field(discriminator="type")]')

    def test_allows_annotated_discriminator_callable(self):
        assert not self._run(self._TAGGED_CLASSES + "X = Annotated[A | B, Discriminator(lambda v: 'a')]")

    def test_allows_union_of_untagged_classes(self):
        assert not self._run(self._TAGGED_CLASSES + "X = U | V")

    def test_allows_union_with_untagged_member(self):
        assert not self._run(self._TAGGED_CLASSES + "X = A | B | U")

    def test_allows_optional_scalar_union(self):
        assert not self._run(self._TAGGED_CLASSES + "X = A | None")

    def test_allows_imported_member_union(self):
        # C is not defined in this file — same-file conservatism.
        assert not self._run(self._TAGGED_CLASSES + "X = A | C")

    def test_ignores_files_outside_models(self):
        assert not self._run(self._TAGGED_CLASSES + "X = A | B", path="src/coder_eval/orchestration/fake.py")

    def test_flags_pep695_type_alias(self):
        # `type X = A | B` is the prevailing alias style in models/ (e.g. agent_config.py).
        assert self._run(self._TAGGED_CLASSES + "type X = A | B")

    def test_allows_pep695_type_alias_with_discriminator(self):
        assert not self._run(self._TAGGED_CLASSES + 'type X = Annotated[A | B, Field(discriminator="type")]')

    def test_flags_annassign_union(self):
        assert self._run(self._TAGGED_CLASSES + "X: object = A | B")


@pytest.mark.lint
class TestCE025LiveVerdictConsistency:
    """CE025: a criterion type's ``LiveSuccessCriterion`` subclassing (models/criteria.py)
    and its checker's ``live_verdict`` override (criteria/) must agree.

    Whole-tree / registry-based (like CE027-31), not a per-file AST rule: the
    invariant spans two separate class hierarchies (the criterion model in
    ``models/criteria.py`` and its checker in ``criteria/``) linked only via the
    shared ``type`` discriminator string through ``CriterionRegistry``, so it
    cannot be checked by looking at one file's AST in isolation.

    A criterion model that is a ``LiveSuccessCriterion`` subclass without a
    ``live_verdict`` override on its checker arms a criterion whose base
    ``live_verdict`` always returns ``"undecided"`` (a silent dead arm); a
    checker overriding ``live_verdict`` whose criterion model is NOT a
    ``LiveSuccessCriterion`` writes decision logic the arming path
    (``validate_early_stop`` gates on ``isinstance(c, LiveSuccessCriterion)``)
    can never reach.
    """

    @staticmethod
    def _type_to_model() -> dict[str, type]:
        from typing import Annotated, get_args, get_origin

        from coder_eval.models import SuccessCriterion

        assert get_origin(SuccessCriterion) is Annotated
        inner, *_ = get_args(SuccessCriterion)
        return {model.model_fields["type"].default: model for model in get_args(inner)}

    @staticmethod
    def _find_violations(pairs: dict[str, tuple[type, type]]) -> list[str]:
        """Shared checker-vs-model pairing logic, driven by an explicit
        ``{criterion_type: (checker_cls, model_cls)}`` mapping so both the real
        registry and synthetic fixtures can exercise it identically."""
        from coder_eval.criteria.base import BaseCriterion
        from coder_eval.models import LiveSuccessCriterion

        violations = []
        for criterion_type, (checker_cls, model) in pairs.items():
            overrides_live_verdict = checker_cls.live_verdict is not BaseCriterion.live_verdict
            is_live_model = issubclass(model, LiveSuccessCriterion)
            if is_live_model and not overrides_live_verdict:
                violations.append(
                    f"{model.__name__} ({criterion_type!r}) is a LiveSuccessCriterion but its checker "
                    f"{checker_cls.__name__} does not override live_verdict — a dead arm."
                )
            elif overrides_live_verdict and not is_live_model:
                violations.append(
                    f"{checker_cls.__name__} ({criterion_type!r}) overrides live_verdict but its criterion "
                    f"model {model.__name__} is not a LiveSuccessCriterion — unreachable decision logic."
                )
        return violations

    def test_real_criteria_tree_is_clean(self) -> None:
        from coder_eval.criteria import CriterionRegistry, init_criteria

        init_criteria(validate=False)
        pairs = {
            criterion_type: (CriterionRegistry.get_checker(criterion_type), model)
            for criterion_type, model in self._type_to_model().items()
        }
        assert not self._find_violations(pairs)

    def test_detects_live_model_with_no_live_verdict_override(self) -> None:
        # A LiveSuccessCriterion subclass whose checker does NOT override
        # live_verdict — the dead-arm branch.
        from coder_eval.criteria.base import BaseCriterion
        from coder_eval.models import LiveSuccessCriterion

        class _FakeLiveModel(LiveSuccessCriterion):
            def live_decidable_polarities(self):
                return frozenset({"pass"})

        class _FakeCheckerNoOverride(BaseCriterion):
            criterion_type = "fake_live_no_override"

            def _check_impl(self, criterion, sandbox, *, turn_records=None, context=None):
                raise NotImplementedError

        violations = self._find_violations({"fake_live_no_override": (_FakeCheckerNoOverride, _FakeLiveModel)})
        assert violations
        assert "dead arm" in violations[0]

    def test_detects_live_verdict_override_on_non_live_model(self) -> None:
        # A checker overriding live_verdict whose criterion model is a plain
        # BaseSuccessCriterion, not LiveSuccessCriterion — the unreachable
        # decision-logic branch.
        from coder_eval.criteria.base import BaseCriterion, LiveVerdict
        from coder_eval.models import BaseSuccessCriterion

        class _FakeNonLiveModel(BaseSuccessCriterion):
            type: str = "fake_non_live_override"

        class _FakeCheckerOverrides(BaseCriterion):
            criterion_type = "fake_non_live_override"

            def _check_impl(self, criterion, sandbox, *, turn_records=None, context=None):
                raise NotImplementedError

            def live_verdict(self, criterion, turn_records) -> LiveVerdict:
                return "undecided"

        violations = self._find_violations({"fake_non_live_override": (_FakeCheckerOverrides, _FakeNonLiveModel)})
        assert violations
        assert "unreachable" in violations[0]


@pytest.mark.lint
class TestCE009YamlModelsForbidExtras:
    """CE009 fires on non-compliant BaseModel classes in every scoped module."""

    _VIOLATING = "from pydantic import BaseModel\nclass Broken(BaseModel):\n    name: str\n"
    _COMPLIANT = (
        "from pydantic import BaseModel, ConfigDict\n"
        "class Fine(BaseModel):\n"
        '    model_config = ConfigDict(extra="forbid")\n'
        "    name: str\n"
    )

    @staticmethod
    def _run(src: str, path: str):
        import ast

        from tests.lint.rules.yaml_models_forbid_extras import YamlModelsForbidExtras

        return YamlModelsForbidExtras(path).check(ast.parse(src))

    def test_scoped_paths_all_activate(self):
        # A typo'd _SCOPED_PATHS entry would silently disable enforcement for
        # that module while the zero-violation sweep stays green — pin each one.
        from tests.lint.rules.yaml_models_forbid_extras import _SCOPED_PATHS

        assert len(_SCOPED_PATHS) == 8
        for path in _SCOPED_PATHS:
            assert self._run(self._VIOLATING, path), f"CE009 did not fire on scoped path {path}"

    def test_compliant_class_not_flagged(self):
        assert not self._run(self._COMPLIANT, "src/coder_eval/models/tasks.py")

    def test_exempt_modules_not_scoped(self):
        for path in ("src/coder_eval/models/results.py", "src/coder_eval/models/telemetry.py"):
            assert not self._run(self._VIOLATING, path)


@pytest.mark.lint
class TestCE027DocEnvVarParity:
    """CE027 — documented framework env-var assignments must be backed by a
    real consumer (a Settings field/alias or an os.getenv read in src/).

    `Settings` sets no `env_prefix` and uses `extra="ignore"`, so a documented
    `NAME=value` whose name matches no field is silently dropped at runtime — the
    `CODER_EVAL_API_BACKEND` (real field: `API_BACKEND`) doc bug. Scans real
    Markdown/YAML surfaces, so it lives here rather than in the AST-only runner.
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_repo_docs_have_no_unbacked_env_vars(self):
        from tests.lint.doc_env_parity import default_doc_paths, find_unbacked_env_vars

        findings = find_unbacked_env_vars(default_doc_paths(self.REPO_ROOT), self.REPO_ROOT / "src")
        assert not findings, (
            "\nDocumented framework env-var assignment(s) that no Settings field/alias or "
            "src/ reference backs — they are silently dropped at runtime (Settings uses "
            'extra="ignore"). Fix the spelling to a real env name, or add the consumer:\n\n'
            + "\n".join(f"  {path}: {', '.join(names)}" for path, names in sorted(findings.items()))
        )

    def test_catches_the_coder_eval_api_backend_shadow(self):
        # The exact regression: a CODER_EVAL_-prefixed spelling of a real field.
        from tests.lint.doc_env_parity import scan_doc_env_assignments, settings_env_names, src_env_literals

        valid = settings_env_names() | src_env_literals(self.REPO_ROOT / "src")
        found = scan_doc_env_assignments("      CODER_EVAL_API_BACKEND=bedrock\n")
        assert "CODER_EVAL_API_BACKEND" in found
        assert "CODER_EVAL_API_BACKEND" not in valid  # would be flagged

    def test_real_backend_field_is_backed(self):
        from tests.lint.doc_env_parity import settings_env_names

        assert "API_BACKEND" in settings_env_names()

    @pytest.mark.parametrize(
        "line",
        [
            "AWS_BEARER_TOKEN_BEDROCK=${{ secrets.BEDROCK_TOKEN }}",  # secret RHS, not an assignment of BEDROCK_TOKEN
            "[Codex Agent Guide](docs/CODEX_AGENT_GUIDE.md)",  # markdown link, not an assignment
            'pattern: "^API_KEY = \\"\\\\w+\\""',  # regex example with a space before '='
            "the CODEX_MODEL setting selects the model",  # bare prose mention, not an assignment
            "X-API_KEY=v",  # hyphenated token — prefix embedded, not a standalone name
            "dir/API_THING=v",  # path segment — prefix embedded
            "http://API_HOST=1",  # URL segment — prefix embedded
        ],
    )
    def test_non_assignment_shapes_are_not_flagged(self, line: str):
        from tests.lint.doc_env_parity import scan_doc_env_assignments, settings_env_names, src_env_literals

        valid = settings_env_names() | src_env_literals(self.REPO_ROOT / "src")
        unbacked = [t for t in scan_doc_env_assignments(line) if t not in valid]
        assert unbacked == [], f"false positive on non-assignment shape: {unbacked}"

    def test_name_side_of_env_value_literal_counts_as_backed(self):
        # `CODER_EVAL_IN_CONTAINER` reaches src only through the named constant
        # `models/container_paths.py::IN_CONTAINER_ENV` -- both the docker
        # `--env f"{IN_CONTAINER_ENV}=1"` writer and the four `os.environ.get`
        # gates spell it that way. A scanner seeing only literals would call the
        # repo's own gate unbacked and push the author to paste the literal back.
        from tests.lint.doc_env_parity import src_env_literals

        names = src_env_literals(self.REPO_ROOT / "src")
        assert "CODER_EVAL_IN_CONTAINER" in names

    def test_a_constant_is_backed_only_when_something_reads_it(self, tmp_path: Path):
        # The constant indirection must not weaken the rule: resolution is
        # two-step, so a defined-but-unread constant stays unbacked exactly as a
        # bare literal does.
        from tests.lint.doc_env_parity import src_env_literals

        (tmp_path / "defs.py").write_text(
            'READ_ENV = "CODER_EVAL_READ"\nUNREAD_ENV = "CODER_EVAL_UNREAD"\n', encoding="utf-8"
        )
        (tmp_path / "use.py").write_text("import os\nx = os.environ.get(READ_ENV)\n", encoding="utf-8")
        names = src_env_literals(tmp_path)
        assert "CODER_EVAL_READ" in names
        assert "CODER_EVAL_UNREAD" not in names

    def test_src_scan_counts_a_hook_env_mapping_read_of_a_constant(self, tmp_path: Path):
        from tests.lint.doc_env_parity import src_env_literals

        (tmp_path / "m.py").write_text(
            'HOOK_ENV = "CODER_EVAL_HOOK"\ndef f(env):\n    return env.get(HOOK_ENV, "")\n', encoding="utf-8"
        )
        assert "CODER_EVAL_HOOK" in src_env_literals(tmp_path)

    def test_src_scan_requires_a_real_consumer_not_any_literal(self, tmp_path: Path):
        # A bare uppercase constant that no code reads must NOT count as "backed",
        # or it could silently mask a documented-but-unconsumed assignment.
        from tests.lint.doc_env_parity import src_env_literals

        (tmp_path / "m.py").write_text(
            'CONST = "CODER_EVAL_BOGUS"\nx = os.getenv("CODER_EVAL_REAL")\n', encoding="utf-8"
        )
        names = src_env_literals(tmp_path)
        assert "CODER_EVAL_REAL" in names  # a genuine os.getenv read is backed
        assert "CODER_EVAL_BOGUS" not in names  # a bare constant is not


@pytest.mark.lint
class TestCE029DocYamlExamples:
    """CE029 — self-contained YAML examples in the docs must validate.

    Scans real Markdown, so it lives here rather than in the AST-only runner.

    Rationale: .claude/notes/lint-rules.md § CE029
    """

    REPO_ROOT = Path(__file__).parent.parent

    @staticmethod
    def _check(text: str) -> str | None:
        from tests.lint.doc_examples import extract_yaml_blocks, validate_block

        blocks = extract_yaml_blocks(Path("doc.md"), text)
        assert len(blocks) == 1, f"expected exactly one yaml block, got {len(blocks)}"
        return validate_block(blocks[0])

    _VALID_TASK = """```yaml
task_id: "demo"
description: "A demo task"
initial_prompt: "Write hello.py"
success_criteria:
  - type: "file_exists"
    path: "hello.py"
    description: "hello.py exists"
```
"""

    def test_repo_doc_examples_validate(self):
        from tests.lint.doc_examples import default_doc_paths, find_invalid_doc_examples

        findings = find_invalid_doc_examples(default_doc_paths(self.REPO_ROOT))
        assert not findings, (
            "\nSelf-contained YAML example(s) in the docs that do not validate against their "
            "model — a reader who copy-pastes this hits a ValidationError. Fix the example, or "
            f"mark the block with `{'<!-- lint-skip: doc-yaml -->'}` if it is intentionally partial:\n\n"
            + "\n".join(f"  {path}:\n    " + "\n    ".join(errs) for path, errs in sorted(findings.items()))
        )

    def test_valid_task_block_passes(self):
        assert self._check(self._VALID_TASK) is None

    def test_catches_the_prompt_mutations_regression(self):
        # The exact historical bug this rule exists for: `text:` where the
        # PromptSuffix field is `content:` (every mutation model forbids extras).
        finding = self._check(
            """```yaml
experiment_id: prompt-phrasing
description: "Terse vs. detailed"
variants:
  - variant_id: terse
  - variant_id: detailed
    prompt_mutations:
      - type: suffix
        text: "Think step by step."
```
"""
        )
        assert finding is not None
        assert "content" in finding

    def test_schematic_placeholder_blocks_are_skipped(self):
        # The task guide's overview block deliberately writes `agent: { ... }`.
        assert (
            self._check(
                """```yaml
task_id: "my_task"
description: "What this task tests"
initial_prompt: "Instructions..."
agent: { ... }
success_criteria: [ ... ]
```
"""
            )
            is None
        )

    def test_fragment_blocks_are_not_validated(self):
        # A bare criteria list is illustrative, not a document. Validating it
        # would flag most blocks in the docs and get the rule deleted.
        assert (
            self._check(
                """```yaml
success_criteria:
  - type: "file_exists"
    path: "app.py"
```
"""
            )
            is None
        )

    def test_lint_skip_marker_is_honored(self):
        from tests.lint.doc_examples import SKIP_MARKER

        broken = self._VALID_TASK.replace('  - type: "file_exists"', "  - type: no_such_criterion")
        assert self._check(broken) is not None, "control: the block must fail without the marker"
        assert self._check(f"{SKIP_MARKER}\n\n{broken}") is None

    def test_non_yaml_fences_are_ignored(self):
        from tests.lint.doc_examples import extract_yaml_blocks

        text = '```json\n{"task_id": 1}\n```\n\n```bash\ncoder-eval run\n```\n'
        assert extract_yaml_blocks(Path("doc.md"), text) == []

    def test_info_string_attributes_are_still_captured(self):
        # mkdocs-material allows ```yaml title="x"; such a block must not be
        # silently skipped, or a broken example there escapes the rule.
        from tests.lint.doc_examples import extract_yaml_blocks

        text = '```yaml title="task.yaml"\ntask_id: 1\n```\n'
        blocks = extract_yaml_blocks(Path("doc.md"), text)
        assert len(blocks) == 1

    def test_valid_experiment_block_passes(self):
        assert (
            self._check(
                """```yaml
experiment_id: demo-experiment
description: "A demo experiment"
variants:
  - variant_id: baseline
  - variant_id: treatment
    agent:
      model: claude-sonnet-4-6
```
"""
            )
            is None
        )


@pytest.mark.lint
class TestCE030DocSchemaParity:
    """CE030 — a registered model's fields must be documented or exempted with a reason.

    Every P0/P1 defect in the docs overhaul was an undocumented user-facing
    field. This gate makes that recurrence impossible for a small, explicit
    registry of models: adding a field forces a doc update or a reasoned
    EXEMPT entry. Scans real Markdown, so it lives here, not in the AST runner.
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_registered_models_are_fully_documented(self):
        from tests.lint.doc_schema_parity import find_undocumented_fields

        findings = find_undocumented_fields(self.REPO_ROOT)
        assert not findings, (
            "\nRegistered model field(s) documented nowhere in their doc page (and not EXEMPT) — "
            "document them (mention the field name as `inline code`) or add an EXEMPT entry with a "
            "reason in tests/lint/doc_schema_parity.py:\n\n"
            + "\n".join(f"  {model}: {', '.join(fields)}" for model, fields in sorted(findings.items()))
        )

    def test_exempt_fields_carry_a_reason(self):
        from tests.lint.doc_schema_parity import EXEMPT

        for model_name, fields in EXEMPT.items():
            for field_name, reason in fields.items():
                assert reason and reason.strip(), f"EXEMPT[{model_name}][{field_name}] has an empty reason"

    def test_exemptions_reference_real_fields(self):
        # An exemption left behind after a field rename would silently mask a
        # real undocumented field. Pin every exempt name to a real model field.
        from tests.lint.doc_schema_parity import DOCUMENTED_MODELS, EXEMPT

        by_name = {m.__name__: m for m, _ in DOCUMENTED_MODELS}
        for model_name, fields in EXEMPT.items():
            assert model_name in by_name, f"EXEMPT names unknown model {model_name!r}"
            real = set(by_name[model_name].model_fields)
            for field_name in fields:
                assert field_name in real, f"EXEMPT[{model_name}] names non-field {field_name!r}"

    def test_claude_md_names_every_registered_model(self):
        """CLAUDE.md carries a prose copy of the CE030 registry, and it had already
        gone stale (four names after a sixth was registered).

        Nothing sensed it, because CE030 checks model FIELDS against a doc page, not
        its own registry against CLAUDE.md. A prose copy of a registry with no sensor
        decays silently, which is the whole failure class CE030 exists for.
        """
        from tests.lint.doc_schema_parity import DOCUMENTED_MODELS

        text = (self.REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        sentence = next(
            (line for line in text.splitlines() if "models CE030 tracks" in line),
            None,
        )
        assert sentence, "CLAUDE.md no longer describes CE030's tracked models; update this test"
        for model, _ in DOCUMENTED_MODELS:
            assert f"`{model.__name__}`" in sentence, (
                f"CLAUDE.md's CE030 list omits {model.__name__}, which is registered in tests/lint/doc_schema_parity.py"
            )

    def test_record_cli_models_are_registered_for_doc_parity(self):
        """A future trim of the registry must fail rather than silently drop coverage.

        `RecordedCli` / `CliResponse` are the `record_cli` authoring surface -- the
        fields a task author writes by hand -- so an undocumented field on either is
        exactly the P0/P1 shape CE030 exists to catch.
        """
        from coder_eval.models import CliResponse, RecordedCli
        from tests.lint.doc_schema_parity import DOCUMENTED_MODELS

        registered = {model for model, _ in DOCUMENTED_MODELS}
        for model in (RecordedCli, CliResponse):
            assert model in registered, f"{model.__name__} is no longer registered with CE030"

    def test_detects_an_undocumented_field(self):
        from pydantic import BaseModel, Field

        from tests.lint.doc_schema_parity import undocumented_fields

        class Synthetic(BaseModel):
            documented: str = Field(default="")
            undocumented: str = Field(default="")

        doc = "The `documented` field is described here."
        assert undocumented_fields(Synthetic, doc, {}) == ["undocumented"]

    def test_inline_code_match_only(self):
        # A field mentioned in prose without backticks does NOT count as documented.
        from pydantic import BaseModel, Field

        from tests.lint.doc_schema_parity import undocumented_fields

        class Synthetic(BaseModel):
            widget: str = Field(default="")

        assert undocumented_fields(Synthetic, "The widget setting is great.", {}) == ["widget"]
        assert undocumented_fields(Synthetic, "The `widget` setting is great.", {}) == []

    def test_exempt_field_is_not_reported(self):
        from pydantic import BaseModel, Field

        from tests.lint.doc_schema_parity import undocumented_fields

        class Synthetic(BaseModel):
            internal: str = Field(default="")

        assert undocumented_fields(Synthetic, "", {"internal": "set by the framework"}) == []

    def test_missing_doc_file_fails_loudly(self):
        # A moved/renamed doc must fail the gate, not vacuously pass. The
        # integration wrapper maps a missing file to "" → every field reported.
        from tests.lint.doc_schema_parity import find_undocumented_fields

        findings = find_undocumented_fields(self.REPO_ROOT / "no_such_dir")
        assert findings, "a missing doc file must surface every field, not return empty"
        assert any("RunLimits" in key for key in findings)


@pytest.mark.lint
class TestCE028DocIndexParity:
    """CE028 — the flat index surfaces (README, docs/index.md, docs/llms.txt) are
    generated from the mkdocs nav + extra.docs_index; disk must match.

    Also enforces the invariants the render depends on: nav<->blurb bijection,
    every published docs/ page is in the nav, and the hand-written tutorials
    table stays in parity with the nav. Reasons over Markdown/YAML, so it lives
    here rather than in the AST runner.
    """

    REPO_ROOT = Path(__file__).parent.parent

    @property
    def _nav(self):
        from tests.lint.doc_indexes import load_nav

        return load_nav(self.REPO_ROOT / "mkdocs.yml")

    @property
    def _blurbs(self):
        from tests.lint.doc_indexes import load_blurbs

        return load_blurbs(self.REPO_ROOT / "mkdocs.yml")

    def test_repo_indexes_match_generated_output(self):
        from tests.lint.doc_indexes import check

        findings = check(self.REPO_ROOT)
        assert not findings, (
            "\nGenerated index surface(s) drifted from the mkdocs nav — run `make docs-indexes` "
            "to regenerate:\n\n" + "\n\n".join(f"{path}:\n{diff}" for path, diff in sorted(findings.items()))
        )

    def test_every_nav_page_has_a_blurb(self):
        from tests.lint.doc_indexes import missing_blurbs

        missing = missing_blurbs(self._nav, self._blurbs)
        assert not missing, f"nav pages without an extra.docs_index blurb (tutorial leaves exempt): {missing}"

    def test_no_orphan_blurbs(self):
        from tests.lint.doc_indexes import orphan_blurbs

        orphans = orphan_blurbs(self._nav, self._blurbs)
        assert not orphans, f"extra.docs_index blurbs with no matching nav page: {orphans}"

    def test_every_published_doc_is_in_the_nav(self):
        from tests.lint.doc_indexes import docs_missing_from_nav

        missing = docs_missing_from_nav(self.REPO_ROOT, self._nav)
        assert not missing, f"published docs/ pages absent from the nav (add to nav or the exclusion set): {missing}"

    def test_tutorials_table_matches_nav(self):
        from tests.lint.doc_indexes import tutorials_table_drift

        drift = tutorials_table_drift(self.REPO_ROOT, self._nav)
        assert drift is None, drift

    def test_real_mkdocs_yaml_parses_despite_env_tag(self):
        # The real mkdocs.yml carries `!ENV [CI, false]`; load_nav must tolerate it.
        nav = self._nav
        assert any(p.doc == "index.md" for p in nav)
        assert any(p.doc == "DIALOG_MODE.md" for p in nav)

    def test_nav_loader_does_not_mutate_global_safeloader(self):
        import yaml

        from tests.lint.doc_indexes import load_nav

        load_nav(self.REPO_ROOT / "mkdocs.yml")
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load("x: !ENV [A, b]")

    def test_python_object_tags_are_still_rejected(self):
        import yaml

        from tests.lint.doc_indexes import load_nav

        # Prove the private loader stays safe_load-equivalent for object construction.
        load_nav(self.REPO_ROOT / "mkdocs.yml")

        class _Probe(yaml.SafeLoader):
            pass

        _Probe.add_multi_constructor("!", lambda loader, suffix, node: None)
        with pytest.raises(yaml.constructor.ConstructorError):
            yaml.load("x: !!python/object/apply:os.system ['echo hi']", Loader=_Probe)

    @pytest.mark.parametrize(
        ("doc", "route"),
        [
            ("index.md", "/docs"),
            ("USER_GUIDE.md", "/docs/user-guide"),
            ("agents/CLAUDE_CODE.md", "/docs/agents/claude-code"),
            ("tutorials/README.md", "/docs/tutorials"),
        ],
    )
    def test_route_for_known_shapes(self, doc: str, route: str):
        from tests.lint.doc_indexes import route_for

        assert route_for(doc) == route

    def test_write_is_idempotent(self, tmp_path: Path):
        import shutil

        from tests.lint.doc_indexes import check, write

        # Copy the pieces write() touches into a scratch tree so the live repo is untouched.
        (tmp_path / "docs").mkdir()
        shutil.copy(self.REPO_ROOT / "mkdocs.yml", tmp_path / "mkdocs.yml")
        for rel in ("README.md", "docs/index.md", "docs/llms.txt", "docs/tutorials/README.md"):
            dest = tmp_path / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.REPO_ROOT / rel, dest)

        write(tmp_path)
        first = (tmp_path / "README.md").read_text(encoding="utf-8")
        write(tmp_path)
        assert (tmp_path / "README.md").read_text(encoding="utf-8") == first
        assert check(tmp_path) == {}

    def test_missing_marker_raises_clear_error(self):
        from tests.lint.doc_indexes import _replace_between

        with pytest.raises(ValueError, match="marker pair"):
            _replace_between("no markers here", "<!-- start -->", "<!-- end -->", "body")

    def test_drift_is_detected(self, tmp_path: Path):
        # A hand-edit between the markers must be reported by check().
        import shutil

        from tests.lint.doc_indexes import check

        (tmp_path / "docs").mkdir()
        shutil.copy(self.REPO_ROOT / "mkdocs.yml", tmp_path / "mkdocs.yml")
        for rel in ("README.md", "docs/index.md", "docs/llms.txt", "docs/tutorials/README.md"):
            dest = tmp_path / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.REPO_ROOT / rel, dest)

        readme = tmp_path / "README.md"
        text = readme.read_text(encoding="utf-8")
        readme.write_text(text.replace("| [User Guide]", "| [Tampered Guide]"), encoding="utf-8")
        findings = check(tmp_path)
        assert str(readme) in findings


# The Claude Code plugin's skills, resolved at collection time so every skill is
# parametrized into the frontmatter / path-containment guards below automatically.
PLUGIN_ROOT = Path(__file__).parent.parent / "plugins" / "coder-eval"
PLUGIN_SKILLS = sorted(PLUGIN_ROOT.glob("skills/*/SKILL.md"))

# Every text file the plugin ships, not just its skills: a bundled reference is
# copied to the same parentless cache directory and so carries the identical
# runtime-path constraint. Extension-filtered rather than read-and-hope, so a
# future binary asset is skipped instead of crashing the guard.
PLUGIN_TEXT_FILES = sorted(
    p for p in PLUGIN_ROOT.rglob("*") if p.is_file() and p.suffix in {".md", ".yaml", ".yml", ".json", ".jsonl"}
)

# Skills that shell out to the `coder-eval` CLI and must therefore preflight
# `coder-eval --version`. Both READMEs describe this behaviour, so it needs pinning:
# `task` shipped without the check while running `coder-eval plan` AND `coder-eval run`,
# which handed a first-run user a bare `command not found` only after writing N files.
# `analyze` reads a finished run directory, `ci` only emits a workflow, and `lint-tasks`
# has no `Bash` at all (the `coder-eval plan` in its report is a suggestion to the user,
# not a command it runs) — so none of those three needs the CLI.
SKILLS_REQUIRING_THE_CLI = {"init", "check-skill", "task"}

# The skills that read the shared task-quality rubric. A rubric no skill reads is
# dead weight; a reader that stops reading it has silently forked the rubric.
RUBRIC_READERS = {"task", "lint-tasks", "init"}

# Whether each skill must locate a repository's eval tree before it can do anything.
# A hardcoded guess (`runs/latest`, `tasks/`) is wrong in any repository that names or
# nests the tree differently, so the policy lives once in reference/repo-layout.md. A
# mapping rather than a set, mirroring SKILL_DISABLE_MODEL_INVOCATION: a new skill has
# to state whether it needs discovery instead of defaulting to "no". `False` is a
# legitimate answer, but it has to be written down.
SKILL_NEEDS_EVAL_ROOT_DISCOVERY = {
    "analyze": True,
    "ci": True,
    "init": True,
    "lint-tasks": True,
    "check-skill": True,
    "task": True,
}

# Ways of naming one repository's layout as the DEFAULT. The bare paths `runs/latest`
# and `tasks/` are deliberately absent: `analyze` legitimately keeps a sentence about a
# `latest` symlink resolving, and `ci` has to show *some* glob in its snippet. What may
# not survive is a skill falling back to those paths when it was given nothing.
EVAL_ROOT_DEFAULT_PHRASINGS = (
    "default to `runs/latest`",
    "default to `tasks/`",
    "fell back to the default",
)

# Which skills are explicit-invocation only. Scaffolding a directory (`init`) or
# writing a CI workflow (`ci`) is never something to do unprompted; the rest are
# safe for the agent to reach for on its own.
SKILL_DISABLE_MODEL_INVOCATION = {
    "analyze": False,
    "ci": True,
    "init": True,
    "lint-tasks": False,
    "check-skill": False,
    "task": False,
}

# The surfaces that must name every shipped skill, so a new one cannot ship
# undocumented. Adding a surface is one edit here.
SKILL_DOC_SURFACES = ("plugins/coder-eval/README.md", "docs/PLUGIN.md", "README.md", "CLAUDE.md")

# Claude Code loads a listing of every skill's name and description into context. The
# budget scales at ~1% of the model's context window and is SHARED with every other
# skill the user has installed; on overflow, descriptions are dropped starting with
# the least-invoked. A plugin that grows its descriptions without bound quietly evicts
# the user's own skills, so this ceiling makes growth a reviewed decision. Asserted on
# the SUM, not per skill: the longest single description is ~300 against a 1,536
# per-entry truncation limit, so a per-skill cap would guard nothing.
SKILL_LISTING_BUDGET_CHARS = 1_600

# Tokens that name THIS repository's files. An installed plugin is copied to
# ~/.claude/plugins/cache/ without its parent directories, so any of these in a
# skill body is a path that does not exist at runtime. `tasks/` and
# `.claude/skills/` are deliberately absent: those are user-workspace paths the
# skills legitimately scan and scaffold.
REPO_PATH_TOKENS = ("docs/", "src/", ".claude/shared/", ".claude/commands/", "uv run", "../")


def _skill_frontmatter(path: Path) -> dict:
    """Parse a SKILL.md's YAML frontmatter block."""
    import yaml

    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} does not open with a YAML frontmatter fence"
    end = text.find("\n---\n", 3)
    assert end != -1, f"{path} opens with '---' but never closes the frontmatter fence"
    return yaml.safe_load(text[4:end])


@pytest.mark.lint
class TestPluginArtifacts:
    """The Claude Code plugin's shipped artifacts must be valid and self-contained.

    `claude plugin validate --strict` (run by the plugin-validate CI job) checks
    the manifests but NOT skill frontmatter — a SKILL.md carrying an unsupported
    `name:` plus an invented key passes it with zero warnings. These tests are
    what stand between a typo'd frontmatter key and a skill that silently never
    triggers, and between a skill body and a repo path that does not exist once
    the plugin is installed.
    """

    REPO_ROOT = Path(__file__).parent.parent
    TEMPLATES = PLUGIN_ROOT / "reference" / "templates"

    def test_activation_template_expands_to_one_task_per_row(self):
        from coder_eval.orchestration.task_loader import expand_dataset, load_task

        task, _source_yaml = load_task(self.TEMPLATES / "activation.yaml")
        rows = expand_dataset(task, self.TEMPLATES)

        assert len(rows) == 6, f"expected one task per dataset row, got {len(rows)}"
        expected = sorted(c.expected_skill for row in rows for c in row.success_criteria)  # type: ignore[attr-defined]
        assert expected == ["", "", "", "my-skill", "my-skill", "my-skill"]
        for row in rows:
            # `initial_prompt` is `str | None` (a task may use `initial_prompt_file`), so
            # narrow it — otherwise moving the template's prompt to a file turns this
            # assertion into a TypeError instead of a readable failure.
            assert row.initial_prompt and "${row." not in row.initial_prompt, (
                f"unsubstituted or missing row placeholder in {row.task_id}"
            )

    def test_activation_template_thresholds_use_real_metric_keys(self):
        from coder_eval.criteria import CriterionRegistry, init_criteria
        from coder_eval.models import ClassificationCriterionResult, SkillTriggeredCriterion
        from coder_eval.orchestration.task_loader import load_task

        task, _ = load_task(self.TEMPLATES / "activation.yaml")
        criterion = task.success_criteria[0]
        assert isinstance(criterion, SkillTriggeredCriterion)
        assert criterion.suite_thresholds, "the template must gate the suite on classification metrics"

        # Derive the available metric names by running the real aggregate, never
        # from a hardcoded list (which would re-declare the metric vocabulary).
        init_criteria(validate=False)
        checker = CriterionRegistry.get_checker("skill_triggered")()
        rows = [
            ClassificationCriterionResult(
                criterion_type="skill_triggered",
                description="d",
                score=1.0,
                observed_label=label,
                expected_label=label,
            )
            for label in ("yes", "no")
        ]
        aggregate = checker.aggregate(
            SkillTriggeredCriterion(description="d", skill_name="my-skill", expected_skill="my-skill"),
            rows,
        )
        assert aggregate is not None
        for metric in criterion.suite_thresholds:
            assert metric in aggregate.metrics, (
                f"suite_thresholds names {metric!r}, which the skill_triggered aggregate does not "
                f"emit (available: {sorted(aggregate.metrics)})"
            )

    def test_activation_template_makes_the_skill_reachable(self):
        # The suite runs in a fresh sandbox holding none of the user's files, so without a
        # plugin source the agent is never OFFERED the skill: every positive row scores 0,
        # `recall.yes` trips the template's own suite_thresholds, and Step 7 then reports
        # "the description under-claims" — a confident, entirely fabricated diagnosis of a
        # skill that was simply absent. `test_activation_template_expands_to_one_task_per_row`
        # passes either way, so this is the only thing standing between a scaffolded suite
        # and a guaranteed-meaningless number.
        from coder_eval.orchestration.task_loader import load_task

        task, _ = load_task(self.TEMPLATES / "activation.yaml")
        assert task.agent is not None and task.agent.plugins, (
            "the activation template must declare `agent.plugins` naming where the skill under "
            "test lives — without it every positive row scores 0 and the suite reports recall 0.0"
        )
        paths = [p.get("path", "") for p in task.agent.plugins]
        assert any("$" in p for p in paths), (
            f"the template's plugin path(s) {paths} should come from an environment variable — "
            "the suite is committed and re-run on other machines, so an absolute path bakes in "
            "one developer's layout"
        )

    def test_activation_rows_have_both_polarities(self):
        rows = [
            json.loads(line)
            for line in (self.TEMPLATES / "activation-rows.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        labels = {row["expected_skill"] for row in rows}
        assert any(label for label in labels), "no positive rows — recall would be undefined"
        assert "" in labels, "no distractor rows — precision is 1.0 by definition and meaningless"

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[p.parent.name for p in PLUGIN_SKILLS])
    def test_skill_md_frontmatter_is_valid(self, skill: Path):
        # `claude plugin validate --strict` does NOT check skill frontmatter, so this
        # test is the only guard against a typo'd key silently disabling a skill.
        # This set is the PLUGIN's house style, not the specification's limit — the spec
        # defines many more keys (`model`, `effort`, `context`, `agent`, `hooks`, …).
        # Keeping it narrow is deliberate: an unexplained `context: fork` or `model:` on a
        # shipped skill is exactly what should surface for review rather than pass silently.
        supported = {"description", "when_to_use", "disable-model-invocation", "allowed-tools", "disallowed-tools"}
        meta = _skill_frontmatter(skill)

        unknown = set(meta) - supported
        assert not unknown, (
            f"{skill}: frontmatter key(s) {sorted(unknown)} are outside the set this plugin "
            f"deliberately restricts itself to ({sorted(supported)}). If one is genuinely needed, "
            "add it here with a reason rather than working around it."
        )
        assert isinstance(meta.get("description"), str) and meta["description"].strip(), (
            f"{skill}: `description` must be a non-empty string — it is what the model matches on"
        )
        tools = meta.get("allowed-tools")
        if tools is not None:
            assert isinstance(tools, list), f"{skill}: `allowed-tools` must be a YAML array of bare tool names"
            for tool in tools:
                assert isinstance(tool, str) and "(" not in tool, (
                    f"{skill}: `allowed-tools` entry {tool!r} uses the scoped form from .claude/commands; "
                    "the plugin spec takes bare names like 'Bash'"
                )

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[p.parent.name for p in PLUGIN_SKILLS])
    def test_cli_driving_skills_preflight_the_version_check(self, skill: Path):
        # Both READMEs tell users that a CLI-driving skill checks `coder-eval --version`
        # and stops with an install hint. Nothing verified that, and `task` did not do it
        # while invoking the CLI twice — so a user without the CLI wrote N task files and
        # then got a bare `command not found`. Declared as a set so a skill that STOPS
        # driving the CLI has to be removed deliberately.
        has_check = "coder-eval --version" in skill.read_text(encoding="utf-8")
        if skill.parent.name in SKILLS_REQUIRING_THE_CLI:
            assert has_check, (
                f"{skill} shells out to the coder-eval CLI but never preflights "
                "`coder-eval --version` — the user learns it is missing only mid-flow"
            )
        else:
            assert not has_check, (
                f"{skill} preflights `coder-eval --version` but is not in "
                "SKILLS_REQUIRING_THE_CLI — add it there, or drop the check"
            )

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[p.parent.name for p in PLUGIN_SKILLS])
    def test_model_invocation_flags_match_the_design(self, skill: Path):
        name = skill.parent.name
        assert name in SKILL_DISABLE_MODEL_INVOCATION, (
            f"{name} is a new skill — declare whether it is explicit-invocation only in SKILL_DISABLE_MODEL_INVOCATION"
        )
        meta = _skill_frontmatter(skill)
        expected = SKILL_DISABLE_MODEL_INVOCATION[name]
        assert meta.get("disable-model-invocation", False) is expected, (
            f"{skill}: expected disable-model-invocation {expected}, got {meta.get('disable-model-invocation')!r}"
        )

    def test_every_declared_skill_ships(self):
        # The other side of SKILL_DISABLE_MODEL_INVOCATION: the per-skill tests are
        # parametrized over what is on disk, so without this a deleted skill would
        # pass everything silently.
        on_disk = {p.parent.name for p in PLUGIN_SKILLS}
        missing = sorted(set(SKILL_DISABLE_MODEL_INVOCATION) - on_disk)
        assert not missing, f"declared skill(s) with no skills/<name>/SKILL.md on disk: {missing}"

    def test_bundled_run_layout_matches_the_shared_source(self):
        # The one hand-copied file in the plugin: reference/run-layout.md mirrors
        # .claude/shared/run-layout.md verbatim, minus the pointer comment the
        # original carries on its first line. Generating one hand-written file
        # from another would add machinery without adding a source of truth, so
        # this byte-equality assert is the sensor instead.
        shared = self.REPO_ROOT / ".claude" / "shared" / "run-layout.md"
        bundled = PLUGIN_ROOT / "reference" / "run-layout.md"
        pointer, _, body = shared.read_text(encoding="utf-8").partition("\n")
        assert "plugins/coder-eval/reference/run-layout.md" in pointer, (
            f"{shared} must open with the pointer comment naming its mirror, so an editor of one "
            "file learns about the other"
        )
        assert body == bundled.read_text(encoding="utf-8"), (
            f"{bundled} drifted from {shared} — they are a verbatim mirror; copy the shared file "
            "over the bundled one (keeping the pointer comment only in the shared original)"
        )

    @pytest.mark.parametrize(
        "skill", PLUGIN_TEXT_FILES, ids=[str(p.relative_to(PLUGIN_ROOT)) for p in PLUGIN_TEXT_FILES]
    )
    def test_bundled_files_reference_no_repo_paths(self, skill: Path):
        text = skill.read_text(encoding="utf-8")
        offenders = [token for token in REPO_PATH_TOKENS if token in text]
        assert not offenders, (
            f"{skill} names this repository's path(s) {offenders} — an installed plugin is copied "
            "without its parent directories, so they do not exist at runtime. Bundle what the skill "
            "needs under plugins/coder-eval/ and address it via ${CLAUDE_PLUGIN_ROOT}."
        )

    def test_lint_tasks_skill_is_read_only(self):
        # Assert BOTH keys: assert only the allowlist and a denylist regression passes;
        # assert only the denylist and a widened allowlist (say `Bash`) passes. Neither
        # is the real guarantee, which is why the skill body carries a STANDING
        # prohibition too — per the skills spec `disallowed-tools` "clears when you send
        # your next message", and this skill's step 1 asks the user one. The frontmatter
        # covers the first turn, the prose the rest;
        # `test_lint_tasks_read_only_rule_survives_the_next_turn` guards that half.
        meta = _skill_frontmatter(PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md")

        # `and allowed` first: an ABSENT allowed-tools is the weakest state, not the
        # strongest, and an empty set would satisfy the subset check vacuously.
        allowed = set(meta.get("allowed-tools") or [])
        assert allowed and allowed <= {"Read", "Glob", "Grep"}, (
            f"lint-tasks pre-approves {sorted(allowed - {'Read', 'Glob', 'Grep'})} — an allowlist, "
            "not a denylist, so anything beyond reading breaks the advisory contract"
        )
        assert {"Write", "Edit", "NotebookEdit"} <= set(meta.get("disallowed-tools") or []), (
            "lint-tasks must name every write tool in `disallowed-tools` — that is the half "
            "that actually removes them from the pool"
        )

    def test_lint_tasks_read_only_rule_survives_the_next_turn(self):
        # The frontmatter deny is turn-scoped ("clears when you send your next message"), and
        # step 1 asks the user a question before linting a directory — so for most of a real
        # review the prose rule is the only thing enforcing read-only. Deleting it would leave
        # a skill that advertises "Read-only." in its description with nothing behind it after
        # the first reply.
        text = " ".join((PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "Never modify a file" in text, "lint-tasks lost its standing read-only prohibition"
        assert "standing, not per-turn" in text, (
            "lint-tasks no longer says its read-only rule outlives the frontmatter deny — the "
            "deny clears on the user's next message, which step 1 explicitly solicits"
        )

    def test_lint_tasks_does_not_flag_the_shipped_activation_template(self):
        # A prose sensor, guarding against deletion rather than judging quality — but it
        # covers the one interaction where two shipped skills could contradict each other:
        # the activation suite `check-skill` writes is exactly the shape a naive coverage
        # pass reads as "one criterion, no content check" and flags. The worked example is
        # in the repo (reference/templates/activation.yaml), so the carve-out cannot be
        # written vaguely: it must be structural, since the file may be renamed.
        import yaml

        text = (PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md").read_text(encoding="utf-8")
        for token in ("dataset:", "skill_triggered", "classification_match", "suite_thresholds"):
            assert token in text, (
                f"lint-tasks must name {token!r} in its activation-suite carve-out — without the "
                "structural detection it will flag the suites check-skill generates as broken"
            )
        assert "do not apply" in text, (
            "lint-tasks names the carve-out's conditions but no longer EXEMPTS anything — an "
            "inverted carve-out would keep every token above and still flag activation suites"
        )
        # The conditions must still describe the template check-skill actually copies, or the
        # carve-out has quietly stopped covering the one file it exists for.
        template = yaml.safe_load((self.TEMPLATES / "activation.yaml").read_text(encoding="utf-8"))
        assert template.get("dataset"), "the shipped activation template lost its `dataset:` block"
        types = {c.get("type") for c in template["success_criteria"]}
        assert types & {"skill_triggered", "classification_match"}, (
            f"the shipped activation template's criteria are {sorted(types)} — no longer "
            "classification-style, so lint-tasks' structural carve-out would not match it"
        )
        assert any(c.get("suite_thresholds") for c in template["success_criteria"]), (
            "the shipped activation template lost `suite_thresholds` — the carve-out's third "
            "condition no longer holds, so lint-tasks would flag the suite check-skill writes"
        )

    def test_skill_listing_budget_is_bounded(self):
        # See SKILL_LISTING_BUDGET_CHARS for why a plugin should self-limit here.
        # Filesystem-derived: no hardcoded skill names, no per-skill numbers.
        per_skill: dict[str, int] = {}
        for path in PLUGIN_SKILLS:
            meta = _skill_frontmatter(path)
            per_skill[path.parent.name] = len(meta.get("description") or "") + len(meta.get("when_to_use") or "")
        total = sum(per_skill.values())
        assert total <= SKILL_LISTING_BUDGET_CHARS, (
            f"the plugin's skill descriptions total {total} characters, over the "
            f"{SKILL_LISTING_BUDGET_CHARS} ceiling (per skill: {sorted(per_skill.items())}). Prefer "
            "trimming an existing description; the listing budget is shared with every skill the "
            "user has installed. Raising the ceiling is allowed in a commit that says why."
        )

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[p.parent.name for p in PLUGIN_SKILLS])
    def test_skill_docs_surfaces_list_every_skill(self, skill: Path):
        # What stops the next skill from shipping undocumented. CLAUDE.md was normalized to
        # the slash form when the sixth skill landed, so one form is accepted everywhere.
        name = f"/coder-eval:{skill.parent.name}"
        missing = [
            surface
            for surface in SKILL_DOC_SURFACES
            if name not in (self.REPO_ROOT / surface).read_text(encoding="utf-8")
        ]
        assert not missing, f"{name} is not documented in {missing} — a shipped skill nobody can discover"

    def test_skill_docs_surfaces_state_the_right_count(self):
        # The companion to the test above, which only checks that each NAME appears.
        # These surfaces also state the count in prose. Derived from disk: no count is
        # written down here. Three phrasings are in use and all three are covered:
        # "<word> skills" / "<word> slash commands" (both READMEs, docs/PLUGIN.md),
        # "x <digit>" (CLAUDE.md's `SKILL.md` x 6), and "The other <word>" (the
        # model-invokable subset, the skill count minus the explicit-invocation-only
        # ones).
        words = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}
        count = len(PLUGIN_SKILLS)
        assert count in words, f"{count} skills — extend `words` to cover the new count"
        auto = count - sum(1 for v in SKILL_DISABLE_MODEL_INVOCATION.values() if v)
        assert auto in words, f"{auto} model-invokable skills — extend `words`"

        wrong_total = sorted(set(words.values()) - {words[count]})
        wrong_subset = sorted(set(words.values()) - {words[auto]})

        offenders: list[str] = []
        for surface in SKILL_DOC_SURFACES:
            text = (self.REPO_ROOT / surface).read_text(encoding="utf-8")
            offenders += [
                f"{surface}: '{word} {noun}'"
                for word in wrong_total
                for noun in ("skills", "slash commands")
                if f"{word} {noun}" in text
            ]
            offenders += [f"{surface}: 'The other {word}'" for word in wrong_subset if f"The other {word}" in text]
            # The multiplication sign CLAUDE.md writes is given as an escape below, so
            # ruff's ambiguous-character rules do not flag a literal one.
            offenders += [
                f"{surface}: 'SKILL.md` \u00d7 {digit}'"
                for digit in range(2, 9)
                if digit != count and f"SKILL.md` \u00d7 {digit}" in text
            ]
        assert not offenders, (
            f"there are {count} shipped skills, but these surfaces still state another count: "
            f"{offenders}. Update the prose alongside the table."
        )

    def test_analyze_routes_fixes_to_the_right_layer(self):
        # A shallow keyword sensor: it guards against the guidance being DELETED, not
        # against it being badly written. The root-cause token has to survive too, because
        # the routing rule is attached to it — `prompt_gap` naming a missing piece of
        # knowledge is meaningless if nothing says which layer should have supplied it.
        # Whitespace-collapsed so a reflowed paragraph does not fail it — these files are
        # hard-wrapped prose, and a sensor that breaks on rewrapping trains people to
        # distrust it.
        text = " ".join((PLUGIN_ROOT / "skills" / "analyze" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "prompt_gap" in text, "analyze lost the `prompt_gap` root-cause token"
        for phrase in ("fix the prompt", "file the tool bug", "which layer"):
            assert phrase in text, (
                f"analyze no longer routes a prompt_gap to the layer that should own it "
                f"(missing {phrase!r}) — patching the prompt instead turns the score green "
                "and changes nothing for users"
            )

    @pytest.mark.parametrize(
        "doc",
        [p for p in PLUGIN_TEXT_FILES if p.suffix == ".md"],
        ids=[str(p.relative_to(PLUGIN_ROOT)) for p in PLUGIN_TEXT_FILES if p.suffix == ".md"],
    )
    def test_bundled_markdown_fences_balance(self, doc: Path):
        # An unbalanced fence silently swallows everything after it. `analyze` shipped a
        # ```markdown block containing a ```diff block; a closing fence may not carry an
        # info string, so the inner opener closed the outer block early and buried 32
        # lines. CommonMark: a fence closes only on a backtick run at least as long as the
        # opener AND with no info string, so nesting needs a longer OUTER fence
        # (````markdown wrapping ```diff).
        open_len = 0
        for n, raw in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line.startswith("```"):
                continue
            ticks = len(line) - len(line.lstrip("`"))
            info = line[ticks:].strip()
            if open_len == 0:
                open_len = ticks
                opened_at = n
            elif ticks >= open_len and not info:
                open_len = 0
        assert open_len == 0, (
            f"{doc}: code fence opened at line {opened_at} is never closed. A closing fence "
            "may not carry an info string, so a nested block needs a LONGER outer fence "
            "(````markdown around ```diff). Everything after the opener renders as code."
        )

    def test_cli_setup_is_bundled_and_read_by_the_cli_driving_skills(self):
        # Installing the plugin does not install the CLI, so every CLI-driving skill has to
        # handle a missing binary. The POLICY for that (offer, ask, verify, never install
        # unprompted) is declared once in reference/cli-setup.md; each skill keeps only the
        # one-line check locally. Both halves are asserted: the reference ships, and every
        # skill that needs it points at it.
        setup = PLUGIN_ROOT / "reference" / "cli-setup.md"
        assert setup.exists() and setup.read_text(encoding="utf-8").strip(), (
            f"{setup} must exist and be non-empty — the CLI-driving skills read it at runtime"
        )
        pointer = "${CLAUDE_PLUGIN_ROOT}/reference/cli-setup.md"
        for name in sorted(SKILLS_REQUIRING_THE_CLI):
            text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            assert pointer in text, (
                f"{name} shells out to the CLI but no longer points at {pointer} — it has "
                "forked the install policy, or dropped it"
            )
        # The policy is a shared declaration, so a skill must not restate the install
        # command: two copies drift, and the wrong installer is a real footgun.
        for name in sorted(SKILLS_REQUIRING_THE_CLI):
            text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            assert "uv tool install" not in text and "pip install" not in text, (
                f"{name} restates the install command that reference/cli-setup.md declares — "
                "point at the reference instead"
            )

    def test_task_skill_declares_repo_convention_precedence(self):
        # The bundled rubric is a floor, not a house style. A repository that already
        # authors tasks has its own conventions, and a skill that quietly overrides them
        # with the plugin's defaults produces work its maintainers have to undo — so the
        # precedence has to be stated, and the conventions adopted have to be reported
        # (otherwise "I followed the repo" is unfalsifiable).
        text = " ".join((PLUGIN_ROOT / "skills" / "task" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "the repo wins" in text or "the repository wins" in text, (
            "task no longer says repo-local convention beats the bundled rubric — it will "
            "impose the plugin's defaults on a repository that already declared its own"
        )
        assert "conventions you adopted" in text or "conventions adopted" in text, (
            "task does not report WHICH conventions it adopted — an unreported precedence "
            "rule cannot be checked by the person reading the result"
        )
        rubric = " ".join((PLUGIN_ROOT / "reference" / "task-rubric.md").read_text(encoding="utf-8").split())
        assert "the repo wins" in rubric or "the repository wins" in rubric, (
            "reference/task-rubric.md does not carry the same precedence line — the rubric "
            "is read at review time too, and must not contradict the authoring skill"
        )

    def test_ci_skill_covers_experiments_and_pins(self):
        # Two silent-wrong-answer bugs in an emitted workflow. Omitting the experiment
        # drops the `agent:` config it supplies, so the gate measures something other than
        # what the suite measures locally; and a `version:` input that ignores the repo's
        # pin runs the gate on a different CLI than the repo is authored against.
        raw = (PLUGIN_ROOT / "skills" / "ci" / "SKILL.md").read_text(encoding="utf-8")
        text = " ".join(raw.split())
        # A standalone `-e` token, not the substring inside "coder-eval": the experiment
        # now rides in `args`, one argument per line, so the flag stands on its own.
        assert "-e" in raw.split() and "experiment" in text, (
            "the ci skill does not say how to pass an experiment through to the run — a "
            "suite that resolves through one silently measures something else without it"
        )
        assert "pin" in text, (
            "the ci skill no longer conditions the `version:` input on whether the repository pins a coder-eval version"
        )

    def test_check_skill_detects_before_scaffolding(self):
        # Scaffolding a second activation suite beside one that already covers the same
        # skill is worse than doing nothing: two suites drift, and the user pays for both
        # on every run. The existence check therefore has to happen BEFORE row design,
        # which is where the token spend is committed.
        text = " ".join((PLUGIN_ROOT / "skills" / "check-skill" / "SKILL.md").read_text(encoding="utf-8").split())
        check = text.find("existing suite")
        assert check != -1 and "skill_triggered" in text, (
            "check-skill names no `existing suite` check — it will scaffold a parallel suite "
            "over one that already covers the skill"
        )
        assert "extend" in text[check : check + 600], (
            "check-skill finds an existing suite but does not offer to EXTEND it — reporting "
            "coverage and then scaffolding anyway is the same duplication with extra steps"
        )
        design = text.find("Design the rows")
        assert design != -1, "check-skill's row-design step was renamed — re-anchor this guard"
        assert check < design, (
            "the existing-suite check must come before row design — that is the step which "
            "commits the token spend this check exists to avoid"
        )

    def test_check_skill_defers_to_an_experiment_supplied_plugins_block(self):
        # A task that redeclares what the experiment layer already provides drifts from it
        # silently — the same reason `task` tells authors to omit `agent:` entirely.
        text = " ".join((PLUGIN_ROOT / "skills" / "check-skill" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "experiment" in text and "agent.plugins" in text, (
            "check-skill no longer mentions an experiment-supplied `agent.plugins` block"
        )
        assert "inherit it" in text, (
            "check-skill does not tell the agent to INHERIT an experiment-supplied "
            "`agent.plugins` rather than writing its own — a task that redeclares what the "
            "experiment provides drifts from it with nothing to catch the divergence"
        )

    def test_init_stops_when_the_repo_is_already_configured(self):
        # `init` is a scaffolder pointed at repositories that have nothing. Run against one
        # that already has a suite, it wrote a "first task" beside an existing tree and
        # reported success — so the inventory has to be able to END the skill, not just
        # precede it.
        text = " ".join((PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "already configured" in text or "already has" in text, (
            "init no longer recognizes an already-configured repository"
        )
        assert "stop" in text, "init's inventory step no longer stops — it only reports"
        for redirect in ("/coder-eval:lint-tasks", "/coder-eval:analyze"):
            assert redirect in text, (
                f"init reports an existing suite but does not point at {redirect} — the user "
                "is told what they have and given nothing to do with it"
            )

    def test_lint_tasks_scale_guidance_stays_read_only(self):
        # The durable half of the scale guard. `lint-tasks` has no `Bash`, so it cannot run
        # `git diff` to find a changed set however sensible that would be — it has to ASK
        # for one. Prose drifts; the read-only contract must not. (The frontmatter tool set
        # itself is already covered by `test_lint_tasks_skill_is_read_only`.)
        text = (PLUGIN_ROOT / "skills" / "lint-tasks" / "SKILL.md").read_text(encoding="utf-8")
        for command in ("git diff", "git status"):
            assert command not in text, (
                f"lint-tasks names `{command}`, which it has no `Bash` to run — at scale it "
                "must ask the user for the changed set instead of proposing a command"
            )

    def test_cli_setup_declares_pin_resolution(self):
        # A repository that already uses coder-eval usually pins the version, and the
        # damage from ignoring that pin is asymmetric: validating with a newer CLI
        # produces schema errors indistinguishable from real ones, and "fixing" them
        # edits the repo's tasks into a shape its own pinned CLI rejects. Asserted on a
        # concrete heading plus the stop rule rather than on the token `pin`, which
        # appeared nowhere in this file before the section landed — so any passing
        # mention would have satisfied a looser test and guarded nothing.
        text = " ".join((PLUGIN_ROOT / "reference" / "cli-setup.md").read_text(encoding="utf-8").split())
        assert "## Version pin" in text, (
            "reference/cli-setup.md lost its `## Version pin` section — the CLI-driving "
            "skills would go back to validating a pinned repository with whatever binary "
            "happens to be on PATH"
        )
        assert "If the resolved version differs from the pin, stop and say so." in text, (
            "cli-setup.md no longer states the stop rule for a pin mismatch — resolving the "
            "pin is only useful if a mismatch halts the skill instead of being reported and "
            "then ignored"
        )

    def test_cli_setup_conditions_the_upgrade_suggestion_on_a_pin(self):
        # An unconditional "suggest upgrading" is, against a pinned repository, the single
        # most destructive thing these skills could recommend, so the upgrade advice in
        # "Version skew" must sit BEHIND the pin question.
        section = (
            (PLUGIN_ROOT / "reference" / "cli-setup.md").read_text(encoding="utf-8").partition("## Version skew")[2]
        )
        assert section.strip(), "reference/cli-setup.md lost its `## Version skew` section"
        upgrade = section.find("upgrade coder-eval")
        assert upgrade != -1, "the `Version skew` section no longer names the upgrade command at all"
        assert "pin" in section[:upgrade], (
            "`Version skew` suggests upgrading before it has asked whether the project pins "
            "a version — upgrading past a pin is a repo-breaking action, not a fix"
        )
        assert "match the pin" in " ".join(section.split()), (
            "`Version skew` no longer says what to do when a pin DOES exist — the branch "
            "that makes the upgrade advice conditional rather than merely delayed"
        )

    def test_repo_layout_is_bundled_and_read_by_its_readers(self):
        # Sibling of the cli-setup guard above, for the third shared reference. "Where does
        # this repository keep its tasks and runs?" is a question five skills ask and a sixth
        # writes into a CI workflow; inlining the answer six times is how the hardcoded
        # `tasks/` / `runs/latest` assumptions got there in the first place. Both halves are
        # asserted: the reference ships, and every skill that needs it points at it.
        layout = PLUGIN_ROOT / "reference" / "repo-layout.md"
        assert layout.exists() and layout.read_text(encoding="utf-8").strip(), (
            f"{layout} must exist and be non-empty — six skills read it at runtime to find the repository's eval tree"
        )
        # Both directions, so neither the mapping nor the tree can drift silently: a
        # declared skill must ship, and a shipped skill must declare its stance.
        on_disk = {p.parent.name for p in PLUGIN_SKILLS}
        declared = set(SKILL_NEEDS_EVAL_ROOT_DISCOVERY)
        assert not declared - on_disk, (
            f"SKILL_NEEDS_EVAL_ROOT_DISCOVERY names skill(s) that do not ship: {sorted(declared - on_disk)}"
        )
        assert not on_disk - declared, (
            f"new skill(s) {sorted(on_disk - declared)} have not declared whether they need eval-root "
            "discovery — add them to SKILL_NEEDS_EVAL_ROOT_DISCOVERY. `False` is fine for a skill that "
            "touches no task or run tree, but defaulting to it silently is how a hardcoded `tasks/` "
            "gets back in."
        )

        pointer = "${CLAUDE_PLUGIN_ROOT}/reference/repo-layout.md"
        for name in sorted(n for n, needed in SKILL_NEEDS_EVAL_ROOT_DISCOVERY.items() if needed):
            text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            assert pointer in text, (
                f"{name} has to locate the repository's eval tree but no longer points at "
                f"{pointer} — it has forked the discovery policy, or gone back to assuming a path"
            )

    @pytest.mark.parametrize("skill", PLUGIN_SKILLS, ids=[p.parent.name for p in PLUGIN_SKILLS])
    def test_skills_do_not_hardcode_an_eval_root(self, skill: Path):
        # The other half of the guard above: pointing at the reference is worthless if the
        # skill still falls back to one repository's layout when handed nothing. Whitespace-
        # normalized because these bodies are hard-wrapped prose — the `analyze` sentence this
        # rule exists for spans two source lines, so a literal match on the raw text would be
        # green today and stay green if the sentence came back.
        text = re.sub(r"\s+", " ", skill.read_text(encoding="utf-8"))
        offenders = [phrase for phrase in EVAL_ROOT_DEFAULT_PHRASINGS if phrase in text]
        assert not offenders, (
            f"{skill} still defaults to this repository's layout ({offenders}) — a repository "
            "that names its eval tree anything else silently gets the wrong path, or none. "
            "Follow reference/repo-layout.md and discover it instead."
        )

    def test_task_rubric_is_bundled_and_read_by_its_readers(self):
        # Both directions of the shared-SSOT decision: the rubric ships, and every skill
        # that is supposed to apply it actually points at it.
        rubric = PLUGIN_ROOT / "reference" / "task-rubric.md"
        assert rubric.exists() and rubric.read_text(encoding="utf-8").strip(), (
            f"{rubric} must exist and be non-empty — `task` and `lint-tasks` read it at runtime"
        )
        pointer = "${CLAUDE_PLUGIN_ROOT}/reference/task-rubric.md"
        for name in sorted(RUBRIC_READERS):
            skill = PLUGIN_ROOT / "skills" / name / "SKILL.md"
            assert pointer in skill.read_text(encoding="utf-8"), (
                f"{skill} no longer reads {pointer} — it has silently forked the shared rubric"
            )


# The `driver: docker` evaluation path, and the reason the core-layer predicate
# became an allowlist: the directory-list form it replaced named ten packages and
# `isolation` was not one, so the driver that runs the whole evaluation loop in a
# container was invisible to BOTH layering rules. Shared, so the two pins below
# cannot drift to different paths.
CORE_ISOLATION = "/repo/src/coder_eval/isolation/docker_runner.py"


@pytest.mark.lint
class TestCE004CatchesBothImportSpellings:
    """CE004 must fire on the RELATIVE form, not only `coder_eval.cli`.

    It had checked `node.module` alone since it was written, so `from ..cli
    import x` — the codebase's dominant idiom — passed silently. Found while
    fixing the identical bug in CE066; the shared `_layers.imports_package`
    helper is what stops the two drifting again.
    """

    @staticmethod
    def _violations(source: str, filepath: str) -> list:
        import ast

        from tests.lint.rules.no_cli_imports_in_core import NoCliImportsInCore

        return list(NoCliImportsInCore(filepath).check(ast.parse(source)))

    CORE = "/repo/src/coder_eval/orchestration/batch.py"

    @pytest.mark.parametrize(
        "source",
        [
            "from ..cli import run_command",
            "from ..cli.run_command import run_pipeline",
            "from .. import cli",
            "from coder_eval.cli import run_command",
            "import coder_eval.cli",
        ],
    )
    def test_every_spelling_of_a_cli_import_violates(self, source):
        assert self._violations(source, self.CORE), f"CE004 missed: {source}"

    @pytest.mark.parametrize("source", ["from ..models import TurnRecord", "from ..client import X"])
    def test_a_non_cli_import_does_not_violate(self, source):
        """`..client` must not prefix-match `cli` — the old `^coder_eval\\.cli`
        regex would have matched `coder_eval.client` too."""
        assert not self._violations(source, self.CORE)

    def test_a_non_core_file_is_exempt(self):
        assert not self._violations("from ..cli import run_command", "/repo/src/coder_eval/cli/report_command.py")

    def test_the_docker_driver_is_core(self):
        assert self._violations("from ..cli import run_command", CORE_ISOLATION)

    def test_the_reports_package_is_in_scope(self):
        """CE004's only exemption is `cli/`. The reports package runs without the
        CLI — the orchestrator writes a task report mid-run — so a `cli` import
        there closes a cli -> orchestration -> reports -> cli cycle. It was exempt
        only because CE004 borrowed CE066's core predicate."""
        assert self._violations("from ..cli import run_command", "/repo/src/coder_eval/reports/markdown.py")


@pytest.mark.lint
class TestCE066NoReportImportsInCore:
    """CE066 — core may import only the reports package's public writers.

    Before the split the orchestrator imported `turn_time_buckets` and
    `visible_turn_count` from `reports_stats`, and `orchestration/batch.py`
    imported the run.json row serializer from `reports_experiment`. Those names
    moved to `result_metrics` / `stats` / `run_record`; this rule is what stops
    the next one drifting back.
    """

    @staticmethod
    def _violations(source: str, filepath: str) -> list:
        import ast

        from tests.lint.rules.ce066_no_report_imports_in_core import NoReportImportsInCore

        return list(NoReportImportsInCore(filepath).check(ast.parse(source)))

    CORE = "/repo/src/coder_eval/orchestration/batch.py"
    ORCHESTRATOR = "/repo/src/coder_eval/orchestrator.py"
    NON_CORE = "/repo/src/coder_eval/cli/report_command.py"

    def test_a_non_writer_imported_into_core_violates(self):
        found = self._violations("from coder_eval.reports import format_score", self.CORE)
        assert len(found) == 1
        assert "format_score" in found[0].message
        # The message must say what to do, not just that it is wrong.
        assert "result_metrics" in found[0].message and "stats.py" in found[0].message

    def test_a_writer_imported_into_core_does_not_violate(self):
        assert not self._violations("from coder_eval.reports import write_task_html", self.CORE)

    def test_top_level_orchestrator_is_core_even_though_it_is_in_no_package(self):
        """CE004's directory regex cannot see this file, and it held 3 of the 5
        edges the rule exists to prevent — so it is the rule's main target."""
        assert self._violations("from coder_eval.reports import turn_time_buckets", self.ORCHESTRATOR)
        assert not self._violations("from coder_eval.reports import write_task_html", self.ORCHESTRATOR)

    def test_a_submodule_import_is_checked_too(self):
        assert self._violations("from coder_eval.reports.helpers import fmt_p", self.CORE)

    @pytest.mark.parametrize(
        "source",
        [
            "from ..reports import format_score",
            "from ..reports.helpers import VariantSeries",
            "from .. import reports",
        ],
    )
    def test_the_relative_spelling_is_caught(self, source):
        """The relative form is the LOCAL IDIOM — both surviving edges use it.

        A relative import keeps its dots in `node.level` and leaves
        `node.module == "reports"`, so a rule matching only the absolute
        `coder_eval.reports` fires on nothing this codebase actually writes.
        """
        assert self._violations(source, self.CORE), f"CE066 missed the relative form: {source}"

    def test_a_relative_writer_import_is_still_allowed(self):
        """orchestrator.py's real `from .reports import write_task_html`."""
        assert not self._violations("from .reports import write_task_html", self.ORCHESTRATOR)

    @pytest.mark.parametrize(
        ("source", "filepath"),
        [
            # `.reports` from a sub-package is `coder_eval.<subpkg>.reports`, and
            # `...reports` from a sub-package escapes `coder_eval` entirely.
            ("from .reports import format_score", "/repo/src/coder_eval/orchestration/batch.py"),
            ("from ...reports import format_score", "/repo/src/coder_eval/orchestration/batch.py"),
        ],
    )
    def test_a_relative_import_is_resolved_against_the_importing_file(self, source, filepath):
        """The dots are counted, not merely noticed.

        Matching `node.module == "reports"` for any non-zero level reads a nested
        `coder_eval.orchestration.reports` — or a sibling of `coder_eval` — as the
        reports layer. Latent (nothing in the tree is nested that way), which is
        exactly why it needs a pin rather than a comment.
        """
        assert not self._violations(source, filepath)

    def test_a_top_level_core_module_other_than_the_orchestrator_is_core(self):
        """`result_metrics.py` is where the violation message tells you to move a
        metric TO — exempting it would be a hole in the middle of the rule."""
        assert self._violations("from .reports.helpers import fmt_p", "/repo/src/coder_eval/result_metrics.py")
        assert self._violations("from .reports import format_score", "/repo/src/coder_eval/run_record.py")

    def test_wholesale_module_import_into_core_violates(self):
        """No name to check, so every attribute access through it is invisible."""
        assert self._violations("import coder_eval.reports", self.CORE)

    def test_a_non_core_file_is_exempt(self):
        assert not self._violations("from coder_eval.reports import format_score", self.NON_CORE)

    def test_the_docker_driver_is_core(self):
        assert self._violations("from ..reports import format_score", CORE_ISOLATION)
        assert not self._violations("from ..reports import write_task_html", CORE_ISOLATION)

    def test_the_reports_package_itself_stays_exempt(self):
        """Pins that narrowing CE004's scope did not widen this rule's: a report
        module reaching a sibling's non-writer is the package's own business."""
        assert not self._violations("from ..reports.helpers import fmt_p", "/repo/src/coder_eval/reports/markdown.py")

    def test_every_allowlisted_name_resolves_in_the_package(self):
        """Staleness guard: a renamed writer must not leave a dead entry silencing
        the rule. This is the pattern the deleted pricing test used correctly.
        """
        import coder_eval.reports as pkg
        from tests.lint.rules.ce066_no_report_imports_in_core import ALLOWED_WRITERS

        missing = sorted(n for n in ALLOWED_WRITERS if not hasattr(pkg, n))
        assert not missing, f"CE066 allowlists names that no longer exist in coder_eval.reports: {missing}"


@pytest.mark.lint
class TestCoreLayerMembership:
    """`_layers` is the single definition of where a file sits, for CE004 and CE066.

    Pinned against the real filesystem because the core predicate's two previous
    forms were denylists that each left a hole: the first exempted every top-level
    module but `orchestrator.py`, the second named ten directories and missed
    `isolation/`. The allowlist form has no per-package list to keep honest — only
    each rule's exemption set, which is what this class pins: `{cli, reports}` for
    CE066's core, `{cli}` for CE004's scope.

    Deliberately NOT named `TestCE\\d{3}`: that prefix is this file's convention
    for a class guarding one numbered rule, and this class guards the predicates
    two rules share. Taking a CE number would claim an id that indexes no rule.
    """

    NON_CORE = frozenset({"cli", "reports"})
    PKG = SRC / "coder_eval"

    def test_exactly_two_packages_are_non_core(self):
        dirs = [d for d in self.PKG.iterdir() if d.is_dir() and d.name != "__pycache__"]
        found = {d.name for d in dirs if not is_core_path(str(d / "x.py"))}
        assert found == self.NON_CORE, f"the non-core set moved: {sorted(found)}"

    def test_every_module_is_classified_by_its_top_level_package(self):
        misclassified = [
            str(py.relative_to(self.PKG))
            for py in self.PKG.rglob("*.py")
            if is_core_path(str(py)) is not (py.relative_to(self.PKG).parts[0] not in self.NON_CORE)
        ]
        assert not misclassified, f"is_core_path disagrees with the package layout for: {misclassified}"

    def test_ce004_scope_is_every_module_outside_cli(self):
        """CE004 exempts only `cli/`. It once inherited CE066's `reports/`
        exemption by borrowing the core predicate whole.

        Runs the RULE at every real module path rather than recomputing its scope
        from the helpers, so it fails if the rule stops using them. The probe uses
        the ABSOLUTE spelling deliberately: a relative one resolves against the
        importing file, so `..cli` names the cli layer only from inside a
        sub-package and would test depth here instead of scope."""
        import ast

        from tests.lint.rules.no_cli_imports_in_core import NoCliImportsInCore

        cli_import = ast.parse("from coder_eval.cli import run_command")
        misscoped = [
            str(py.relative_to(self.PKG))
            for py in self.PKG.rglob("*.py")
            if bool(list(NoCliImportsInCore(str(py)).check(cli_import))) is (py.relative_to(self.PKG).parts[0] == "cli")
        ]
        assert not misscoped, f"CE004's scope disagrees with the package layout for: {misscoped}"

    @pytest.mark.parametrize(
        "path",
        [
            # A `src` component that is NOT the package's parent, and none at all.
            "/home/dev/src/exp/coder_eval/conftest.py",
            "/home/dev/projects/coder_eval/conftest.py",
        ],
    )
    def test_a_repo_root_file_is_not_core(self, path):
        """The checkout directory is itself named `coder_eval`, so the unanchored
        regex made every repo-root module core. Anchoring on `src/` is the fix."""
        assert not is_core_path(path)

    def test_the_src_named_parent_residual_is_unreachable_not_fixed(self):
        """Blind spot, pinned so the anchoring is not mistaken for a complete fix.

        A clone at `~/src/coder_eval` collides with the anchor itself, and no path
        substring can separate it from the package. Unreachable: both rules are
        only ever handed paths under the runner's `SRC`.
        """
        assert is_core_path("/Users/x/src/coder_eval/conftest.py")
        assert is_core_path("/Users/x/src/coder_eval/tests/test_a.py")

    def test_neither_consumer_is_ever_handed_a_path_outside_src(self):
        """The residual above is harmless only because both rules scan `SRC` alone.

        Adding CE004 or CE066 to `_ALSO_SCAN_TESTS` would hand them the whole
        `tests/` tree, and on a clone at `~/src/coder_eval` — an ordinary layout —
        that tree matches `_PKG`. The reachability argument lives in
        `_layers.py`'s docstring as prose; this is the line that enforces it.
        """
        assert {"CE004", "CE066"}.isdisjoint(_ALSO_SCAN_TESTS)

    @pytest.mark.parametrize(
        ("relative", "expected"),
        [
            ("src/coder_eval/orchestrator.py", True),
            ("src/coder_eval/reports/markdown.py", False),
            # Only the PACKAGES are non-core: each layer pattern requires a
            # trailing separator, so a top-level module whose name merely starts with
            # `reports` or `cli` stays core. Nothing in the tree has that shape
            # today, so this is the only thing pinning the boundary.
            ("src/coder_eval/reports_legacy.py", True),
            ("src/coder_eval/cli_helpers.py", True),
        ],
    )
    def test_the_relative_and_absolute_spelling_agree(self, relative, expected):
        assert is_core_path(relative) is expected
        assert is_core_path(f"/repo/{relative}") is expected


@pytest.mark.lint
class TestCE065PricingMirrorParity:
    """CE065 — the evalboard's rate table is generated from coder_eval.pricing.

    lib/pricing.ts used to hand-copy the Python rate card, guarded by a regex
    parser, a meta-guard on that regex, an exemption set and a staleness guard
    for the exemption set — five layers that still let four heavily-used models
    render "—" for cost. The table is now generated; `make pricing-mirror`
    writes it and this class diffs it. Reasons over generated text rather than
    one Python AST, so it lives here rather than in the AST runner.

    Generating the table removed the regex layers, not the two exemptions
    themselves — a generator that quietly PRICES a model the hand-copy skipped
    has changed behaviour under cover of a refactor. Both axes are asserted
    below, from their declared sources.
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_generated_mirror_matches_disk(self):
        from tests.lint.pricing_mirror import check

        findings = check(self.REPO_ROOT)
        assert not findings, (
            "\nThe evalboard's rate table drifted from src/coder_eval/pricing.py — run "
            "`make pricing-mirror` to regenerate:\n\n"
            + "\n\n".join(f"{path}:\n{diff}" for path, diff in sorted(findings.items()))
        )

    def test_every_statically_priced_model_is_mirrored(self):
        """Table-driven, so a new rate in pricing.py needs zero edits here.

        Two exclusions, each read from where it is declared rather than repeated:
        `per_request_billing` on the rate, and `DELIBERATELY_UNMIRRORED` beside the
        generator. What the old hand-copy got wrong was not HAVING an exemption set
        but letting it go stale unnoticed, which `_assert_exemptions_are_live` now
        fails the build on.
        """
        from coder_eval.pricing import builtin_rates
        from tests.lint.pricing_mirror import DELIBERATELY_UNMIRRORED, render_pricing

        rendered = render_pricing()
        for key, rate in builtin_rates().items():
            # Build the needle the way the renderer builds the row, so a key
            # needing escaping is not reported as spuriously missing.
            needle = json.dumps(key) + ": {"
            if rate.per_request_billing:
                assert needle not in rendered, (
                    f"{key} bills per request — statically pricing it on the frontend replaces "
                    "the captured actual per-call cost with an estimate"
                )
            elif key in DELIBERATELY_UNMIRRORED:
                assert needle not in rendered, (
                    f"{key} is exempt from the mirror — pricing it here widens the frontend "
                    "table past what the hand-copy it replaced priced"
                )
            else:
                assert needle in rendered, f"{key} is priced in pricing.py but missing from the mirror"

    def test_the_exemption_set_is_not_stale(self):
        """The guard the deleted parity test carried. An id that has left
        `pricing.py` silences nothing and only survives to be copied, so its
        membership must be a build failure rather than a comment."""
        from coder_eval.pricing import builtin_rates
        from tests.lint.pricing_mirror import _assert_exemptions_are_live

        _assert_exemptions_are_live(builtin_rates())


@pytest.mark.lint
class TestCE033PluginReferenceParity:
    """CE033 — the plugin's bundled criteria reference is generated from the models.

    An installed plugin is copied to ~/.claude/plugins/cache/ without its parent
    directories, so its skills cannot read docs/TASK_DEFINITION_GUIDE.md at
    runtime — the criterion vocabulary has to ship inside plugins/coder-eval/,
    where a hand-maintained copy would drift on the next criterion change. The
    SuccessCriterion union is the SSOT; `make plugin-reference` writes the copy
    and this class diffs it. Reasons over Markdown + pydantic metadata, so it
    lives here rather than in the AST runner.
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_generated_reference_matches_disk(self):
        from tests.lint.plugin_reference import check

        findings = check(self.REPO_ROOT)
        assert not findings, (
            "\nThe plugin's bundled criteria reference drifted from the criterion models — run "
            "`make plugin-reference` to regenerate:\n\n"
            + "\n\n".join(f"{path}:\n{diff}" for path, diff in sorted(findings.items()))
        )

    def test_every_criterion_type_appears_in_the_reference(self):
        # Union-driven, so a 15th criterion must appear with zero edits to the generator.
        from tests.lint.plugin_reference import _VARIANTS, _tag, render_criteria

        rendered = render_criteria()
        for cls in _VARIANTS:
            assert f"### `{_tag(cls)}`" in rendered, f"{cls.__name__} is missing from the rendered reference"

    def test_generated_reference_lists_every_accepted_alias(self):
        # The loader accepts legacy `type:` values and rejects removed ones, and until now
        # neither fact reached the bundled reference — so an authoring agent reading a task
        # that uses one had nothing to look it up in, and no way to know the replacement.
        # Driven off the same two maps the validator consumes, so a new alias cannot ship
        # undocumented; the constants are the SSOT and this asserts the render followed.
        from coder_eval.models import NORMALIZED_CRITERION_ALIASES, REMOVED_CRITERION_TYPES
        from tests.lint.plugin_reference import render_criteria

        rendered = render_criteria()
        assert NORMALIZED_CRITERION_ALIASES or REMOVED_CRITERION_TYPES, (
            "both alias maps are empty — this guard is inert; drop it along with the section"
        )
        for alias, overlay in NORMALIZED_CRITERION_ALIASES.items():
            assert f"`{alias}`" in rendered, f"legacy alias {alias} is not documented in the reference"
            assert f"`{overlay['type']}`" in rendered, f"{alias}'s replacement type is not named"
        for name, hint in REMOVED_CRITERION_TYPES.items():
            assert f"`{name}`" in rendered, f"removed type {name} is not documented in the reference"
            assert hint.split(".")[0] in rendered, f"{name}'s migration hint is not rendered"

    def test_common_base_fields_are_not_repeated_per_criterion(self):
        from tests.lint.plugin_reference import render_criteria

        common_section, _, per_criterion = render_criteria().partition("## Criterion types")
        # Match the table-row form the render emits a field NAME in, rather than a bare
        # token, so a criterion whose prose happens to mention "weight" cannot fail this
        # spuriously. A table row is now the ONLY form a field name is emitted in —
        # optional fields are described rows too — so this one assertion covers required
        # and optional alike.
        for field in ("weight", "pass_threshold", "suite_thresholds", "stop_early"):
            assert f"`{field}`" in common_section, f"{field} must be documented once, in Common fields"
            assert f"| `{field}` |" not in per_criterion, (
                f"{field} is inherited and must not be repeated in a per-criterion section"
            )

    def test_every_criterion_field_has_a_description(self):
        # Optional fields now render their description into a table cell, so a field
        # declared without one produces a silently empty cell in the shipped
        # reference. Union-driven: a 15th criterion is covered with zero edits here.
        from coder_eval.models import BaseSuccessCriterion, LiveSuccessCriterion
        from tests.lint.plugin_reference import _DISCRIMINATOR, _VARIANTS

        missing = [
            f"{cls.__name__}.{name}"
            for cls in (*_VARIANTS, BaseSuccessCriterion, LiveSuccessCriterion)
            for name, info in cls.model_fields.items()
            if name != _DISCRIMINATOR and not (info.description or "").strip()
        ]
        assert not missing, (
            f"criterion field(s) with no `description=`: {sorted(set(missing))} — the bundled "
            "reference renders every field's description, so a missing one ships as an empty cell"
        )

    def test_optional_fields_render_with_descriptions(self):
        # Read the expected text off the model rather than hardcoding it, so a
        # reworded description does not fail this test spuriously.
        from coder_eval.models import CommandExecutedCriterion
        from tests.lint.plugin_reference import _cell, render_criteria

        described = _cell(CommandExecutedCriterion.model_fields["require_success"].description or "")
        assert described, "require_success lost its description — the fixture for this test is gone"
        assert f"| `require_success` | {described} |" in render_criteria(), (
            "an optional field must render as a described table row, not a bare name"
        )

    def test_render_is_deterministic(self):
        from tests.lint.plugin_reference import render_criteria

        assert render_criteria() == render_criteria()

    def test_docstringless_criterion_renders(self):
        from typing import Literal

        from coder_eval.models import BaseSuccessCriterion
        from tests.lint.plugin_reference import render_criteria

        class Undocumented(BaseSuccessCriterion):
            type: Literal["undocumented"] = "undocumented"

        Undocumented.__doc__ = None
        rendered = render_criteria([Undocumented])
        assert "### `undocumented`" in rendered
        assert "No fields beyond the common ones." in rendered

    def test_pipe_in_description_is_escaped(self):
        from typing import Literal

        from pydantic import Field

        from coder_eval.models import BaseSuccessCriterion
        from tests.lint.plugin_reference import render_criteria

        class Piped(BaseSuccessCriterion):
            """A criterion whose required field description contains a pipe."""

            type: Literal["piped"] = "piped"
            mode: str = Field(description="one of: a | b | c")

        row = next(line for line in render_criteria([Piped]).splitlines() if line.startswith("| `mode`"))
        # Escaped pipes keep the row at two columns: leading, separator, trailing.
        assert row.count("|") - row.count(r"\|") == 3, row

    def test_write_is_idempotent(self, tmp_path: Path):
        from tests.lint.plugin_reference import check, write

        write(tmp_path)
        first = (tmp_path / "plugins/coder-eval/reference/criteria.md").read_text(encoding="utf-8")
        write(tmp_path)
        assert (tmp_path / "plugins/coder-eval/reference/criteria.md").read_text(encoding="utf-8") == first
        assert check(tmp_path) == {}

    def test_render_carries_no_types_or_defaults(self):
        # The render deliberately emits neither field types nor defaults (see the
        # module docstring); these tokens are what a reintroduced column would leak.
        from tests.lint.plugin_reference import render_criteria

        rendered = render_criteria()
        assert "PydanticUndefined" not in rendered
        assert "typing.Optional" not in rendered

    def test_drift_is_detected(self, tmp_path: Path):
        from tests.lint.plugin_reference import check, write

        write(tmp_path)
        target = tmp_path / "plugins/coder-eval/reference/criteria.md"
        target.write_text(target.read_text(encoding="utf-8").replace("### `file_exists`", "### `tampered`"))
        assert str(target) in check(tmp_path)


@pytest.mark.lint
class TestCE031DeadConfigFields:
    """CE031 — a behavior-driving config field must be read somewhere in src/.

    Guards the dead-config class that SimulationConfig.parallel_trials was: a
    field users set in a task YAML that no code reads by name, so it silently
    does nothing. Scans the whole src/ tree for attribute reads, so it lives
    here rather than in the per-file AST runner.
    """

    REPO_ROOT = Path(__file__).parent.parent
    SRC = REPO_ROOT / "src"

    def test_no_dead_config_fields(self):
        from tests.lint.dead_config_fields import find_dead_config_fields

        findings = find_dead_config_fields(self.SRC)
        assert not findings, (
            "\nConfig field(s) that no code in src/ reads by name — dead config a user could set "
            "with no effect. Wire the field to real behavior, remove it, or (if it is consumed only "
            "via serialization) add an EXEMPT entry with a reason in tests/lint/dead_config_fields.py:\n\n"
            + "\n".join(f"  {model}: {', '.join(fields)}" for model, fields in sorted(findings.items()))
        )

    def test_detects_a_dead_field(self):
        from pydantic import BaseModel, Field

        from tests.lint.dead_config_fields import dead_config_fields

        class Synthetic(BaseModel):
            wired: str = Field(default="")
            orphan: str = Field(default="")

        # `wired` is read as an attribute somewhere; `orphan` is not.
        assert dead_config_fields(Synthetic, consumed={"wired"}, exempt={}) == ["orphan"]

    def test_consumed_field_not_flagged(self):
        from pydantic import BaseModel, Field

        from tests.lint.dead_config_fields import dead_config_fields

        class Synthetic(BaseModel):
            live: str = Field(default="")

        assert dead_config_fields(Synthetic, consumed={"live"}, exempt={}) == []

    def test_exempt_field_not_flagged(self):
        from pydantic import BaseModel, Field

        from tests.lint.dead_config_fields import dead_config_fields

        class Synthetic(BaseModel):
            serialized_only: str = Field(default="")

        assert dead_config_fields(Synthetic, consumed=set(), exempt={"serialized_only": "read via model_dump"}) == []

    def test_would_catch_parallel_trials_shape(self):
        # A field named like the removed parallel_trials, absent from the consumed
        # set, must be reported — the exact regression this rule exists for.
        from pydantic import BaseModel, Field

        from tests.lint.dead_config_fields import dead_config_fields

        class Synthetic(BaseModel):
            parallel_trials: bool = Field(default=True)

        assert dead_config_fields(Synthetic, consumed={"n_trials", "max_turns"}, exempt={}) == ["parallel_trials"]

    def test_exemptions_reference_real_fields(self):
        # A stale EXEMPT entry (field renamed/removed) would silently mask a dead field.
        from tests.lint.dead_config_fields import CONSUMED_MODELS, EXEMPT

        by_name = {m.__name__: m for m in CONSUMED_MODELS}
        for model_name, fields in EXEMPT.items():
            assert model_name in by_name, f"EXEMPT names unregistered model {model_name!r}"
            real = set(by_name[model_name].model_fields)
            for field_name, reason in fields.items():
                assert field_name in real, f"EXEMPT[{model_name}] names non-field {field_name!r}"
                assert reason and reason.strip(), f"EXEMPT[{model_name}][{field_name}] has an empty reason"

    def test_registered_fields_are_actually_consumed_on_the_real_tree(self):
        # Belt: prove the attribute scan really finds known-live fields, so a
        # broken scanner (returning everything or nothing) can't pass silently.
        from tests.lint.dead_config_fields import consumed_attr_names

        consumed = consumed_attr_names(self.SRC)
        for name in ("n_trials", "max_usd", "stratify_field"):
            assert name in consumed, f"expected {name!r} to be read as an attribute in src/"


@pytest.mark.lint
class TestCE026ActionDocSurfaces:
    """CE026 — the Action's onboarding surfaces must be truthful and self-sufficient.

    Reasons over Markdown + YAML, so it lives here rather than in the AST-only runner
    (precedent: CE027-CE031).

    Rationale: .claude/notes/lint-rules.md § CE026
    """

    REPO_ROOT = Path(__file__).parent.parent
    ACTION_YML = REPO_ROOT / "action.yml"
    PR_CHECKS = REPO_ROOT / ".github" / "workflows" / "pr-checks.yml"

    def test_primary_action_snippets_show_agent_runtime_prereqs(self):
        from tests.lint.action_docs import default_doc_paths, find_missing_prereqs

        findings = find_missing_prereqs(default_doc_paths(self.REPO_ROOT))
        assert not findings, (
            "\nAction quickstart snippet(s) that a reader can copy but that omit the agent-runtime "
            "prerequisite steps:\n\n" + "\n".join(f"  {f}" for f in findings)
        )

    def test_no_unqualified_zero_install_claims_near_action_snippets(self):
        from tests.lint.action_docs import default_doc_paths, find_unscoped_absolute_claims

        findings = find_unscoped_absolute_claims(default_doc_paths(self.REPO_ROOT))
        assert not findings, (
            "\nUnqualified zero-install absolute(s) beside an Action snippet — scope the claim to the "
            "channel it is about:\n\n" + "\n".join(f"  {f}" for f in findings)
        )

    def test_marketplace_links_match_the_action_listing_name(self):
        from tests.lint.action_docs import action_listing_name, default_doc_paths, find_slug_mismatches

        listing = action_listing_name(self.ACTION_YML)
        findings = find_slug_mismatches(default_doc_paths(self.REPO_ROOT), listing)
        assert not findings, (
            f"\nMarketplace link/badge(s) inconsistent with action.yml `name: {listing}` — a rename "
            "404s every one of them:\n\n" + "\n".join(f"  {f}" for f in findings)
        )

    def test_plugin_skills_are_covered_by_the_doc_scan(self):
        # The `ci` skill emits an Action snippet users copy verbatim, so it must be
        # held to the same prerequisite standard as the docs pages.
        from tests.lint.action_docs import default_doc_paths

        ci_skill = PLUGIN_ROOT / "skills" / "ci" / "SKILL.md"
        scanned = {p.resolve() for p in default_doc_paths(self.REPO_ROOT)}
        assert ci_skill.resolve() in scanned, (
            f"{ci_skill} is outside default_doc_paths() — its Action snippet would go unchecked"
        )

    def test_ci_skill_snippet_shows_agent_runtime_prereqs(self):
        from tests.lint.action_docs import find_missing_prereqs

        findings = find_missing_prereqs([PLUGIN_ROOT / "skills" / "ci" / "SKILL.md"])
        assert not findings, (
            "\nThe ci skill emits a workflow without the agent-runtime prerequisite steps — a user "
            "who copies it gets a run that dies on a missing `claude` binary:\n\n"
            + "\n".join(f"  {f}" for f in findings)
        )

    def test_action_snippets_pass_only_real_action_inputs(self):
        from tests.lint.action_docs import action_input_names, default_doc_paths, find_unknown_action_inputs

        names = action_input_names(self.ACTION_YML)
        findings = find_unknown_action_inputs(default_doc_paths(self.REPO_ROOT), names)
        assert not findings, (
            "\nAction snippet(s) passing a `with:` key action.yml does not declare — GitHub ignores "
            "unknown inputs, so the copied step silently does less than the snippet promises:\n\n"
            + "\n".join(f"  {f}" for f in findings)
        )

    def test_action_input_names_reads_the_real_action(self):
        # Belt: prove the parser returns real inputs, so a broken reader (empty set)
        # can't make the clause above pass vacuously.
        from tests.lint.action_docs import action_input_names

        names = action_input_names(self.ACTION_YML)
        assert {"args", "run-dir", "env"} <= names, names

    def test_catches_an_unknown_action_input(self, tmp_path: Path):
        from tests.lint.action_docs import find_unknown_action_inputs

        page = tmp_path / "page.md"
        page.write_text(
            "```yaml\n- uses: UiPath/coder_eval@v0\n  with:\n    tasks: t.yaml\n    junit: out.xml\n```\n",
            encoding="utf-8",
        )
        findings = find_unknown_action_inputs([page], {"tasks", "junit-path"})
        assert len(findings) == 1
        assert "`with: junit:`" in findings[0].message

    def test_finds_the_step_at_any_nesting_depth(self, tmp_path: Path):
        # Pages show the step as a whole workflow, a bare step list, or one step alone.
        from tests.lint.action_docs import find_unknown_action_inputs

        page = tmp_path / "page.md"
        page.write_text(
            "```yaml\njobs:\n  eval:\n    steps:\n      - uses: UiPath/coder_eval@v0\n"
            "        with:\n          bogus: 1\n```\n",
            encoding="utf-8",
        )
        assert len(find_unknown_action_inputs([page], {"tasks"})) == 1

    def test_unparseable_or_unrelated_blocks_are_ignored(self, tmp_path: Path):
        from tests.lint.action_docs import find_unknown_action_inputs

        # A deliberate fragment next to a real reference must not raise or fire.
        page = tmp_path / "page.md"
        page.write_text(
            "```yaml\n- uses: UiPath/coder_eval@v0\n  with:\n    tasks: t.yaml\n```\n\n"
            "```yaml\n  : : not: valid: yaml\n```\n\n"
            "```yaml\n- uses: actions/checkout@v6\n  with:\n    anything: goes\n```\n",
            encoding="utf-8",
        )
        assert find_unknown_action_inputs([page], {"tasks"}) == []

    def test_required_prereqs_match_the_dogfood_job(self):
        # The constant is pinned to the executable reference: the dogfood job proves
        # in CI that these steps are what a fresh runner needs before `uses: ./`.
        from tests.lint.action_docs import DOGFOOD_JOB, REQUIRED_PREREQ_TOKENS, dogfood_prereq_tokens

        tokens = dogfood_prereq_tokens(self.PR_CHECKS)
        for required in REQUIRED_PREREQ_TOKENS:
            assert any(required in token for token in tokens), (
                f"{required!r} is documented as a prerequisite but the {DOGFOOD_JOB} job no longer "
                f"runs it before `uses: ./` (job steps: {sorted(tokens)}). Update "
                "REQUIRED_PREREQ_TOKENS and the doc snippets together."
            )

    def test_catches_a_snippet_missing_prereqs(self, tmp_path: Path):
        from tests.lint.action_docs import find_missing_prereqs

        page = tmp_path / "page.md"
        page.write_text(
            "# Gate\n\n```yaml\n- uses: UiPath/coder_eval@v0\n  with:\n    tasks: t.yaml\n```\n",
            encoding="utf-8",
        )
        findings = find_missing_prereqs([page])
        assert len(findings) == 1
        assert "actions/setup-node" in findings[0].message

    def test_only_the_first_action_block_is_checked(self, tmp_path: Path):
        # Later single-input illustrations must stay quiet, or the rule becomes a nuisance.
        from tests.lint.action_docs import find_missing_prereqs

        page = tmp_path / "page.md"
        page.write_text(
            "```yaml\n"
            "- uses: actions/setup-node@v4\n"
            "- run: npm install -g @anthropic-ai/claude-code\n"
            "- uses: UiPath/coder_eval@v0\n"
            "```\n\n"
            "Score floor:\n\n"
            '```yaml\n- uses: UiPath/coder_eval@v0\n  with:\n    minimum-task-score: "0.8"\n```\n',
            encoding="utf-8",
        )
        assert find_missing_prereqs([page]) == []

    def test_prereq_skip_marker_opts_out(self, tmp_path: Path):
        from tests.lint.action_docs import find_missing_prereqs

        page = tmp_path / "page.md"
        page.write_text(
            "<!-- lint-skip: action-prereq: illustrative fragment -->\n```yaml\n- uses: UiPath/coder_eval@v0\n```\n",
            encoding="utf-8",
        )
        assert find_missing_prereqs([page]) == []

    def test_page_without_the_action_is_ignored(self, tmp_path: Path):
        from tests.lint.action_docs import find_missing_prereqs

        page = tmp_path / "page.md"
        page.write_text("```yaml\n- uses: actions/checkout@v6\n```\n", encoding="utf-8")
        assert find_missing_prereqs([page]) == []

    def test_catches_the_nothing_to_install_regression(self, tmp_path: Path):
        # The exact sentence this rule exists for.
        from tests.lint.action_docs import find_unscoped_absolute_claims

        page = tmp_path / "page.md"
        page.write_text(
            "you reference it by repo path — there is nothing to install:\n\n"
            "```yaml\n- uses: UiPath/coder_eval@v0\n```\n",
            encoding="utf-8",
        )
        findings = find_unscoped_absolute_claims([page])
        assert len(findings) == 1
        assert "nothing to install" in findings[0].message

    def test_scoped_claim_is_allowed(self, tmp_path: Path):
        from tests.lint.action_docs import find_unscoped_absolute_claims

        page = tmp_path / "page.md"
        page.write_text(
            "you reference it by repo path — there is no Marketplace install step:\n\n"
            "```yaml\n- uses: UiPath/coder_eval@v0\n```\n",
            encoding="utf-8",
        )
        assert find_unscoped_absolute_claims([page]) == []

    def test_claim_far_from_a_snippet_is_ignored(self, tmp_path: Path):
        from tests.lint.action_docs import find_unscoped_absolute_claims

        page = tmp_path / "page.md"
        page.write_text(
            "there is nothing to install\n" + "\n" * 40 + "```yaml\n- uses: UiPath/coder_eval@v0\n```\n",
            encoding="utf-8",
        )
        assert find_unscoped_absolute_claims([page]) == []

    def test_catches_a_renamed_listing(self, tmp_path: Path):
        from tests.lint.action_docs import find_slug_mismatches

        page = tmp_path / "page.md"
        page.write_text("[coder_eval](https://github.com/marketplace/actions/coder_eval)\n", encoding="utf-8")
        assert find_slug_mismatches([page], "coder_eval") == []
        assert len(find_slug_mismatches([page], "coder eval x")) == 1

    def test_shields_label_must_decode_to_the_listing_name(self, tmp_path: Path):
        from tests.lint.action_docs import decode_shields_label, find_slug_mismatches

        # A single `_` renders as a space, which is why the badge needs the doubled form.
        assert decode_shields_label("coder__eval") == "coder_eval"
        assert decode_shields_label("coder_eval") == "coder eval"

        page = tmp_path / "page.md"
        page.write_text(
            "[![m](https://img.shields.io/badge/marketplace-coder_eval-2ea44f.svg)](https://x)\n",
            encoding="utf-8",
        )
        findings = find_slug_mismatches([page], "coder_eval")
        assert len(findings) == 1
        assert "displays as 'coder eval'" in findings[0].message


@pytest.mark.lint
class TestCE032CriteriaPathSeam:
    """CE032 fires on a criterion checker joining a path onto sandbox_dir."""

    CRITERION_FILE = "/repo/src/coder_eval/criteria/file_check.py"

    @staticmethod
    def _run(src: str, filepath: str):
        import ast

        from tests.lint.rules.ce032_criteria_path_seam import CriteriaPathSeam

        return CriteriaPathSeam(filepath).check(ast.parse(src))

    def test_flags_direct_join(self):
        violations = self._run("agent_path = sandbox.sandbox_dir / criterion.agent_file", self.CRITERION_FILE)
        assert len(violations) == 1
        assert "bypassing the path seam" in violations[0].message

    def test_flags_join_with_literal(self):
        assert self._run("p = self.sandbox.sandbox_dir / 'solution.py'", self.CRITERION_FILE)

    def test_allows_reading_the_root_without_joining(self):
        assert not self._run("if not sandbox.sandbox_dir:\n    return None", self.CRITERION_FILE)

    def test_allows_the_seam(self):
        assert not self._run("content = sandbox.get_file_content(criterion.path)", self.CRITERION_FILE)

    def test_scoped_to_the_criteria_package(self):
        # Sandbox itself, and non-criteria consumers, legitimately join onto the root.
        assert not self._run(
            "target = self.sandbox_dir / path",
            "/repo/src/coder_eval/sandbox.py",
        )
        assert not self._run(
            "target = sandbox.sandbox_dir / path",
            "/repo/src/coder_eval/orchestrator.py",
        )


@pytest.mark.lint
class TestCE034ArmedPositiveRequiresSuccess:
    """CE034 — an armed, live-passable `command_executed` must require success.

    `require_success` defaults to False, so a crashed invocation counts. On an armed
    positive criterion (`min_count > 0`, no `max_count`) that call live-PASSES,
    `stop_early.on_pass: stop` ends the run, and FIRED-ONLY gating consults only the
    armed subset — so the run reports SUCCESS past every unarmed criterion.

    Scope: pass-capable instances only, read off the model's own
    `live_decidable_polarities()`. A fail-only negative (`min_count: 0, max_count: 0`)
    must NOT set `require_success`: a forbidden call that failed is still a call.

    Rationale: .claude/notes/lint-rules.md § CE034
    """

    ROOT = Path(__file__).parent.parent

    @staticmethod
    def _offenders(task) -> list[str]:
        """Armed, pass-capable command_executed criteria that don't require success."""
        from coder_eval.models import CommandExecutedCriterion

        return [
            c.description
            for c in task.success_criteria
            if isinstance(c, CommandExecutedCriterion)
            and c.stop_early is not None
            and "pass" in c.live_decidable_polarities()
            and not c.require_success
        ]

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in (Path(__file__).parent.parent / "tasks").rglob("*.yaml") if p.name != "metadata.yaml"),
        ids=lambda p: p.relative_to(Path(__file__).parent.parent).as_posix(),
    )
    def test_repo_tasks_arm_only_success_requiring_positives(self, path: Path):
        from coder_eval.orchestration.task_loader import load_task

        task, _ = load_task(path)
        offenders = self._offenders(task)
        assert not offenders, (
            f"{path}: armed criteria {offenders} can live-PASS on an invocation that FAILED "
            "(require_success defaults to False). Under FIRED-ONLY armed gating that reports "
            "SUCCESS while bypassing every unarmed criterion. Set `require_success: true`."
        )

    def test_detects_an_armed_positive_without_require_success(self):
        from coder_eval.models import TaskDefinition

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            success_criteria=[
                {
                    "type": "command_executed",
                    "description": "ran the script",
                    "command_pattern": "python app\\.py",
                    "min_count": 1,
                    "stop_early": {"on_pass": "stop"},
                }
            ],
        )
        assert self._offenders(task) == ["ran the script"]

    def test_fail_only_negative_is_not_constrained(self):
        # The distractor shape: fail-only, so it can never live-PASS on a crashed
        # command, and requiring success would hide the forbidden calls it hunts.
        from coder_eval.models import TaskDefinition

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            success_criteria=[
                {
                    "type": "command_executed",
                    "description": "never called curl",
                    "command_pattern": "curl",
                    "min_count": 0,
                    "max_count": 0,
                    "stop_early": {},
                }
            ],
        )
        assert self._offenders(task) == []

    def test_unarmed_positive_is_not_constrained(self):
        # No stop_early block => not armed => a generous default cannot truncate a
        # run or bypass a gate, so this rule deliberately says nothing about it.
        from coder_eval.models import TaskDefinition

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            success_criteria=[
                {
                    "type": "command_executed",
                    "description": "ran the script",
                    "command_pattern": "python app\\.py",
                    "min_count": 1,
                }
            ],
        )
        assert self._offenders(task) == []


# Every surface that teaches an agent to read a run record by hand. Each tells it to
# build a compact per-task summary with `jq`, so each hardcodes a `task.json` field
# vocabulary that nothing otherwise ties to the models. A tuple, not a single path:
# this list held two entries until the repo-local `coder-eval-run-analysis` twin was
# retired in favour of the shipped skill, and a second consumer would drift the same way.
RUN_RECORD_CONSUMERS = ("plugins/coder-eval/skills/analyze/SKILL.md",)

# Words that are jq syntax or builtins rather than record fields.
# fmt: off
_JQ_WORDS = frozenset([
    "and", "or", "not", "if", "then", "elif", "else", "end", "null", "true", "false",
    "length", "all", "any", "select", "map", "keys", "add", "empty", "type", "tostring",
    "tonumber", "join", "split", "sort", "sort_by", "group_by", "unique", "min", "max",
    "reduce", "foreach", "try", "catch", "def", "as", "import", "include", "limit",
    "first", "last", "range", "floor", "ceil", "has", "in", "with_entries", "to_entries",
    "from_entries", "flatten", "contains", "startswith", "endswith", "test", "capture",
])
# fmt: on

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A dot NOT preceded by an identifier char opens a new path, so this captures the HEAD
# of each chain only: `.total_token_usage.input_tokens` yields `total_token_usage`.
_PATH_HEAD = re.compile(r"(?<![A-Za-z0-9_)\]])\.([A-Za-z_][A-Za-z0-9_]*)")

# `analyze` carries a `| Current runs | Older runs | Where |` table, because a run written
# before the rename spells two of these differently. The third cell is load-bearing: only
# a TOP-LEVEL key is a model field with a `validation_alias`. `max_iterations` is a key in
# the free-form `task_config` dict and in no `AliasChoices`, so a guard over the whole table
# would be unsatisfiable and get "fixed" by deleting the row. The shipped table keeps the
# scoping visible: an author adding a row has to say which kind of key it is.
_TOP_LEVEL_CELL = "top-level record key"


def _legacy_top_level_keys(text: str) -> set[str]:
    """Legacy TOP-LEVEL record keys the two-generation table names, backticks stripped."""
    keys: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) == 3 and cells[2] == _TOP_LEVEL_CELL:
            keys.add(cells[1].strip("`"))
    return keys


def _record_fields_referenced(block: str) -> set[str]:
    """Names the block reads off a run record: bare jq shorthand keys + path heads."""
    names = set()
    for m in _IDENT.finditer(block):
        before, after = block[: m.start()], block[m.end() :].lstrip()
        if before.endswith(".") or before[-1:].isalnum() or before[-1:] == "_":
            continue  # a chain segment, handled by _PATH_HEAD
        if after.startswith((":", "(")) or m.group() in _JQ_WORDS:
            # `name:` is an OUTPUT key being computed (`total_cost_usd: .total_token_usage…`),
            # not a lookup — only bare `{task_id, final_status}` shorthand pulls a field through.
            continue
        names.add(m.group())
    return names | {m.group(1) for m in _PATH_HEAD.finditer(block) if m.group(1) not in _JQ_WORDS}


@pytest.mark.lint
class TestRunRecordFieldVocabulary:
    """Every task.json field the run-analysis surfaces name must exist on the models.

    `jq` yields `null` for a missing key instead of failing, so a wrong field name
    ships as a table of nulls, not an error.

    Scope: only fenced blocks that mention `success_criteria_results`, and only the
    HEAD of each dotted path — `task_config` is a free-form dict, so deeper segments
    are unverifiable. The allowed set unions the run-level and criterion-level models
    instead of tracking each expression's scope, so a name valid on only one of those
    models passes in any scope.

    Rationale: .claude/notes/lint-rules.md § TestRunRecordFieldVocabulary
    """

    @staticmethod
    def _known_fields() -> set[str]:
        from coder_eval.models import ClassificationCriterionResult, CriterionResult, EvaluationResult

        return {
            name
            for model in (EvaluationResult, CriterionResult, ClassificationCriterionResult)
            for name in model.model_json_schema(mode="serialization").get("properties", {})
        }

    @staticmethod
    def _summary_blocks(text: str) -> list[str]:
        blocks, current, inside = [], [], False
        for line in text.splitlines():
            if line.strip().startswith("```"):
                if inside:
                    blocks.append("\n".join(current))
                current, inside = [], not inside
                continue
            if inside:
                current.append(line)
        return [b for b in blocks if "success_criteria_results" in b]

    @pytest.mark.parametrize("relpath", RUN_RECORD_CONSUMERS)
    def test_documented_task_json_fields_exist_on_the_models(self, relpath: str):
        doc = Path(__file__).parent.parent / relpath
        blocks = self._summary_blocks(doc.read_text(encoding="utf-8"))
        assert blocks, (
            f"{relpath}: no fenced block mentioning `success_criteria_results` — either the "
            "summary-extraction program was removed or renamed, and this guard is now inert"
        )
        known = self._known_fields()
        for block in blocks:
            unknown = sorted(_record_fields_referenced(block) - known)
            assert not unknown, (
                f"{relpath}: {unknown} are read off a run record but exist on neither "
                "EvaluationResult nor CriterionResult. jq yields null for a missing key, so this "
                "ships as a summary full of nulls rather than an error. Check the real field name "
                "(turn records are `iterations`; tokens and cost live under `total_token_usage`; "
                "the turn cap under `task_config.resolved.run_limits`; a criterion's type is "
                "`criterion_type` and it passes when `score >= pass_threshold`)."
            )

    def test_legacy_keys_named_by_analyze_are_real_model_aliases(self):
        # The skill now tells the agent that older runs spell two keys differently, which
        # is the opposite failure from the one above: not a name that never existed, but a
        # name that existed and was renamed. A wrong legacy name is just as silent — jq
        # yields null for it too — so every legacy TOP-LEVEL key the skill names must be a
        # name the loader genuinely still accepts. Derived from `AliasChoices` on the model,
        # so a third generation is one model edit and this guard follows it.
        from pydantic import AliasChoices

        from coder_eval.models import EvaluationResult

        accepted = {
            choice
            for info in EvaluationResult.model_fields.values()
            if isinstance(info.validation_alias, AliasChoices)
            for choice in info.validation_alias.choices
            if isinstance(choice, str)
        }
        skill = PLUGIN_ROOT / "skills" / "analyze" / "SKILL.md"
        named = _legacy_top_level_keys(skill.read_text(encoding="utf-8"))
        assert named, (
            f"{skill}: no `| … | … | {_TOP_LEVEL_CELL} |` row — either the two-generation "
            "table was removed or its third cell was reworded, and this guard is now inert"
        )
        unknown = sorted(named - accepted)
        assert not unknown, (
            f"{skill} presents {unknown} as legacy top-level key(s), but the loader accepts "
            f"only {sorted(accepted)} (read off EvaluationResult's validation_alias). An "
            "invented legacy name reads back as null exactly like a current one would."
        )

    def test_analyze_does_not_deny_the_legacy_key_absolutely(self):
        # A flat "There is no top-level `turns`" is true of current runs and false of
        # anything written before the rename — it tells an agent reading a real older run
        # that its correct extraction is wrong. The four OTHER names in that sentence were
        # never top-level in any generation and are denied on purpose; rewriting the
        # sentence must not take them with it.
        text = " ".join((PLUGIN_ROOT / "skills" / "analyze" / "SKILL.md").read_text(encoding="utf-8").split())
        assert "There is no top-level `turns`" not in text, (
            "analyze denies the legacy `turns` key absolutely again — it is what runs "
            "written before the rename actually carry. Make it conditional on the file."
        )
        assert "`iterations`" in text, "analyze no longer names `iterations` as the current key"
        denial = text.partition("There is no top-level")[2].partition(".")[0]
        assert denial, "analyze lost the never-top-level denial sentence entirely"
        for name in ("`total_tokens`", "`total_cost_usd`", "`max_turns`", "`criteria_count`"):
            assert name in denial, (
                f"analyze stopped denying a top-level {name}, which is absent in EVERY "
                "generation — collateral damage from making the `turns` clause conditional"
            )

    def test_catches_the_vocabulary_that_actually_shipped(self):
        # Mutation guard: the exact block both files carried before this was fixed.
        original = """
        {task_id, final_status, weighted_score, duration_seconds, total_cost_usd,
         total_tokens, assistant_turn_count, max_turns, max_turns_exhausted,
         iteration_count, model_used, criteria_count, all_criteria_perfect,
         failed_criteria: [{type, description, score, error_excerpt}]}
        """
        caught = _record_fields_referenced(original) - self._known_fields()
        assert {"total_tokens", "assistant_turn_count", "criteria_count", "all_criteria_perfect"} <= caught


@pytest.mark.lint
class TestGeneratedSurfaceEngine:
    """The write/diff engine both generated-surface checkers (CE028, CE033) route through.

    Extracted from two near-verbatim copies. The copies had diverged in exactly one
    respect — only the plugin-reference one created a missing target (and its parents),
    because it was the only surface whose file might not exist yet. The shared engine
    keeps that more general behaviour, so these tests pin it for both callers.
    """

    def test_write_all_creates_missing_targets_including_parents(self, tmp_path: Path):
        from tests.lint.generated import write_all

        target = tmp_path / "nested" / "deeper" / "out.md"
        assert write_all({target: "body\n"}) == [target]
        assert target.read_text(encoding="utf-8") == "body\n"

    def test_write_all_leaves_an_already_current_file_untouched(self, tmp_path: Path):
        from tests.lint.generated import write_all

        target = tmp_path / "out.md"
        write_all({target: "body\n"})
        before = target.stat().st_mtime_ns
        assert write_all({target: "body\n"}) == [target]
        assert target.stat().st_mtime_ns == before, "an unchanged file must not be rewritten"

    def test_diff_all_is_empty_when_disk_matches(self, tmp_path: Path):
        from tests.lint.generated import diff_all

        target = tmp_path / "out.md"
        target.write_text("body\n", encoding="utf-8")
        assert diff_all({target: "body\n"}) == {}

    def test_diff_all_reports_a_missing_file_as_full_drift(self, tmp_path: Path):
        from tests.lint.generated import diff_all

        # A generated file that was never written is drift, not a crash — the diff has to
        # render rather than raise, or `make lint` fails with a traceback instead of a fix.
        target = tmp_path / "out.md"
        findings = diff_all({target: "body\n"})
        assert list(findings) == [str(target)]
        assert "+body" in findings[str(target)]


@pytest.mark.lint
class TestCE035WorkflowOutputParity:
    """CE035 — a `steps.<id>.outputs.<key>` / `needs.<job>.outputs.<key>` reference must
    resolve to a key its writer actually produces.

    Reasons over workflow YAML + embedded shell, so it lives here, not in the AST runner.

    Rationale: .claude/notes/lint-rules.md § CE035
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_all_workflow_output_refs_resolve(self):
        from tests.lint.workflow_outputs import find_unresolved_output_refs, workflow_paths

        findings = find_unresolved_output_refs(workflow_paths(self.REPO_ROOT), self.REPO_ROOT)
        assert not findings, "unresolvable workflow output references:\n" + "\n".join(f"  {f}" for f in findings)

    def test_catches_an_unwritten_step_output(self, tmp_path: Path):
        """The exact shape of the shipped bug: reading a key the writer never echoes."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "w.yml").write_text(
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - id: parity\n"
            "        run: |\n"
            "          {\n"
            '            echo "pin=$PIN"\n'
            '            echo "newest=$VERSION"\n'
            '          } >> "$GITHUB_OUTPUT"\n'
            "      - env:\n"
            "          TAG_REF: v${{ steps.parity.outputs.version }}\n"
            "          PIN_REF: ${{ steps.parity.outputs.pin }}\n"
            "        run: echo hi\n",
            encoding="utf-8",
        )
        findings = find_unresolved_output_refs([wf / "w.yml"], tmp_path)
        assert len(findings) == 1, [str(f) for f in findings]
        assert "outputs.version` is never written" in findings[0].message
        assert "['newest', 'pin']" in findings[0].message

    def test_catches_a_missing_step_id_and_an_undeclared_needs_output(self, tmp_path: Path):
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  a:\n"
            "    outputs:\n"
            "      version: ${{ steps.ver.outputs.version }}\n"
            "    steps:\n"
            "      - id: ver\n"
            '        run: echo "version=1.2.3" >> "$GITHUB_OUTPUT"\n'
            "  b:\n"
            "    if: needs.a.outputs.released_version != ''\n"
            "    steps:\n"
            "      - run: echo ${{ steps.nope.outputs.x }}\n",
            encoding="utf-8",
        )
        messages = [f.message for f in find_unresolved_output_refs([wf], tmp_path)]
        assert any("does not exist in this job" in m for m in messages), messages
        assert any("needs.a.outputs.released_version` is not declared" in m for m in messages), messages

    def test_skips_third_party_actions_and_unreadable_writers(self, tmp_path: Path):
        """Boundaries that keep the rule sound: a pinned action's outputs are not on disk,
        and a body that writes outputs from an embedded interpreter is not guessed at."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - id: app-token\n"
            "        uses: actions/create-github-app-token@abc123\n"
            "      - id: py\n"
            "        run: |\n"
            '          python3 -c \'import os; open(os.environ["GITHUB_OUTPUT"], "a")\'\n'
            "      - run: echo ${{ steps.app-token.outputs.token }} ${{ steps.py.outputs.whatever }}\n",
            encoding="utf-8",
        )
        assert find_unresolved_output_refs([wf], tmp_path) == []

    def test_catches_an_undeclared_local_composite_output(self, tmp_path: Path):
        """The `uses: ./` arm: outputs ARE on disk, so a typo against them is enumerable.
        Without this, deleting the composite branch leaves the suite green."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        (tmp_path / "action.yml").write_text("name: coder_eval\noutputs:\n  run-dir:\n    value: x\n", encoding="utf-8")
        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - id: gate\n"
            "        uses: ./\n"
            "      - run: echo ${{ steps.gate.outputs.rundir }} ${{ steps.gate.outputs.run-dir }}\n",
            encoding="utf-8",
        )
        findings = find_unresolved_output_refs([wf], tmp_path)
        assert len(findings) == 1, [str(f) for f in findings]
        assert "outputs.rundir`" in findings[0].message
        assert "['run-dir']" in findings[0].message, "the message must name the real outputs"

    def test_catches_a_reference_to_a_step_that_writes_no_outputs(self, tmp_path: Path):
        """A `run:` step that never touches $GITHUB_OUTPUT writes nothing — distinct from
        the 'unreadable writers' skip, and the branch that reports it (`writes no outputs`)
        was otherwise unexercised."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - id: quiet\n"
            "        run: echo 'this step sets nothing'\n"
            "      - run: echo ${{ steps.quiet.outputs.anything }}\n",
            encoding="utf-8",
        )
        findings = find_unresolved_output_refs([wf], tmp_path)
        assert len(findings) == 1, [str(f) for f in findings]
        assert "writes no outputs" in findings[0].message

    def test_catches_a_needs_reference_to_a_nonexistent_job(self, tmp_path: Path):
        """A typo'd job name fails identically to a typo'd key — it expands to '' — and is
        just as enumerable, so it is a finding rather than a deferral to actionlint (which
        this repo documents as advisory, not a gate)."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  release:\n"
            "    outputs:\n"
            "      version: ${{ steps.v.outputs.version }}\n"
            "    steps:\n"
            "      - id: v\n"
            '        run: echo "version=1.0.0" >> "$GITHUB_OUTPUT"\n'
            "  promote:\n"
            "    needs: [release]\n"
            "    if: needs.relase.outputs.version != ''\n"
            "    steps:\n"
            "      - run: echo hi\n",
            encoding="utf-8",
        )
        findings = find_unresolved_output_refs([wf], tmp_path)
        assert len(findings) == 1, [str(f) for f in findings]
        assert "names job 'relase', which does not exist" in findings[0].message
        assert "['promote', 'release']" in findings[0].message

    def test_a_dynamic_printf_writer_is_unreadable_not_a_bogus_key(self, tmp_path: Path):
        """The writer scan reads no key from a format string, never its conversion letter.

        `printf "%s=%s\\n"` must not yield the key `s`: a wrong non-empty set defeats "no readable key => skip"
        and false-FAILS a correct workflow, the one direction the docstring promises the rule never takes."""
        from tests.lint.workflow_outputs import _written_keys, find_unresolved_output_refs

        assert _written_keys({"run": 'printf "%s=%s\\n" "$K" "$V" >> "$GITHUB_OUTPUT"'}) is None
        assert _written_keys({"run": 'echo "pin=$PIN" >> "$GITHUB_OUTPUT"'}) == {"pin"}

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"
            "  j:\n"
            "    steps:\n"
            "      - id: dyn\n"
            '        run: printf "%s=%s\\n" "$K" "$V" >> "$GITHUB_OUTPUT"\n'
            "      - run: echo ${{ steps.dyn.outputs.pin }}\n",
            encoding="utf-8",
        )
        assert find_unresolved_output_refs([wf], tmp_path) == []

    def test_finding_reports_the_line_of_the_offending_reference(self, tmp_path: Path):
        """`Finding.line` is what sends a developer to the right place; nothing asserted
        it, so it could regress to a constant 1 with a green suite."""
        from tests.lint.workflow_outputs import find_unresolved_output_refs

        wf = tmp_path / "w.yml"
        wf.write_text(
            "jobs:\n"  # 1
            "  j:\n"  # 2
            "    steps:\n"  # 3
            "      - id: s\n"  # 4
            '        run: echo "a=1" >> "$GITHUB_OUTPUT"\n'  # 5
            "      - run: echo hi\n"  # 6
            "      - run: echo ${{ steps.s.outputs.b }}\n",  # 7
            encoding="utf-8",
        )
        findings = find_unresolved_output_refs([wf], tmp_path)
        assert len(findings) == 1
        assert findings[0].line == 7, f"expected line 7, got {findings[0].line}"
        assert str(findings[0]).startswith(f"{wf}:7 — ")


@pytest.mark.lint
class TestCE036LiveVerdictContract:
    """CE036 — every live-observable criterion's `live_verdict` must be deterministic
    and monotonic.

    `EarlyStopWatcher` latches verdicts, defers the fail-stop, and attributes pass-stop
    flips against the previous round — all correct only while `live_verdict` never
    contradicts an earlier decision and never varies for identical input.

    Monotonicity over arbitrary Python is undecidable, so there is no sound static rule
    to write. This replays each criterion against every prefix of a recorded trajectory
    and asserts the property directly. The fixture table lives in
    `tests/lint/live_verdict_contract.py`; the coverage checks below are what stop it
    from decaying into a vacuous always-"undecided" replay.

    Honest limit (documented on the helper module too): this proves the contract on the
    trajectories an author supplied, not in general.

    Rationale: .claude/notes/lint-rules.md § CE036
    """

    def test_real_criteria_honor_the_contract(self):
        """Every case for every live criterion type, replayed prefix by prefix."""
        from coder_eval.criteria import CriterionRegistry, init_criteria
        from tests.lint.live_verdict_contract import CASES, contract_violations

        init_criteria(validate=False)
        violations = [
            violation
            for criterion_type, cases in CASES.items()
            for case in cases
            for violation in contract_violations(CriterionRegistry.get_checker(criterion_type)(), case)
        ]
        assert not violations, "live_verdict contract violations:\n" + "\n".join(f"  {v}" for v in violations)

    def test_every_live_criterion_type_has_cases(self):
        """A new LiveSuccessCriterion with no fixtures enforces nothing — fail instead."""
        from tests.lint.live_verdict_contract import missing_case_types

        missing = missing_case_types()
        assert not missing, (
            "live-observable criterion types with no live_verdict contract cases: "
            + ", ".join(missing)
            + "\n\nAdd ContractCase entries to CASES in tests/lint/live_verdict_contract.py demonstrating "
            + "every polarity the type's instances can decide."
        )

    def test_fixtures_exercise_every_decidable_polarity(self):
        """Claiming a polarity is live-decidable but never demonstrating it is a gap."""
        from tests.lint.live_verdict_contract import polarity_gaps

        gaps = polarity_gaps()
        assert not gaps, "untested live_verdict decision paths:\n" + "\n".join(f"  {g}" for g in gaps)

    # --- The harness must actually fire; a green replay proves nothing on its own --- #

    @staticmethod
    def _positive_case(label: str, reaches: str):
        from coder_eval.models import SkillTriggeredCriterion
        from tests.lint.live_verdict_contract import ContractCase, cmd

        return ContractCase(
            label=label,
            criterion=SkillTriggeredCriterion(
                type="skill_triggered",
                description="synthetic",
                skill_name="alpha",
                expected_skill="alpha",
            ),
            commands=(
                cmd("Bash", {"command": "ls"}, sequence_number=0),
                cmd("Bash", {"command": "pwd"}, sequence_number=1),
            ),
            reaches=reaches,
        )

    @staticmethod
    def _checker(live_verdict_impl):
        from coder_eval.criteria.base import BaseCriterion

        class _Synthetic(BaseCriterion):
            criterion_type = "synthetic_live"

            def _check_impl(self, criterion, sandbox, reference_code=None, *, turn_records=None, context=None):
                raise NotImplementedError

            def live_verdict(self, criterion, turn_records):
                return live_verdict_impl(turn_records)

        return _Synthetic()

    def test_detects_a_non_monotonic_live_verdict(self):
        """Decides "pass" on a short prefix, then contradicts itself on a longer one."""
        from tests.lint.live_verdict_contract import contract_violations

        checker = self._checker(lambda records: "pass" if len(records[0].commands) == 1 else "undecided")
        violations = contract_violations(checker, self._positive_case("synthetic", "undecided"))
        assert any("NON-MONOTONIC" in v for v in violations), violations

    def test_detects_a_non_deterministic_live_verdict(self):
        """Same input, different answer — e.g. a wall-clock or RNG read."""
        from tests.lint.live_verdict_contract import contract_violations

        flips = iter(range(1000))
        checker = self._checker(lambda _records: "pass" if next(flips) % 2 else "undecided")
        violations = contract_violations(checker, self._positive_case("synthetic", "undecided"))
        assert any("NON-DETERMINISTIC" in v for v in violations), violations

    def test_detects_a_raising_live_verdict(self):
        """A raise mid-walk becomes ONE labeled violation (case + prefix length) and the
        walk continues — the later prefixes still replay, so the terminal "pass" here is
        judged normally and the raise is the only breach reported."""
        from tests.lint.live_verdict_contract import contract_violations

        def raises_mid_trajectory(records):
            n = len(records[0].commands)
            if n == 1:
                raise ValueError("boom")
            return "pass" if n == 2 else "undecided"

        checker = self._checker(raises_mid_trajectory)
        violations = contract_violations(checker, self._positive_case("synthetic", "pass"))
        assert len(violations) == 1, violations
        assert "RAISED" in violations[0] and "prefix length 1" in violations[0], violations

    def test_a_raise_on_the_final_prefix_does_not_stack_a_phantom_reaches_breach(self):
        """The terminal prefix has no verdict when it raises, so the `reaches` and
        polarity checks are skipped rather than judging the PREVIOUS prefix's stale
        verdict — which would report a second, derived breach on top of the real one."""
        from tests.lint.live_verdict_contract import contract_violations

        def raises_at_the_end(records):
            if len(records[0].commands) == 2:
                raise ValueError("boom")
            return "undecided"

        checker = self._checker(raises_at_the_end)
        # The case declares "pass"; the stale value from prefix 1 is "undecided", so the
        # unguarded comparison would append a phantom "reaches" violation here.
        violations = contract_violations(checker, self._positive_case("synthetic", "pass"))
        assert len(violations) == 1, violations
        assert "RAISED" in violations[0] and "prefix length 2" in violations[0], violations

    def test_detects_a_fixture_that_stopped_exercising_its_decision_path(self):
        """Fixture rot: the case claims a decision the trajectory does not reach."""
        from tests.lint.live_verdict_contract import contract_violations

        checker = self._checker(lambda _records: "undecided")
        violations = contract_violations(checker, self._positive_case("synthetic", "pass"))
        assert any("declares 'pass'" in v for v in violations), violations

    def test_detects_a_verdict_outside_the_instance_declared_polarities(self):
        """A positive skill_triggered instance can only live-pass; deciding "fail" means
        the watcher would treat a live trigger as inert."""
        from tests.lint.live_verdict_contract import contract_violations

        checker = self._checker(lambda _records: "fail")
        violations = contract_violations(checker, self._positive_case("synthetic", "fail"))
        assert any("live_decidable_polarities" in v for v in violations), violations

    def test_detects_a_live_type_with_no_cases(self):
        """The completeness check must fail on an empty table, not pass vacuously.

        Compared against the registry, not a hardcoded list: pinning today's type
        names would red THIS test the moment someone adds a live criterion — at
        exactly the moment `test_every_live_criterion_type_has_cases` is already
        failing them with the actionable message, pointing at the wrong file.
        """
        from tests.lint.live_verdict_contract import live_criterion_types, missing_case_types

        expected = sorted(live_criterion_types())
        assert expected, "the union walk found no live criterion types — the check would pass vacuously"
        assert missing_case_types({}) == expected

    def test_detects_an_all_undecided_fixture_set(self):
        """A type whose only case never decides claims coverage it does not have."""
        from tests.lint.live_verdict_contract import polarity_gaps

        gaps = polarity_gaps({"skill_triggered": (self._positive_case("synthetic", "undecided"),)})
        assert len(gaps) == 1
        assert "'pass'" in gaps[0]

    def test_real_criteria_hold_under_permutation(self):
        """Determinism + monotonicity must survive seeded reorderings of every case."""
        from coder_eval.criteria import CriterionRegistry, init_criteria
        from tests.lint.live_verdict_contract import CASES, permuted_violations

        init_criteria(validate=False)
        violations = [
            violation
            for criterion_type, cases in CASES.items()
            for case in cases
            for violation in permuted_violations(CriterionRegistry.get_checker(criterion_type)(), case)
        ]
        assert not violations, "live_verdict permutation violations:\n" + "\n".join(f"  {v}" for v in violations)

    def test_permutation_layer_detects_an_order_sensitive_verdict(self):
        """A recency bug (verdict read off the LATEST command) is monotone on an
        ordering that happens to end with the match — only a reordering exposes it.
        This is the exact bug shape the counterfactual experiment injected."""
        from coder_eval.models import SkillTriggeredCriterion
        from tests.lint.live_verdict_contract import ContractCase, cmd, contract_violations, permuted_violations

        def recency_verdict(records):
            commands = records[0].commands
            if commands and commands[-1].parameters.get("command") == "pwd":
                return "pass"
            return "undecided"

        checker = self._checker(recency_verdict)
        case = ContractCase(
            label="synthetic recency",
            criterion=SkillTriggeredCriterion(
                type="skill_triggered",
                description="synthetic",
                skill_name="alpha",
                expected_skill="alpha",
            ),
            commands=(
                cmd("Bash", {"command": "ls"}, sequence_number=0),
                cmd("Bash", {"command": "cat x"}, sequence_number=1),
                cmd("Bash", {"command": "pwd"}, sequence_number=2),
            ),
            reaches="pass",
        )
        # Clean on the authored ordering (it decides only on the final prefix)...
        assert not [v for v in contract_violations(checker, case) if "NON-MONOTONIC" in v]
        # ...caught under permutation.
        violations = permuted_violations(checker, case)
        assert any("NON-MONOTONIC" in v for v in violations), violations

    def test_permutation_renumbers_so_a_sequence_sorting_checker_is_still_probed(self):
        """The watcher hands `live_verdict` a trajectory sorted by `sequence_number`
        (`EarlyStopWatcher._collect_verdicts`), so a checker may legitimately sort by it
        too. If the shuffle left the original numbers attached, that sort would undo
        every permutation and this layer would silently probe nothing. Renumbering keeps
        the same recency bug detectable through the sort."""
        from coder_eval.models import SkillTriggeredCriterion
        from tests.lint.live_verdict_contract import ContractCase, cmd, permuted_violations

        def sorted_recency_verdict(records):
            commands = sorted(records[0].commands, key=lambda c: c.sequence_number)
            if commands and commands[-1].parameters.get("command") == "pwd":
                return "pass"
            return "undecided"

        checker = self._checker(sorted_recency_verdict)
        case = ContractCase(
            label="synthetic recency behind a sequence sort",
            criterion=SkillTriggeredCriterion(
                type="skill_triggered",
                description="synthetic",
                skill_name="alpha",
                expected_skill="alpha",
            ),
            commands=(
                cmd("Bash", {"command": "ls"}, sequence_number=0),
                cmd("Bash", {"command": "cat x"}, sequence_number=1),
                cmd("Bash", {"command": "pwd"}, sequence_number=2),
            ),
            reaches="pass",
        )
        violations = permuted_violations(checker, case)
        assert any("NON-MONOTONIC" in v for v in violations), violations


@pytest.mark.lint
class TestCE044PluginManifestParity:
    """CE044 — the marketplace entry and the plugin manifest it points at are one surface.

    Every field the two manifests share must be identical, and an extra key on the
    marketplace entry fails unless ``MARKETPLACE_ONLY`` records why.

    Reasons over JSON files and a ``source`` path, so it is wired here rather than as a
    ``BaseRule`` in the AST runner.

    Rationale: .claude/notes/lint-rules.md § CE044
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_manifests_agree_on_every_shared_field(self):
        from tests.lint.plugin_manifest_parity import check

        findings = check(self.REPO_ROOT)
        assert not findings, "plugin/marketplace manifest parity violations:\n" + "\n".join(f"  {f}" for f in findings)

    def test_catches_a_one_sided_description_edit(self, tmp_path: Path):
        from tests.lint.plugin_manifest_parity import check

        self._write_pair(tmp_path, entry_extra={"description": "drifted"})
        findings = check(tmp_path)
        assert any("`description` differs" in f for f in findings), findings

    def test_catches_a_discovery_key_the_manifest_cannot_mirror(self, tmp_path: Path):
        from tests.lint.plugin_manifest_parity import check

        self._write_pair(tmp_path, entry_extra={"tags": ["skills", "evals"]})
        findings = check(tmp_path)
        assert any("`tags` has no counterpart" in f for f in findings), findings

    def test_catches_a_source_that_resolves_nowhere(self, tmp_path: Path):
        from tests.lint.plugin_manifest_parity import check

        self._write_pair(tmp_path, entry_extra={"source": "./plugins/gone"})
        findings = check(tmp_path)
        assert any("does not resolve" in f for f in findings), findings

    def test_a_matching_pair_is_clean(self, tmp_path: Path):
        from tests.lint.plugin_manifest_parity import check

        self._write_pair(tmp_path)
        assert check(tmp_path) == []

    @staticmethod
    def _write_pair(root: Path, entry_extra: dict | None = None) -> None:
        """Write a minimal in-parity marketplace/manifest pair, then apply ``entry_extra``."""
        shared = {
            "name": "demo",
            "displayName": "Demo",
            "description": "a demo plugin",
            "author": {"name": "UiPath"},
            "homepage": "https://example.invalid",
            "repository": "https://example.invalid/repo",
            "license": "Apache-2.0",
            "keywords": ["demo"],
        }
        entry = {**shared, "source": "./plugins/demo", "category": "testing", **(entry_extra or {})}
        manifest_dir = root / "plugins" / "demo" / ".claude-plugin"
        manifest_dir.mkdir(parents=True)
        (manifest_dir / "plugin.json").write_text(json.dumps({**shared, "version": "1.0.0"}), encoding="utf-8")
        market_dir = root / ".claude-plugin"
        market_dir.mkdir(parents=True)
        (market_dir / "marketplace.json").write_text(json.dumps({"name": "demo", "plugins": [entry]}), encoding="utf-8")


@pytest.mark.lint
class TestCE045PluginPathIsAPluginRoot:
    """CE045 — a claude-code local plugin path must name a plugin ROOT, not a skills dir.

    `agent.plugins: [{type: local, path: X}]` reaches the SDK as a plugin directory, so
    a skill resolves at `X/skills/<name>/SKILL.md`; one level deeper loads nothing and
    every activation suite reports recall 0.0. The unit under test is the VALUE: a path
    whose last segment is `skills` cannot be a plugin root. `KNOWN_BAD_LINES` is the
    incident record.

    SCOPE: `SKILL_SOURCE_PATH` assignments, plus literal local `path:` values in
    `tasks/` and `experiments/`. That is a limit, not a license: `$PLUGIN_PATH` (feeds
    `experiments/plugin-comparison.yaml`) is unlinted. The guard that reaches users is
    the runtime warning in `utils.process_plugins`; this rule keeps only this repo's
    shipped strings honest.

    Rationale: .claude/notes/lint-rules.md § CE045
    """

    REPO_ROOT = Path(__file__).parent.parent

    # Verbatim lines that shipped the wrong value, one per surface. The mutation guard
    # replays these through the FULL extract-then-predicate pipeline: a predicate checked
    # against hand-written strings the matcher can never produce leaves a form (like the
    # Actions one below) unreachable while the rule looks covered.
    KNOWN_BAD_LINES = (
        'export SKILL_SOURCE_PATH="$(pwd)/.claude/skills"',
        "#   export SKILL_SOURCE_PATH=/abs/path/to/.claude/skills",
        "  SKILL_SOURCE_PATH=${{ github.workspace }}/.claude/skills",
        "export SKILL_SOURCE_PATH=$HOME/repo/.claude/skills/",
    )

    # Value runs to end-of-line or a closing quote, NOT to the first space: the GitHub
    # Actions form `${{ github.workspace }}/.claude/skills` contains spaces INSIDE the
    # expression, and a whitespace-terminated pattern captured a bare `${{` — silently
    # exempting the highest-cost surface, the one `ci` writes into users' workflows.
    _ASSIGNMENT = re.compile(r"""SKILL_SOURCE_PATH\s*=\s*(?:"([^"]*)"|'([^']*)'|([^"'\n]*))""")

    # Every tracked file that can carry the token. Kept in step with the tree by
    # `test_globs_cover_every_file_naming_the_token`, so "globbed, not enumerated" is
    # true by construction rather than aspirational.
    _GLOBS = (
        "*.md",
        ".claude/**/*.md",
        "docs/**/*.md",
        "plugins/**/*.md",
        "plugins/**/*.yaml",
        "tasks/**/*.yaml",
        "tasks/**/*.yml",
        "experiments/**/*.yaml",
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
    )

    def _surfaces(self) -> list[Path]:
        found: set[Path] = set()
        for pattern in self._GLOBS:
            found.update(self.REPO_ROOT.glob(pattern))
        return sorted(found)

    @classmethod
    def _values(cls, line: str) -> list[str]:
        """Every SKILL_SOURCE_PATH value on one line, whichever quoting it uses.

        `finditer`, not `findall`: an unmatched alternation group is None here but an
        empty STRING in findall's tuples, so picking "the first non-None group" off a
        findall tuple silently selects the empty quoted branch every time.
        """
        values = []
        for match in cls._ASSIGNMENT.finditer(line):
            captured = next((g for g in match.groups() if g is not None), "")
            if captured.strip():
                values.append(captured.strip())
        return values

    @staticmethod
    def _is_skills_dir(value: str) -> bool:
        """Does this path's last segment name a skills directory rather than a plugin root?"""
        # Drop `${{ ... }}` expressions first: their inner spaces are not path separators,
        # and what matters is the literal tail written after them.
        literal = re.sub(r"\$\{\{.*?\}\}", "", value)
        return literal.rstrip("/").rsplit("/", 1)[-1] == "skills"

    def test_no_surface_points_skill_source_path_at_a_skills_dir(self):
        offenders: list[str] = []
        scanned = 0
        for path in self._surfaces():
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for value in self._values(line):
                    scanned += 1
                    if self._is_skills_dir(value):
                        offenders.append(f"{path.relative_to(self.REPO_ROOT)}:{lineno}: {value}")

        # Non-vacuity: a rule that silently matches nothing passes forever. If the docs
        # move or the plugin directory is renamed, fail here rather than go quiet.
        assert scanned, "CE045 found no SKILL_SOURCE_PATH assignment at all — the globs have gone stale"
        assert not offenders, (
            "SKILL_SOURCE_PATH must name a PLUGIN ROOT — a directory holding `skills/` — so the "
            "skill resolves at `<path>/skills/<name>/SKILL.md`. These point one level too deep, "
            "which loads no skills at all and reports recall 0.0 on every positive row:\n  "
            + "\n  ".join(offenders)
            + "\nFor `.claude/skills/my-skill/SKILL.md` the root is `.claude`, not `.claude/skills`."
        )

    def test_globs_cover_every_file_naming_the_token(self):
        """The "globbed, not enumerated" claim, made checkable.

        A surface that names the token but sits outside `_GLOBS` is unscanned, and the
        rule reports success over it. Deriving the expected set from the tracked tree
        means a new surface either falls inside the globs or fails the build.
        """
        tracked = subprocess.run(
            ["git", "grep", "-l", "SKILL_SOURCE_PATH", "--", "."],
            cwd=self.REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        covered = {p.relative_to(self.REPO_ROOT).as_posix() for p in self._surfaces()}
        # This file holds the corpus, so it names the token by construction.
        missed = [f for f in tracked if f not in covered and not f.endswith("tests/test_custom_lint.py")]
        assert not missed, (
            "these files name SKILL_SOURCE_PATH but no CE045 glob reaches them, so the rule "
            f"reports success over them: {missed}. Widen `_GLOBS`."
        )

    def test_literal_plugin_paths_are_plugin_roots(self):
        """Config surfaces that write a `path:` literal rather than the env var."""
        offenders: list[str] = []
        for pattern in ("tasks/**/*.yaml", "experiments/**/*.yaml"):
            for path in sorted(self.REPO_ROOT.glob(pattern)):
                offenders.extend(self._offending_paths_in(path))
        assert not offenders, (
            "A local plugin `path` must be a plugin root holding `skills/`, not the skills "
            "directory itself:\n  " + "\n  ".join(offenders)
        )

    def _offending_paths_in(self, path: Path) -> list[str]:
        import yaml

        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            return []  # malformed YAML is another rule's problem
        if not isinstance(doc, dict):
            return []
        blocks = [doc.get("agent")]
        blocks.append((doc.get("defaults") or {}).get("agent") if isinstance(doc.get("defaults"), dict) else None)
        for variant in doc.get("variants") or []:
            if isinstance(variant, dict):
                blocks.append(variant.get("agent"))

        found: list[str] = []
        for agent in blocks:
            if not isinstance(agent, dict):
                continue
            for plugin in agent.get("plugins") or []:
                if not isinstance(plugin, dict) or plugin.get("type") != "local":
                    continue
                value = str(plugin.get("path") or "")
                # Skip ONLY a bare variable reference, whose value lives elsewhere. A value
                # that merely STARTS with a variable still has a visible literal tail —
                # `$REPO_ROOT/.claude/skills` is exactly the bug, and a blanket `$` skip
                # waved it through.
                if not value or re.fullmatch(r"\$\{?\w+\}?/?", value):
                    continue
                if self._is_skills_dir(value):
                    # A fixture tree lives outside the repo, so relativize only when it applies.
                    label = path.relative_to(self.REPO_ROOT) if path.is_relative_to(self.REPO_ROOT) else path
                    found.append(f"{label}: {value}")
        return found

    def test_every_known_bad_line_is_caught_end_to_end(self):
        """The mutation guard: replay the real incident lines through extract + predicate.

        Asserting the predicate alone proved half the rule and hid the other half — the
        Actions form was structurally unreachable while a companion test wrote its
        truncated capture down as correct.
        """
        for line in self.KNOWN_BAD_LINES:
            values = self._values(line)
            assert values, f"matcher extracted nothing from {line!r}"
            assert any(self._is_skills_dir(v) for v in values), (
                f"CE045 would NOT flag the historical offender {line!r} (extracted {values!r})"
            )

    def test_the_fixed_forms_are_accepted(self):
        for line in (
            'export SKILL_SOURCE_PATH="$(pwd)/.claude"',
            "#   export SKILL_SOURCE_PATH=/abs/path/to/.claude",
            "  SKILL_SOURCE_PATH=${{ github.workspace }}/.claude",
        ):
            values = self._values(line)
            assert values, f"matcher extracted nothing from {line!r}"
            assert not any(self._is_skills_dir(v) for v in values), f"false positive on {line!r}"
        # A directory merely CONTAINING the word is a plugin root, not an offender.
        assert not self._is_skills_dir("my-skills")
        assert not self._is_skills_dir(".claude/skills/pdf-forms")

    def test_yaml_walk_flags_a_literal_tail_behind_a_variable(self, tmp_path: Path):
        """The tasks/experiments walk has no offender in-tree, so prove it on a fixture."""
        for value in (".claude/skills", "$REPO_ROOT/.claude/skills", "${REPO_ROOT}/skills/"):
            task = tmp_path / "t.yaml"
            task.write_text(
                f'task_id: t\nagent:\n  type: claude-code\n  plugins:\n    - type: local\n      path: "{value}"\n',
                encoding="utf-8",
            )
            assert self._offending_paths_in(task), f"walk missed {value!r}"

        # A bare variable reference carries no literal tail to judge.
        task = tmp_path / "bare.yaml"
        task.write_text(
            "task_id: t\nagent:\n  type: claude-code\n  plugins:\n"
            '    - type: local\n      path: "$SKILL_SOURCE_PATH"\n',
            encoding="utf-8",
        )
        assert not self._offending_paths_in(task)


class TestCE054EnvInfoKeyRoundTrip:
    """CE054 fires when an environment_info key is read with no writer anywhere.

    The rule shipped with only the whole-tree "finds nothing" scan, which cannot
    tell a rule that is CORRECT from one that can never fire — the exact failure
    its own docstring is about. The path form matters too: the rule scopes itself
    with a leading-separator regex, so a repo-relative path must still be in
    scope or a house-style test would pass vacuously.
    """

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/orchestrator.py"):
        import ast

        from tests.lint.rules.ce054_env_info_key_round_trip import EnvInfoKeyRoundTrip

        return EnvInfoKeyRoundTrip(filepath).check(ast.parse(src))

    def test_flags_a_get_with_no_writer(self):
        assert self._run('x = self.result.environment_info.get("no_such_key_anywhere")')

    def test_flags_a_subscript_read_with_no_writer(self):
        assert self._run('x = self.result.environment_info["no_such_key_anywhere"]')

    def test_allows_a_key_that_is_written_in_src(self):
        # reference_digest gained a writer; that is the whole point of the rule.
        assert not self._run('x = self.result.environment_info.get("reference_digest")')

    def test_allows_the_graded_by_prefix(self):
        assert not self._run('x = self.result.environment_info.get("graded_by_git_commit")')

    def test_ignores_a_computed_key(self):
        assert not self._run("x = self.result.environment_info.get(key)")

    def test_is_out_of_scope_outside_src(self):
        assert not self._run('x = r.environment_info.get("no_such_key_anywhere")', filepath="tests/test_thing.py")

    def test_scope_is_the_same_for_relative_and_absolute_paths(self):
        """A repo-relative path must be in scope, or every house-style test lies."""
        src = 'x = self.result.environment_info.get("no_such_key_anywhere")'
        relative = self._run(src, filepath="src/coder_eval/orchestrator.py")
        absolute = self._run(src, filepath="/home/u/repo/src/coder_eval/orchestrator.py")
        assert bool(relative) == bool(absolute) is True


class TestCE048NoInProcessTyperCommandCall:
    """CE048 fires on an in-process call to a Typer command function."""

    @staticmethod
    def _run(src: str, filepath: str = "tests/test_thing.py"):
        import ast

        from tests.lint.rules.ce048_no_in_process_typer_command_call import NoInProcessTyperCommandCall

        return NoInProcessTyperCommandCall(filepath).check(ast.parse(src))

    def test_flags_calling_a_command_function_directly(self):
        assert self._run("from coder_eval.cli.evaluate_command import evaluate_command\nevaluate_command(x)")

    def test_allows_the_plain_python_entry_point(self):
        assert not self._run("from coder_eval.cli.evaluate_command import run_evaluation\nrun_evaluation(x=1)")


class TestCE049NoScoreOrZero:
    """CE049 flags coalescing an unmeasured score into a real-looking number."""

    @staticmethod
    def _run(src: str):
        import ast

        from tests.lint.rules.ce049_no_score_or_zero import NoScoreOrZero

        return NoScoreOrZero("src/coder_eval/orchestrator.py").check(ast.parse(src))

    def test_flags_weighted_score_or_zero(self):
        assert self._run("x = float(result.weighted_score or 0.0)")

    def test_flags_a_bare_score_name_and_an_int_literal(self):
        assert self._run("x = score or 0")

    def test_flags_a_rate(self):
        assert self._run("x = summary.pass_rate or 0.0")

    def test_allows_an_explicit_none_branch(self):
        assert not self._run("x = 0.0 if result.weighted_score is None else result.weighted_score")

    def test_allows_a_non_numeric_fallback(self):
        assert not self._run('x = result.weighted_score or "n/a"')

    def test_ignores_an_unrelated_name(self):
        assert not self._run("x = retry_count or 0")


class TestCE050NoUnionGetattrProbe:
    """CE050 flags an untyped getattr probe for a discriminated-union field."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/orchestration/regrade.py"):
        import ast

        from tests.lint.rules.ce050_no_union_getattr_probe import NoUnionGetattrProbe

        return NoUnionGetattrProbe(filepath).check(ast.parse(src))

    def test_flags_the_command_probe(self):
        assert self._run('cmd = getattr(c, "command", None)')

    def test_allows_isinstance_narrowing(self):
        assert not self._run("cmd = c.command if isinstance(c, RunCommandCriterion) else None")

    def test_ignores_a_name_no_union_member_declares(self):
        assert not self._run('x = getattr(obj, "definitely_not_a_criterion_field", None)')

    def test_ignores_a_computed_key(self):
        assert not self._run("x = getattr(obj, name, None)")

    def test_is_out_of_scope_outside_src(self):
        assert not self._run('cmd = getattr(c, "command", None)', filepath="tests/test_thing.py")


class TestCE051NoDriverOverride:
    """CE051 flags a silent sandbox-driver rewrite."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/orchestration/regrade.py"):
        import ast

        from tests.lint.rules.ce051_no_driver_override import NoDriverOverride

        return NoDriverOverride(filepath).check(ast.parse(src))

    def test_flags_a_spread_model_validate(self):
        assert self._run('SandboxConfig.model_validate({**task.sandbox.model_dump(), "driver": "tempdir"})')

    def test_flags_model_copy_update(self):
        assert self._run('cfg.model_copy(update={"driver": "tempdir"})')

    def test_flags_setattr(self):
        assert self._run('setattr(cfg, "driver", "tempdir")')

    def test_flags_attribute_assignment(self):
        assert self._run('cfg.driver = "tempdir"')

    def test_allows_a_config_built_from_scratch(self):
        assert not self._run('SandboxConfig.model_validate({"driver": "tempdir"})')

    def test_allows_carrying_a_config_forward_unchanged(self):
        assert not self._run("task.sandbox.model_copy(deep=True)")

    def test_is_out_of_scope_in_the_model_module(self):
        assert not self._run(
            'cfg.model_copy(update={"driver": "tempdir"})',
            filepath="src/coder_eval/models/sandbox.py",
        )


class TestCE052ProcessLethalMustBeContainerGated:
    """CE052 flags an `os._exit` that is not gated on being in the container."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/cli/run_task_internal_command.py"):
        import ast

        from tests.lint.rules.ce052_process_lethal_must_be_container_gated import (
            ProcessLethalMustBeContainerGated,
        )

        return ProcessLethalMustBeContainerGated(filepath).check(ast.parse(src))

    def test_flags_an_ungated_exit(self):
        assert self._run("os._exit(137)")

    def test_flags_it_under_an_unrelated_guard(self):
        assert self._run("if stale:\n    os._exit(137)")

    def test_flags_it_in_the_else_arm_of_the_container_guard(self):
        """An inverted guard is the shape a well-meaning refactor produces."""
        src = 'if os.environ.get("CODER_EVAL_IN_CONTAINER") == "1":\n    pass\nelse:\n    os._exit(137)'
        assert self._run(src)

    def test_allows_a_gated_exit(self):
        src = 'if os.environ.get("CODER_EVAL_IN_CONTAINER") == "1":\n    os._exit(137)'
        assert not self._run(src)

    def test_allows_a_gate_written_with_the_constant(self):
        """The spelling the tree actually uses. A rule that saw only the literal
        would read the constant-based gate as NO gate and tell the author to
        paste the literal back — the rule arguing against the SSOT (and against
        CE056) it should be reinforcing."""
        src = 'if os.environ.get(IN_CONTAINER_ENV) == "1":\n    os._exit(137)'
        assert not self._run(src)

    def test_allows_it_nested_deeper_inside_the_gate(self):
        """The real site defines a function and a loop inside the guard."""
        src = (
            'if _os.environ.get("CODER_EVAL_IN_CONTAINER") == "1":\n'
            "\n"
            "    def _watch() -> None:\n"
            "        while True:\n"
            "            if stale:\n"
            "                _os._exit(137)\n"
        )
        assert not self._run(src)

    def test_is_out_of_scope_outside_the_package(self):
        assert not self._run("os._exit(137)", filepath="scripts/reap.py")

    def test_the_real_module_is_clean(self):
        """The rule must actually pass on the site it was written for — a rule
        that only ever fires on synthetic input proves nothing about the tree."""
        from pathlib import Path

        path = Path("src/coder_eval/cli/run_task_internal_command.py")
        source = path.read_text(encoding="utf-8")
        assert not self._run(source, filepath=str(path))
        assert "_os._exit(137)" in source, "the guarded call must still exist"


class TestCE061WindowViaCloseWindow:
    """CE061 flags a reducer that computes a generation window of its own.

    Every source string carries its own import line: the rule derives its
    constructor set from the module's own `coder_eval.models` imports (shared
    with CE060 via `_model_ctor`), so a bare `AssistantMessage(...)` with no
    import is correctly invisible to it.
    """

    _IMPORT = "from coder_eval.models import AssistantMessage\n"
    _HELPER = "from coder_eval.timing import close_window\n"

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/pi_agent.py"):
        import ast

        from tests.lint.rules.ce061_window_via_close_window import WindowViaCloseWindow

        return WindowViaCloseWindow(filepath).check(ast.parse(src))

    def test_flags_a_measured_window_without_the_helper(self):
        assert len(self._run(self._IMPORT + "m = AssistantMessage(generation_duration_ms=x)")) == 1

    def test_allows_a_measured_window_when_the_helper_is_imported(self):
        assert not self._run(self._IMPORT + self._HELPER + "m = AssistantMessage(generation_duration_ms=x)")

    def test_allows_an_explicit_none(self):
        # "Never measured" is an honest claim and needs no window arithmetic —
        # codex's rollout rebuild and claude-code's sub-agent synthesis.
        assert not self._run(self._IMPORT + "m = AssistantMessage(generation_duration_ms=None)")

    def test_allows_the_kwarg_absent(self):
        # Defaults to None, which is the same honest claim.
        assert not self._run(self._IMPORT + "m = AssistantMessage(model=model)")

    def test_flags_an_arbitrary_alias(self):
        # The gap CE058 concedes: a name list guards the in-tree spelling by
        # coincidence and misses `as Msg` outright.
        assert (
            len(self._run("from coder_eval.models import AssistantMessage as Msg\nm = Msg(generation_duration_ms=x)"))
            == 1
        )

    def test_flags_the_module_attribute_spelling(self):
        assert (
            len(self._run("import coder_eval.models as models\nm = models.AssistantMessage(generation_duration_ms=x)"))
            == 1
        )

    def test_accepts_a_relative_helper_import(self):
        # `agents/` uses relative imports; matching only the absolute path
        # would leave the rule blind for a whole file.
        assert not self._run(
            self._IMPORT + "from ..timing import close_window\nm = AssistantMessage(generation_duration_ms=x)"
        )

    def test_accepts_the_module_import_spelling_of_the_helper(self):
        # `timing.close_window(...)` is a working call site; a rule that saw
        # only the from-import would tell its author to change it.
        assert not self._run(
            self._IMPORT + "from coder_eval import timing\nm = AssistantMessage(generation_duration_ms=x)"
        )

    def test_an_unrelated_timing_import_does_not_disarm_the_rule(self):
        # `from somewhere.else import timing` is not this module; accepting any
        # name spelled `timing` would switch the rule off for a whole file.
        assert (
            len(
                self._run(
                    self._IMPORT + "from vendor.sdk import timing\nm = AssistantMessage(generation_duration_ms=x)"
                )
            )
            == 1
        )

    def test_ignores_a_file_outside_agents(self):
        assert not self._run(
            self._IMPORT + "m = AssistantMessage(generation_duration_ms=x)",
            filepath="src/coder_eval/streaming/collector.py",
        )

    def test_keys_on_the_helper_name_rather_than_a_literal(self):
        from coder_eval.timing import close_window as _helper
        from tests.lint.rules import ce061_window_via_close_window as rule_mod

        assert _helper.__name__ == rule_mod._HELPER

    def test_the_real_agents_tree_is_clean(self):
        # After claude-code's single permanent suppression. Antigravity
        # carried a temporary one until it moved onto `close_window`.
        import pathlib

        from tests.lint.rules.ce061_window_via_close_window import WindowViaCloseWindow
        from tests.lint.runner import check_file

        root = pathlib.Path(__file__).resolve().parent.parent / "src" / "coder_eval" / "agents"
        found = [v for path in sorted(root.glob("*.py")) for v in check_file(path, [WindowViaCloseWindow])]
        assert not found, found

    def test_the_rule_is_now_exemption_free(self):
        """No reducer needs a `# noqa: CE061` any more, and the set is PINNED empty.

        A noqa nobody needs is a noqa that outlives its reason, so this asserts
        the exact set rather than merely that it shrank. It has earned that
        twice: antigravity carried a TEMPORARY suppression until it moved onto
        `close_window`, and claude-code carried a permanent one until the tool
        subtraction moved to `timing.subtract_tool_time` — at which
        point it could call the same shrunken helper as the other four. This
        test is what failed each time the reason expired.
        """
        import ast
        import pathlib

        from tests.lint.rules.ce061_window_via_close_window import WindowViaCloseWindow

        root = pathlib.Path(__file__).resolve().parent.parent / "src" / "coder_eval" / "agents"
        suppressed = {
            path.name
            for path in sorted(root.glob("*.py"))
            if WindowViaCloseWindow(str(path)).check(ast.parse(path.read_text(encoding="utf-8")))
        }
        assert suppressed == set()


@pytest.mark.lint
class TestRuffExternalCoversEveryRule:
    """Every CE rule's documented `# noqa` must be accepted by ruff.

    `[tool.ruff.lint] external` is what stops ruff reporting RUF102 "Invalid rule
    code" for a suppression it does not own. `_known()` unions both registries —
    `ALL_RULES` and the `@pytest.mark.lint` classes here — and both directions are
    asserted: a missing id, and a declared id for a rule that no longer exists.

    Blind spot: the `@pytest.mark.lint` half of `_known()` discovers ids by the
    `class TestCE\\d{3}` naming convention, which every such class follows
    today but nothing enforces. A class named otherwise is invisible here.

    Rationale: .claude/notes/lint-rules.md § TestRuffExternalCoversEveryRule
    """

    @staticmethod
    def _external() -> set[str]:
        import tomllib

        data = tomllib.loads((SRC.parent / "pyproject.toml").read_text(encoding="utf-8"))
        return set(data["tool"]["ruff"]["lint"]["external"])

    @staticmethod
    def _known() -> set[str]:
        own_source = Path(__file__).read_text(encoding="utf-8")
        return {r.id for r in ALL_RULES} | set(re.findall(r"^class Test(CE\d{3})", own_source, re.M))

    def test_every_registered_rule_is_listed(self):
        missing = sorted(self._known() - self._external())
        assert not missing, f"add to [tool.ruff.lint] external in pyproject.toml: {missing}"

    def test_no_dead_entry_survives(self):
        """A declared id for a rule that no longer exists silences RUF102 for a
        code nothing defines — the exemption-set rot the pricing mirror removed."""
        dead = sorted(self._external() - self._known())
        assert not dead, f"pyproject.toml [tool.ruff.lint] external declares ids with no such rule: {dead}"

    def test_every_listed_id_is_well_formed(self):
        """Cheap guard against a typo silently widening the allowlist."""
        bad = sorted(i for i in self._external() if not re.fullmatch(r"CE\d{3}", i))
        assert not bad, f"not a CE rule id: {bad}"


class TestCE056NoContainerEnvLiteral:
    """CE056 flags a bare `CODER_EVAL_IN_CONTAINER` outside container_paths.

    Readers and writers alike must use `IN_CONTAINER_ENV`. CE052 does not overlap:
    that rule inspects `if` guards, and a writer is not one.

    Rationale: .claude/notes/lint-rules.md § CE056
    """

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/isolation/docker_runner.py"):
        import ast

        from tests.lint.rules.ce056_no_container_env_literal import NoContainerEnvLiteral

        return NoContainerEnvLiteral(filepath).check(ast.parse(src))

    def test_flags_the_child_process_assignment_form(self):
        """The exact shape that shipped unmigrated."""
        assert self._run('argv += ["--env", "CODER_EVAL_IN_CONTAINER=1"]')

    def test_flags_a_bare_read(self):
        assert self._run('if os.environ.get("CODER_EVAL_IN_CONTAINER") == "1": pass')

    def test_allows_the_constant(self):
        assert not self._run('argv += ["--env", f"{IN_CONTAINER_ENV}=1"]')

    def test_allows_prose_that_merely_names_the_variable(self):
        """A docstring explaining the gate must name it; a rule that pushed
        authors to obfuscate their own explanations would be a bad trade."""
        assert not self._run('"""Gated on CODER_EVAL_IN_CONTAINER, never on the driver."""')

    def test_ignores_the_defining_module(self):
        assert not self._run(
            'IN_CONTAINER_ENV = "CODER_EVAL_IN_CONTAINER"',
            filepath="src/coder_eval/models/container_paths.py",
        )

    def test_the_real_tree_is_clean(self):
        """The whole point: the writer is migrated and stays migrated."""
        import ast

        from tests.lint.rules.ce056_no_container_env_literal import NoContainerEnvLiteral

        src = Path(__file__).parent.parent / "src" / "coder_eval"
        violations = []
        for py in src.rglob("*.py"):
            violations += NoContainerEnvLiteral(str(py)).check(ast.parse(py.read_text(encoding="utf-8")))
        assert not violations, violations


class TestCE053NoRunRecordFilenameLiteral:
    """CE053 flags a `task.json` literal outside path_utils."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/reports/markdown.py"):
        import ast

        from tests.lint.rules.ce053_run_record_filename_literal import NoRunRecordFilenameLiteral

        return NoRunRecordFilenameLiteral(filepath).check(ast.parse(src))

    def test_flags_a_bare_literal(self):
        assert self._run('path = run_dir / "task.json"')

    def test_flags_an_rglob(self):
        """The three rglob sites are the ones the constant's own comment cites."""
        assert self._run('for p in run_dir.rglob("task.json"): pass')

    def test_flags_a_trailing_path_segment(self):
        assert self._run('matches = sorted(d.glob("*/task.json"))')

    def test_flags_the_pre_grade_record_too(self):
        assert self._run('backup = run_dir / "task.execute.json"')

    def test_allows_the_constant(self):
        assert not self._run("path = run_dir / TASK_JSON_FILENAME")

    def test_allows_prose_that_merely_mentions_the_file(self):
        """Naming the file in an error message is the point of the message."""
        assert not self._run('raise ValueError("no task.json in that directory")')

    def test_is_out_of_scope_in_path_utils(self):
        assert not self._run('TASK_JSON_FILENAME = "task.json"', filepath="src/coder_eval/path_utils.py")

    def test_the_tree_is_clean(self):
        """The migration must actually have happened — a rule whose only
        evidence is synthetic proves nothing about the repo."""
        import ast
        from pathlib import Path

        from tests.lint.rules.ce053_run_record_filename_literal import NoRunRecordFilenameLiteral

        offenders = []
        for path in Path("src/coder_eval").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if NoRunRecordFilenameLiteral(str(path)).check(tree):
                offenders.append(str(path))
        assert not offenders, offenders


@pytest.mark.lint
class TestCE047AgentRosterParity:
    """CE047 — every onboarding/marketing surface must name every built-in agent.

    The roster is restated in prose on seven surfaces with nothing tying them to
    the code, which is how OpenCode shipped while most of them still listed three
    harnesses. Derives the expectation from `AgentKind` and asserts presence. A
    whole-tree doc rule, so it lives here rather than in the AST-only runner.
    """

    REPO_ROOT = Path(__file__).parent.parent

    def test_every_surface_names_every_builtin_agent(self):
        from tests.lint.agent_roster_parity import ROSTER_SURFACES, find_roster_gaps

        why = {rel: reason for rel, reason, _ in ROSTER_SURFACES}
        gaps = find_roster_gaps(self.REPO_ROOT)
        assert not gaps, (
            "\nSurface(s) that never name a built-in agent — a reader is told it does not "
            "exist. Add it to the prose, or (if it is not user-facing) add its kind to "
            "NON_ROSTER_KINDS in tests/lint/agent_roster_parity.py:\n\n"
            + "\n".join(
                f"  {rel} ({why.get(rel, '?')}): missing {', '.join(names)}" for rel, names in sorted(gaps.items())
            )
        )

    def test_every_builtin_kind_has_display_names(self):
        # A new built-in agent must declare how it is spelled in prose, otherwise
        # the presence check would silently fall back to matching its raw kind.
        from tests.lint.agent_roster_parity import AGENT_DISPLAY_NAMES, roster_kinds

        undeclared = [k for k in roster_kinds() if k not in AGENT_DISPLAY_NAMES]
        assert not undeclared, f"add prose spellings to AGENT_DISPLAY_NAMES for: {undeclared}"

    def test_roster_excludes_the_non_harness_kinds(self):
        from tests.lint.agent_roster_parity import roster_kinds

        kinds = roster_kinds()
        assert "claude-code" in kinds and "opencode" in kinds
        assert "none" not in kinds and "unknown" not in kinds

    def test_catches_the_opencode_regression(self):
        # The historical gap: a surface naming every harness but OpenCode.
        from tests.lint.agent_roster_parity import missing_agents_in

        all_but_opencode = "runs Claude Code, Codex, Antigravity (Gemini), Pi, Grok Build, or Delegate in a sandbox"
        assert missing_agents_in(all_but_opencode) == ["opencode"]

    def test_model_name_counts_as_naming_the_antigravity_row(self):
        from tests.lint.agent_roster_parity import missing_agents_in

        assert missing_agents_in("Claude Code, Codex, Gemini, OpenCode, Pi, Grok Build, and Delegate") == []

    def test_short_name_is_not_satisfied_by_a_substring(self):
        # The matcher is word-boundary anchored, so the 2-char "Pi" row is NOT
        # satisfied by an incidental bigram in unrelated prose — the exact
        # false-negative that let a stale roster ship undetected for Pi.
        from tests.lint.agent_roster_parity import missing_agents_in

        for decoy in ("anthropic models", "see the ci-pipeline.md guide", "the harness copies files"):
            assert missing_agents_in(decoy, kinds=["pi"]) == ["pi"]
        # A standalone mention (any surrounding punctuation) DOES satisfy it.
        assert missing_agents_in("runs Pi in a sandbox", kinds=["pi"]) == []
        assert missing_agents_in("… OpenCode, or Pi —", kinds=["pi"]) == []
        # The hyphenated packaging spelling satisfies the claude-code row.
        assert missing_agents_in("coder-eval[claude-code]", kinds=["claude-code"]) == []

    def test_extractors_narrow_to_the_marketing_region(self, tmp_path: Path):
        from tests.lint.agent_roster_parity import _mkdocs_site_description, _pyproject_marketing_text

        mkdocs = "site_name: X\nsite_description: >-\n  Claude Code and OpenCode\nnav:\n  - Codex: agents/codex.md\n"
        region = _mkdocs_site_description(mkdocs)
        assert "OpenCode" in region
        assert "agents/codex.md" not in region  # the nav must not satisfy the check

        pyproject = '[project]\ndescription = "Claude Code"\nkeywords = ["opencode"]\n[tool.x]\nz = "codex"\n'
        region = _pyproject_marketing_text(pyproject)
        assert "Claude Code" in region and "opencode" in region
        assert "[tool.x]" not in region


@pytest.mark.lint
class TestCE055NoAbsoluteCriterionPath:
    """CE055 — a criterion `path:` in `tasks/` must be sandbox-relative.

    Joining an ABSOLUTE path onto the sandbox root discards the root
    (`Path(sandbox) / "/opt/marker"` is `/opt/marker`), so containment refuses it and
    the criterion can never match. This rule reads the YAML, so it also covers tasks
    no CI bucket runs, where the runtime guard is never reached.

    Never fix a violation by relaxing containment. An absolute path is a claim about
    the container IMAGE: use `run_command` (`test -f /opt/marker`), which stays inside
    the trust gate for recorded shell on the detached grading path.

    Rationale: .claude/notes/lint-rules.md § CE055
    """

    ROOT = Path(__file__).parent.parent

    @staticmethod
    def _absolute_paths(task) -> list[str]:
        """Criterion paths that are absolute, hence unreachable inside a sandbox.

        Read off each criterion's own `path` field via `isinstance` narrowing on
        the union rather than a `getattr(c, "path", None)` probe: an untyped
        string probe over a discriminated union is invisible to pyright, so a
        field rename would silently degrade this rule to a permanent no-op —
        which is exactly what CE050 exists to prevent.
        """
        from coder_eval.models import (
            ClassificationMatchCriterion,
            FileCheckCriterion,
            FileContainsCriterion,
            FileExistsCriterion,
            FileMatchesRegexCriterion,
            JsonCheckCriterion,
        )

        path_bearing = (
            ClassificationMatchCriterion,
            FileCheckCriterion,
            FileContainsCriterion,
            FileExistsCriterion,
            FileMatchesRegexCriterion,
            JsonCheckCriterion,
        )
        offenders = []
        for c in task.success_criteria:
            if not isinstance(c, path_bearing):
                continue
            # PurePosixPath, not Path: the rule must give the same answer on a
            # Windows checkout, where `Path("/opt/x").is_absolute()` is False.
            if PurePosixPath(c.path).is_absolute():
                offenders.append(f"{type(c).__name__}(path={c.path!r})")
        return offenders

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in (Path(__file__).parent.parent / "tasks").rglob("*.yaml") if p.name != "metadata.yaml"),
        ids=lambda p: p.relative_to(Path(__file__).parent.parent).as_posix(),
    )
    def test_repo_tasks_use_sandbox_relative_criterion_paths(self, path: Path):
        from coder_eval.orchestration.task_loader import load_task

        task, _ = load_task(path)
        offenders = self._absolute_paths(task)
        assert not offenders, (
            f"{path}: criterion path(s) {offenders} are absolute. Joining an absolute path onto the "
            "sandbox root discards the root, so containment refuses it and the criterion can never "
            "match. To assert on a file baked into the container image, use a `run_command` "
            "criterion (e.g. `test -f /opt/marker`)."
        )

    def test_detects_an_absolute_criterion_path(self):
        """The rule's own sensor — without this, an empty `tasks/` would 'pass'."""
        from coder_eval.models import FileExistsCriterion, TaskDefinition

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            success_criteria=[FileExistsCriterion(description="c", path="/opt/byod_marker")],
        )
        assert self._absolute_paths(task) == ["FileExistsCriterion(path='/opt/byod_marker')"]

    def test_allows_a_relative_path(self):
        from coder_eval.models import FileExistsCriterion, TaskDefinition

        task = TaskDefinition(
            task_id="t",
            description="d",
            initial_prompt="p",
            success_criteria=[FileExistsCriterion(description="c", path="build/out.txt")],
        )
        assert self._absolute_paths(task) == []


class TestCE058NoTimingLiteral:
    """CE058 flags an unknown timing value written as a numeric literal."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/codex_agent.py"):
        import ast

        from tests.lint.rules.ce058_no_timing_literal import NoTimingLiteral

        return NoTimingLiteral(filepath).check(ast.parse(src))

    # Form 1 — a zero constructor keyword.
    def test_flags_a_zero_generation_window_keyword(self):
        assert self._run("m = AssistantMessage(started_at=a, completed_at=b, generation_duration_ms=0.0)")

    def test_flags_a_zero_duration_on_command_telemetry(self):
        assert self._run("t = CommandTelemetry(tool_name='Bash', duration_ms=0)")

    def test_flags_the_import_alias_spelling_too(self):
        assert self._run("m = AssistantMessageTelemetry(generation_duration_ms=0.0)")

    def test_allows_none(self):
        assert not self._run("m = AssistantMessage(generation_duration_ms=None)")

    def test_allows_a_measured_value(self):
        assert not self._run("m = AssistantMessage(generation_duration_ms=gen_ms)")

    def test_ignores_a_zero_duration_on_an_unrelated_constructor(self):
        assert not self._run("cfg = RetryPolicy(duration_ms=0.0)")

    def test_ignores_a_non_timing_zero_keyword(self):
        assert not self._run("m = AssistantMessage(output_tokens=0)")

    def test_form_one_flags_only_a_zero(self):
        # A constructor keyword is also how a legitimately MEASURED value is
        # passed, so form 1 flags the placeholder zero every real producer
        # wrote — not any number. Forms 2-4 stay broad: there, any invented
        # number standing in for an unmeasured value is the defect.
        assert not self._run("m = AssistantMessage(generation_duration_ms=1234.0)")
        assert self._run("x = cmd.duration_ms or 5")

    # Form 2 — the coalesce.
    def test_flags_duration_or_zero(self):
        assert self._run("x = sorted(c, key=lambda x: x.duration_ms or 0)")

    def test_ignores_an_unrelated_name_coalesce(self):
        assert not self._run("x = sample_rate_limit or 0")

    def test_allows_a_non_numeric_fallback(self):
        assert not self._run('x = cmd.duration_ms or "—"')

    # Form 3 — the conditional expression, both polarities.
    def test_flags_the_is_not_none_conditional(self):
        assert self._run("x = cmd.duration_ms if cmd.duration_ms is not None else 0.0")

    def test_flags_the_is_none_conditional(self):
        assert self._run("x = 0.0 if cmd.duration_ms is None else cmd.duration_ms")

    def test_allows_a_conditional_whose_unknown_branch_is_none(self):
        assert not self._run("x = cmd.duration_ms if cmd.duration_ms is not None else None")

    # Form 4 — the guard-and-assign. The live Claude instance's shape.
    def test_flags_the_guard_and_assign(self):
        src = "if cmd.duration_ms is None:\n    cmd.duration_ms = 0.0\n"
        assert self._run(src)

    def test_allows_a_guard_that_assigns_a_different_field(self):
        # A guard on one field that sets another is not this bug.
        src = "if cmd.duration_ms is None:\n    cmd.result_status = 'unknown'\n"
        assert not self._run(src)

    def test_allows_a_guard_on_a_different_receiver(self):
        # Form 4 keys on the RECEIVER, not just the field name: a guard about
        # `a` says nothing about `b`, so form 4 must not claim it did. A
        # non-zero literal keeps this a form-4 test — the zero spelling is now
        # form 6's, which is the case below.
        src = "if a.duration_ms is None:\n    b.duration_ms = 1234.0\n"
        assert not self._run(src)

    def test_a_zero_on_a_different_receiver_is_form_sixs(self):
        # The same shape with a ZERO does fire, and from form 6 rather than
        # form 4. That is the correct reading: a guard naming `a` is no
        # evidence at all about `b`, so `b.duration_ms = 0.0` is an ungrounded
        # zero — exactly what form 6 is for. Pinned so the hand-off between
        # the two forms is a stated property and not an accident of ordering.
        src = "if a.duration_ms is None:\n    b.duration_ms = 0.0\n"
        assert len(self._run(src)) == 1

    def test_allows_a_guard_that_assigns_a_measured_value(self):
        src = "if cmd.duration_ms is None:\n    cmd.duration_ms = measured\n"
        assert not self._run(src)

    # Form 5 — the model_copy(update={...}) dict, which a keyword rule cannot
    # see and which is how CommandTelemetry.duration_ms is actually written on
    # the Antigravity DONE path.
    def test_flags_a_zero_timing_key_in_an_update_dict(self):
        assert self._run('tel = start.model_copy(update={"duration_ms": 0.0})')

    def test_allows_a_measured_value_in_an_update_dict(self):
        assert not self._run('tel = start.model_copy(update={"duration_ms": tool_ms})')

    def test_ignores_a_non_timing_key_in_an_update_dict(self):
        assert not self._run('tel = start.model_copy(update={"output_tokens": 0})')

    def test_ignores_a_dict_literal_that_is_not_an_update_kwarg(self):
        # Scoped to `update=` so an unrelated fixture dict cannot fire.
        assert not self._run('row = {"duration_ms": 0.0}')

    # The head/tail family — the turn-level buckets on TurnRecord.
    def test_flags_a_zero_harness_startup(self):
        assert self._run("rec = TurnRecord(iteration=0, harness_startup_ms=0.0)")

    def test_flags_a_zero_harness_teardown(self):
        assert self._run("rec = TurnRecord(iteration=0, harness_teardown_ms=0)")

    def test_allows_an_unmeasured_harness_startup(self):
        assert not self._run("rec = TurnRecord(iteration=0, harness_startup_ms=None)")

    def test_allows_a_measured_harness_startup(self):
        assert not self._run("rec = TurnRecord(iteration=0, harness_startup_ms=head_ms)")

    def test_flags_the_head_coalesce(self):
        assert self._run("x = rec.harness_startup_ms or 0")

    def test_ignores_a_name_that_merely_starts_with_startup(self):
        # Anchored at both ends, and the family needs a leading segment: a
        # limit is not a measurement, and a bare `startup_ms` is not ours.
        assert not self._run("cfg = TurnRecord(startup_ms_limit=0)")
        assert not self._run("x = startup_ms_limit or 0")

    # The tool-union family — the turn's THIRD wall-clock bucket, on the same
    # model and under the same contract, and matching no arm of the regex until
    # it was widened for it.
    def test_flags_a_zero_tool_union(self):
        assert self._run("rec = TurnRecord(iteration=0, tool_union_ms=0.0)")

    def test_flags_the_tool_union_coalesce(self):
        assert self._run("x = rec.tool_union_ms or 0")

    def test_allows_an_unmeasured_tool_union(self):
        assert not self._run("rec = TurnRecord(iteration=0, tool_union_ms=None)")

    def test_allows_a_measured_tool_union(self):
        assert not self._run("rec = TurnRecord(iteration=0, tool_union_ms=union_ms(spans))")

    def test_ignores_a_bare_union_ms(self):
        # `union_ms` is the ARITHMETIC helper, not a published bucket, and it
        # returns 0.0 for an empty span list by contract. The family needs a
        # leading segment for the same reason `_startup_ms` does.
        assert not self._run("x = union_ms(spans) or 0")
        assert not self._run("cfg = TurnRecord(tool_union_ms_limit=0)")

    # Form 6 — the PLAIN assignment. Form 4 without the `is None` guard, or
    # under a guard that tests something else. The live `_finalize_commands`
    # defect was caught by form 4 only because it happened to spell its guard
    # `if cmd.duration_ms is None:`; written under the enclosing
    # `if cmd.result_status is None:` instead — which reads just as naturally
    # and books the identical lie — it was invisible to forms 1-5.
    def test_flags_a_bare_zero_assignment(self):
        assert self._run("cmd.duration_ms = 0.0")

    def test_flags_a_zero_assignment_under_a_non_timing_guard(self):
        # The shape that made form 4's coverage a coincidence.
        src = "if cmd.result_status is None:\n    cmd.duration_ms = 0.0\n"
        assert self._run(src)

    def test_flags_a_bare_zero_assignment_to_a_head_or_tail(self):
        assert self._run("rec.harness_startup_ms = 0")
        assert self._run("rec.harness_teardown_ms = 0.0")
        assert self._run("rec.tool_union_ms = 0.0")

    def test_form_six_flags_only_a_zero(self):
        # A bare assignment proves NOTHING about whether the value was
        # measured — `cmd.duration_ms = elapsed_ms` is how a real one is
        # written, and a literal 1234.0 is a plausible factory or replay. Only
        # the placeholder zero is the tell, so form 6 narrows the way form 1
        # does rather than the way form 4 does.
        assert not self._run("cmd.duration_ms = 1234.0")
        assert not self._run("cmd.duration_ms = measured")
        assert not self._run("cmd.duration_ms = None")

    def test_form_six_ignores_a_non_timing_target(self):
        assert not self._run("cmd.result_status = 0")
        assert not self._run("cfg.duration_ms_limit = 0")

    def test_a_guarded_zero_is_reported_exactly_once(self):
        # Forms 4 and 6 overlap on the zero case. `visit_If` registers the
        # statement before `generic_visit` descends into the body, so the
        # dedupe is ordering-safe rather than lucky — and one defect must
        # produce one violation, or a noqa silences half of it.
        src = "if cmd.duration_ms is None:\n    cmd.duration_ms = 0.0\n"
        assert len(self._run(src)) == 1

    def test_form_four_still_owns_the_guarded_non_zero(self):
        # Form 6 narrowed to zero, so a guarded `= 1234.0` must still fire —
        # from form 4, which keeps the wider literal set because the guard
        # PROVES the value was never measured.
        src = "if cmd.duration_ms is None:\n    cmd.duration_ms = 1234.0\n"
        assert len(self._run(src)) == 1

    # Scope + suppression.
    def test_is_out_of_scope_outside_src(self):
        assert not self._run(
            "m = AssistantMessage(generation_duration_ms=0.0)",
            filepath="tests/test_codex_agent.py",
        )

    def test_form_six_is_out_of_scope_outside_src(self):
        assert not self._run("cmd.duration_ms = 0.0", filepath="tests/test_codex_agent.py")

    def test_noqa_suppresses(self):
        from tests.lint.runner import check_file

        path = SRC / "coder_eval/agents/antigravity_agent.py"
        assert path.is_file(), "the noqa fixture file must exist or this test passes vacuously"
        assert not [v for v in check_file(path) if v.rule_id == "CE058"]


class TestCE059GenerationWindowIsTwoReads:
    """CE059 flags a generation window built from one clock read."""

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/antigravity_agent.py"):
        import ast

        from tests.lint.rules.ce059_generation_window_is_two_reads import GenerationWindowIsTwoReads

        return GenerationWindowIsTwoReads(filepath).check(ast.parse(src))

    def test_flags_the_same_name_for_both_bounds(self):
        assert self._run("m = AssistantMessage(started_at=now, completed_at=now, generation_duration_ms=0.0)")

    def test_flags_an_omitted_duration_too(self):
        # An omitted duration is not a disclaimer; the field defaults to None
        # but the call has not said so, and the bounds still read as a window.
        assert self._run("m = AssistantMessage(started_at=now, completed_at=now)")

    def test_flags_the_alias_spelling_too(self):
        assert self._run("m = AssistantMessageTelemetry(started_at=now, completed_at=now, generation_duration_ms=g)")

    def test_allows_collapsed_bounds_when_the_call_says_no_window_exists(self):
        # Passing None in the field built to say "unmeasurable" is the honest
        # record, not a claim the two stamps have to support.
        assert not self._run("m = AssistantMessage(started_at=now, completed_at=now, generation_duration_ms=None)")

    def test_allows_two_different_names(self):
        assert not self._run("m = AssistantMessage(started_at=started, completed_at=completed)")

    def test_ignores_attribute_expressions(self):
        # `self.a` vs `self.b` cannot be compared without guessing.
        assert not self._run("m = AssistantMessage(started_at=self.mark, completed_at=self.mark)")

    def test_ignores_a_call_expression(self):
        assert not self._run("m = AssistantMessage(started_at=datetime.now(), completed_at=datetime.now())")

    def test_ignores_an_unrelated_constructor(self):
        assert not self._run("s = Span(started_at=now, completed_at=now)")

    def test_is_out_of_scope_outside_agents(self):
        assert not self._run(
            "m = AssistantMessage(started_at=now, completed_at=now)",
            filepath="src/coder_eval/orchestrator.py",
        )

    def test_noqa_suppresses(self):
        from tests.lint.runner import check_file

        # The Antigravity flush carries the only live instance, noqa'd until
        # Phase 3 replaces it with a real measured window.
        path = SRC / "coder_eval/agents/antigravity_agent.py"
        assert path.is_file(), "the noqa fixture file must exist or this test passes vacuously"
        assert not [v for v in check_file(path) if v.rule_id == "CE059"]


class TestCE060MessageIdDeclared:
    """CE060 flags an assistant message built without an identity.

    Every source string carries its own import line: the rule derives its
    constructor set from the module's own `coder_eval.models` imports, so a
    bare `AssistantMessage(...)` with no import is correctly invisible to it.
    """

    _IMPORT = "from coder_eval.models import AssistantMessage\n"

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/antigravity_agent.py"):
        import ast

        from tests.lint.rules.ce060_message_id_declared import MessageIdDeclared

        return MessageIdDeclared(filepath).check(ast.parse(src))

    def test_flags_an_omitted_message_id(self):
        assert self._run(self._IMPORT + "m = AssistantMessage(model=model, output_tokens=3)")

    def test_flags_an_explicit_none(self):
        # Passing None is a claim that no id exists, which is never true for a
        # harness that can synthesize one.
        assert self._run(self._IMPORT + "m = AssistantMessage(model=model, message_id=None)")

    def test_flags_the_in_tree_alias_spelling(self):
        assert self._run(
            "from coder_eval.models import AssistantMessage as AssistantMessageTelemetry\n"
            "m = AssistantMessageTelemetry(model=model)"
        )

    def test_flags_an_arbitrary_alias(self):
        # The case a hardcoded name list misses entirely — the whole reason
        # CE060 resolves aliases instead.
        assert self._run("from coder_eval.models import AssistantMessage as Msg\nm = Msg(model=model)")

    def test_flags_the_module_alias_spelling(self):
        # The realistic way to write `models.AssistantMessage(...)`: the class
        # itself is never bound, so only the attribute is left to match on.
        assert self._run("import coder_eval.models as models\nm = models.AssistantMessage(model=model)")

    def test_flags_the_attribute_spelling_beside_a_direct_import(self):
        assert self._run(self._IMPORT + "m = models.AssistantMessage(model=model)")

    def test_flags_a_relative_import(self):
        # `agents/` does use relative imports, and the absolute path test alone
        # left the rule silently blind for a whole file.
        assert self._run("from ..models import AssistantMessage\nm = AssistantMessage(model=model)")

    def test_keys_on_the_model_name_rather_than_a_literal(self):
        # The constant moved into the shared resolver when CE061 was added; it
        # is still derived from the model, which is the property under test.
        from coder_eval.models import AssistantMessage as _Model
        from tests.lint.rules import _model_ctor

        assert _Model.__name__ == _model_ctor.ASSISTANT_MESSAGE

    def test_flags_a_star_expanded_call(self):
        # `**fields` has not declared the field at the site.
        assert self._run(self._IMPORT + "m = AssistantMessage(**fields)")

    def test_allows_a_literal_id(self):
        assert not self._run(self._IMPORT + 'm = AssistantMessage(message_id="x")')

    def test_allows_an_fstring_id(self):
        assert not self._run(self._IMPORT + 'm = AssistantMessage(message_id=f"{turn_id}-msg-{i}")')

    def test_allows_a_fallback_expression(self):
        # The runtime-None blind spot, exempted deliberately: passing a
        # fallback expression IS deciding what the id is.
        assert not self._run(self._IMPORT + "m = AssistantMessage(message_id=str(x) or None)")

    def test_allows_a_star_expanded_call_that_also_passes_the_field(self):
        assert not self._run(self._IMPORT + "m = AssistantMessage(**fields, message_id=mid)")

    def test_ignores_an_unrelated_constructor(self):
        assert not self._run(self._IMPORT + "s = Span(model=model)")

    def test_ignores_a_module_with_no_matching_import(self):
        # Nothing is bound, so the rule claims nothing here. A construction
        # site has to import the class to reach it.
        assert not self._run("m = AssistantMessage(model=model)")

    def test_is_out_of_scope_outside_agents(self):
        assert not self._run(
            self._IMPORT + "m = AssistantMessage(model=model)",
            filepath="src/coder_eval/orchestrator.py",
        )

    def test_the_real_antigravity_flush_declares_its_id(self):
        from tests.lint.runner import check_file

        path = SRC / "coder_eval/agents/antigravity_agent.py"
        assert path.is_file(), "the fixture file must exist or this test passes vacuously"
        assert not [v for v in check_file(path) if v.rule_id == "CE060"]


class TestCE063NoBusyMsInAgents:
    """CE063 flags a reducer that would subtract tool time itself.

    The subtraction lives once, in
    `coder_eval.timing.subtract_tool_time`. A reducer that also
    does it has its tool time taken out TWICE — once by itself, once by the
    collector — which under-reports generation on that harness alone.
    """

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/pi_agent.py"):
        import ast

        from tests.lint.rules.ce063_no_busy_ms_in_agents import NoBusyMsInAgents

        return NoBusyMsInAgents(filepath).check(ast.parse(src))

    def test_flags_the_bare_name_import(self):
        assert len(self._run("from coder_eval.timing import busy_ms")) == 1

    def test_flags_it_under_an_alias(self):
        # The import is what is banned, whatever it is bound to.
        assert len(self._run("from coder_eval.timing import busy_ms as union")) == 1

    def test_flags_it_alongside_an_allowed_import(self):
        assert len(self._run("from coder_eval.timing import busy_ms, close_window")) == 1

    def test_flags_a_relative_import(self):
        # `agents/` uses relative imports; matching only the absolute path
        # would leave the rule blind for a whole file.
        assert len(self._run("from ..timing import busy_ms")) == 1

    def test_flags_the_module_attribute_spelling(self):
        assert len(self._run("from coder_eval import timing\nx = timing.busy_ms(s, lo, hi)")) == 1

    def test_does_not_fire_on_close_window_through_the_module(self):
        """The exact false positive a naive inversion of CE061's resolver gives.

        `_imports_the_helper` returns True for a bare module import so that
        `timing.close_window(...)` counts as reaching the helper. Inverted into
        a ban, that branch flags every reducer importing the module — which
        after the migration is four of the five.
        """
        assert not self._run("from coder_eval import timing\nx = timing.close_window(mark=m, now=n)")

    def test_does_not_fire_on_close_window_by_name(self):
        assert not self._run("from coder_eval.timing import close_window\nx = close_window(mark=m, now=n)")

    def test_does_not_fire_on_an_unrelated_attribute_named_busy_ms(self):
        # `self.busy_ms` is not `timing.busy_ms`; only the module spelling counts.
        assert not self._run("x = self.busy_ms")

    def test_does_not_fire_outside_agents(self):
        # The collector is where the subtraction belongs, so it must import it.
        assert not self._run("from coder_eval.timing import busy_ms", filepath="src/coder_eval/streaming/collector.py")

    def test_is_suppressible(self, tmp_path):
        from tests.lint.rules.ce063_no_busy_ms_in_agents import NoBusyMsInAgents
        from tests.lint.runner import check_file

        agents = tmp_path / "src" / "coder_eval" / "agents"
        agents.mkdir(parents=True)
        target = agents / "pi_agent.py"
        target.write_text("from coder_eval.timing import busy_ms  # noqa: CE063\n", encoding="utf-8")
        assert not check_file(target, [NoBusyMsInAgents])


class TestCE064TurnBracketOnTheClock:
    """CE064 flags a clocked reducer that lets its turn BRACKET default.

    `decompose_turn` subtracts a generation-window bound from an
    AgentStart/AgentEnd timestamp. A harness that derives the first from a
    `TurnClock` and lets the second fall back to `StreamEvent.timestamp`'s
    `default_factory=datetime.now` puts two bases inside one subtraction.
    Measured on antigravity: a tail of -0.017 ms, an agent end stamped 17 us
    before its own last message finished, clamped to the `0.0` that means
    "measured, and instant".
    """

    CLOCKED = "from coder_eval.timing import TurnClock\n"
    START = "from coder_eval.streaming.events import AgentStartEvent\n"
    END = "from coder_eval.streaming.events import AgentEndEvent\n"

    @staticmethod
    def _run(src: str, filepath: str = "src/coder_eval/agents/pi_agent.py"):
        import ast

        from tests.lint.rules.ce064_turn_bracket_on_the_clock import TurnBracketOnTheClock

        return TurnBracketOnTheClock(filepath).check(ast.parse(src))

    def test_flags_a_defaulted_agent_start(self):
        assert len(self._run(self.CLOCKED + self.START + "e = AgentStartEvent(task_id='t', prompt='p')")) == 1

    def test_flags_a_defaulted_agent_end(self):
        assert len(self._run(self.CLOCKED + self.END + "e = AgentEndEvent(task_id='t', status=s)")) == 1

    def test_flags_both_brackets_in_one_module(self):
        src = (
            self.CLOCKED + self.START + self.END + "a = AgentStartEvent(task_id='t')\nb = AgentEndEvent(task_id='t')\n"
        )
        assert len(self._run(src)) == 2

    def test_accepts_an_explicit_timestamp(self):
        src = self.CLOCKED + self.START + "e = AgentStartEvent(task_id='t', timestamp=state.clock.now())"
        assert not self._run(src)

    def test_accepts_it_through_any_clock_expression(self):
        """Presence, not spelling — see the rule's BLIND SPOT note.

        Three harnesses reach their clock three ways (a `communicate` local,
        `state.clock`, `self.clock`); pinning a spelling would make the rule a
        syntax check on their internal structure.
        """
        for expr in ("clock.now()", "self.clock.now()", "state.clock.now()"):
            src = self.CLOCKED + self.END + f"e = AgentEndEvent(task_id='t', timestamp={expr})"
            assert not self._run(src), expr

    def test_does_not_fire_on_an_unclocked_harness(self):
        """Codex and OpenCode take their spans from the CLI's epoch stamps.

        They deliberately have no `TurnClock`, so a raw `datetime.now()`
        bracket is CONSISTENT with their bounds. Firing here would push them
        toward the mixed basis the rule exists to prevent.
        """
        assert not self._run(self.START + "e = AgentStartEvent(task_id='t', prompt='p')")

    def test_starts_applying_the_day_an_unclocked_harness_adopts_one(self):
        # Scope is derived from the import, never a hardcoded harness list.
        src = self.START + "e = AgentStartEvent(task_id='t')"
        assert not self._run(src, filepath="src/coder_eval/agents/codex_agent.py")
        assert len(self._run(self.CLOCKED + src, filepath="src/coder_eval/agents/codex_agent.py")) == 1

    def test_resolves_an_aliased_import(self):
        src = self.CLOCKED + "from coder_eval.streaming.events import AgentEndEvent as Done\n" + "e = Done(task_id='t')"
        assert len(self._run(src)) == 1

    def test_resolves_an_aliased_clock_import(self):
        """The scope side of the same question: `TurnClock as Clock` still clocks the module.

        A harness reaching its clock through an alias is still a clocked
        harness; missing the binding would put it silently out of scope, which
        is the half a hardcoded harness list would also get wrong.
        """
        src = "from coder_eval.timing import TurnClock as Clock\n" + self.START + "e = AgentStartEvent(task_id='t')"
        assert len(self._run(src)) == 1

    def test_resolves_a_relative_import(self):
        src = (
            "from ..timing import TurnClock\nfrom ..streaming.events import AgentStartEvent\ne = AgentStartEvent(t='t')"
        )
        assert len(self._run(src)) == 1

    def test_does_not_fire_outside_agents(self):
        src = self.CLOCKED + self.START + "e = AgentStartEvent(task_id='t')"
        assert not self._run(src, filepath="src/coder_eval/streaming/collector.py")

    def test_does_not_fire_on_an_unrelated_event(self):
        src = self.CLOCKED + "from coder_eval.streaming.events import ToolEndEvent\ne = ToolEndEvent(task_id='t')"
        assert not self._run(src)

    def test_is_suppressible(self, tmp_path):
        from tests.lint.rules.ce064_turn_bracket_on_the_clock import TurnBracketOnTheClock
        from tests.lint.runner import check_file

        agents = tmp_path / "src" / "coder_eval" / "agents"
        agents.mkdir(parents=True)
        target = agents / "pi_agent.py"
        target.write_text(
            self.CLOCKED + self.START + "e = AgentStartEvent(task_id='t')  # noqa: CE064\n",
            encoding="utf-8",
        )
        assert not check_file(target, [TurnBracketOnTheClock])


class TestCE068EvalMaterialReadableUnderPluginRoot:
    """CE068 — no eval material left READABLE under an auto-mounted plugin root.

    Flags a `task_id:` YAML or a resolved `reference.directory` on the surface
    `eval_material.mask_dirs` leaves unmasked. Move it under a sibling `tests/`.
    """

    ROOT = Path(__file__).parent.parent

    @staticmethod
    def _plugin_roots_for_task(task, task_file: Path) -> list[Path]:
        """Plugin roots reachable from a task's plugin / template paths, resolved as the runtime auto-mount does."""
        import os

        from coder_eval.models import TemplateDirSource

        raws: list[str] = []
        agent = task.agent
        for plugin in (agent.plugins if agent else None) or []:
            raw = plugin.get("path") if isinstance(plugin, dict) else None
            if raw:
                raws.append(str(raw))
        sandbox = task.sandbox
        for source in (sandbox.template_sources if sandbox else None) or []:
            if isinstance(source, TemplateDirSource):
                raws.append(str(source.path))

        roots: list[Path] = []
        for raw in raws:
            expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
            root = (expanded if expanded.is_absolute() else task_file.parent / expanded).resolve()
            if (root / ".claude-plugin" / "plugin.json").is_file():
                roots.append(root)
        return roots

    @classmethod
    def _offenders(cls, task, task_file: Path) -> list[str]:
        import os

        from coder_eval.isolation.eval_material import mask_dirs
        from coder_eval.orchestration.evaluation import resolve_host_reference_dir

        offenders: list[str] = []
        ref_dir = resolve_host_reference_dir(task, task_file)

        for root in cls._plugin_roots_for_task(task, task_file):
            # The exact set the runtime tmpfs-masks. Anything NOT under one of
            # these stays readable to the agent -- so if it is eval material, it
            # leaks.
            masked = {Path(m).resolve() for m in mask_dirs(root)}

            def _is_masked(p: Path, _masked: set[Path] = masked) -> bool:
                rp = p.resolve()
                return any(m == rp or m in rp.parents for m in _masked)

            # Walk the readable surface only: prune masked subtrees so we neither
            # waste time nor false-flag a task def the runtime already hides.
            for dirpath, dirnames, filenames in os.walk(root):
                here = Path(dirpath)
                dirnames[:] = [d for d in dirnames if not _is_masked(here / d)]
                for fn in filenames:
                    if not (fn.endswith(".yaml") or fn.endswith(".yml")) or fn == "metadata.yaml":
                        continue
                    yaml_file = here / fn
                    try:
                        text = yaml_file.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    # Cheap key test: a task definition declares a top-level task_id.
                    if re.search(r"(?m)^task_id\s*:", text):
                        offenders.append(f"readable task def under plugin root -> {yaml_file}")

            # A resolved reference dir under this root that the runtime leaves readable.
            if ref_dir is not None and (ref_dir == root or root in ref_dir.parents) and not _is_masked(ref_dir):
                offenders.append(f"readable reference.directory -> {ref_dir}")

        return offenders

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in (Path(__file__).parent.parent / "tasks").rglob("*.yaml") if p.name != "metadata.yaml"),
        ids=lambda p: p.relative_to(Path(__file__).parent.parent).as_posix(),
    )
    def test_repo_tasks_keep_eval_material_masked(self, path: Path):
        from coder_eval.orchestration.task_loader import load_task

        task, _ = load_task(path)
        offenders = self._offenders(task, path)
        assert not offenders, (
            f"{path}: {offenders} stay READABLE under an auto-mounted plugin root. The plugin-tree mask "
            "masks non-skill child dirs, but cannot mask eval material inside a skill dir (would hide the "
            "skill) or a loose YAML file at the root (a tmpfs masks a dir, not a file) — so the agent under "
            "`driver: docker` reads its own grading answer key. Move the eval def / reference under a sibling "
            "`tests/` (or any non-kept dir), where the allowlist masks it."
        )

    def _synthetic_plugin_task(self, tmp_path: Path, *, place_task_inside_skill: bool):
        from coder_eval.models import TaskDefinition

        plugin_root = tmp_path / "plugin"
        (plugin_root / ".claude-plugin").mkdir(parents=True)
        (plugin_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "demo"}), encoding="utf-8")
        skill = plugin_root / "skills" / "demo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# skill", encoding="utf-8")

        if place_task_inside_skill:
            (skill / "leak.yaml").write_text("task_id: leaked\n", encoding="utf-8")
        else:
            sibling = plugin_root / "tests" / "tasks"
            sibling.mkdir(parents=True)
            (sibling / "ok.yaml").write_text("task_id: fine\n", encoding="utf-8")

        task_file = tmp_path / "task.yaml"
        task_file.write_text("# task", encoding="utf-8")
        task = TaskDefinition(
            task_id="host",
            description="d",
            initial_prompt="p",
            agent={"type": "claude-code", "plugins": [{"type": "local", "path": str(plugin_root)}]},
            success_criteria=[],
        )
        return task, task_file

    def test_detects_a_task_def_inside_a_skill_dir(self, tmp_path):
        """Positive sensor — a task def inside a kept skill dir stays readable."""
        task, task_file = self._synthetic_plugin_task(tmp_path, place_task_inside_skill=True)
        offenders = self._offenders(task, task_file)
        assert offenders and any("readable task def" in o for o in offenders), offenders

    def test_detects_a_loose_task_def_file_at_plugin_root(self, tmp_path):
        """Positive sensor (L1) — a `task_id:` YAML FILE loose at the plugin root
        is unmasked (a tmpfs masks a dir, not a single file) and must be flagged."""
        task, task_file = self._synthetic_plugin_task(tmp_path, place_task_inside_skill=False)
        # add a loose criteria file directly at the plugin root (not in any masked dir)
        plugin_root = tmp_path / "plugin"
        (plugin_root / "answers.yaml").write_text("task_id: loose_leak\nsuccess_criteria: []\n", encoding="utf-8")
        offenders = self._offenders(task, task_file)
        assert offenders and any("answers.yaml" in o for o in offenders), offenders

    def test_allows_eval_material_outside_skill_dirs(self, tmp_path):
        """Negative sensor — a task def under a sibling `tests/` is masked at runtime."""
        task, task_file = self._synthetic_plugin_task(tmp_path, place_task_inside_skill=False)
        assert self._offenders(task, task_file) == []

    def test_detects_a_reference_dir_inside_a_skill_dir(self, tmp_path):
        from coder_eval.models import ReferenceSource, TaskDefinition

        plugin_root = tmp_path / "plugin"
        (plugin_root / ".claude-plugin").mkdir(parents=True)
        (plugin_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "demo"}), encoding="utf-8")
        ref = plugin_root / "skills" / "demo" / "solution"
        ref.mkdir(parents=True)

        task_file = tmp_path / "task.yaml"
        task_file.write_text("# task", encoding="utf-8")
        task = TaskDefinition(
            task_id="host",
            description="d",
            initial_prompt="p",
            agent={"type": "claude-code", "plugins": [{"type": "local", "path": str(plugin_root)}]},
            reference=ReferenceSource(directory="plugin/skills/demo/solution"),
            success_criteria=[],
        )
        offenders = self._offenders(task, task_file)
        assert offenders and any("reference" in o for o in offenders), offenders

    def test_shares_manifest_skill_dirs_with_the_runtime_allowlist(self):
        """SSOT: CE068 and eval_material.mask_dirs must agree on skill dirs."""
        from coder_eval.agents._skills import manifest_skill_dirs
        from coder_eval.isolation import eval_material

        assert eval_material.manifest_skill_dirs is manifest_skill_dirs


@pytest.mark.lint
class TestCE071PatchedBinaryVerifiersDoNotSkip:
    """CE071 + CE005 over every SkillsBench verifier that carries the patch marker.

    The rule and its scope are documented in ``tests/lint/rules/ce071_patched_verifier_no_skip.py``.
    """

    @staticmethod
    def _patched_verifiers() -> list[Path]:
        from tests.lint.rules.ce071_patched_verifier_no_skip import PATCHED_MARKER

        root = SRC.parent / "tasks" / "samples" / "skillsbench"
        return sorted(
            path
            for path in root.glob("*/verifier/test_outputs.py")
            if path.read_text(encoding="utf-8").startswith(PATCHED_MARKER)
        )

    @staticmethod
    def _run(tmp_path: Path, source: str) -> list[str]:
        from tests.lint.rules.ce071_patched_verifier_no_skip import PatchedVerifierNoSkip
        from tests.lint.rules.no_silent_except import NoSilentExcept

        path = tmp_path / "test_outputs.py"
        path.write_text(source, encoding="utf-8")
        return [v.rule_id for v in check_paths([path], rules=[PatchedVerifierNoSkip, NoSilentExcept])]

    def test_patched_verifiers_are_found(self) -> None:
        names = {path.parts[-3] for path in self._patched_verifiers()}
        assert {"3d-scan-calc", "court-form-filling"} <= names

    def test_patched_verifiers_clean(self) -> None:
        from tests.lint.rules.ce071_patched_verifier_no_skip import PatchedVerifierNoSkip
        from tests.lint.rules.no_silent_except import NoSilentExcept

        violations = check_paths(self._patched_verifiers(), rules=[PatchedVerifierNoSkip, NoSilentExcept])
        assert not violations, "\n".join(str(v) for v in violations)

    @pytest.mark.parametrize(
        ("source", "rule_id"),
        [
            ("pytest.skip('missing')", "CE071"),
            ("pytest.importorskip('pypdf')", "CE071"),
            ("pytest.xfail('missing')", "CE071"),
            ("@pytest.mark.skip\ndef test(): pass", "CE071"),
            ("@pytest.mark.skipif(True, reason='missing')\ndef test(): pass", "CE071"),
            ("@pytest.mark.xfail\ndef test(): pass", "CE071"),
            ("try: read()\nexcept: pass", "CE005"),
            ("try: read()\nexcept Exception: pass", "CE005"),
        ],
    )
    def test_detects_silent_outcomes(self, tmp_path: Path, source: str, rule_id: str) -> None:
        assert self._run(tmp_path, source) == [rule_id]

    def test_allows_failure_and_narrow_exception(self, tmp_path: Path) -> None:
        assert not self._run(tmp_path, "try: read()\nexcept ValueError: pytest.fail('invalid')")

    def test_honours_noqa(self, tmp_path: Path) -> None:
        assert not self._run(tmp_path, "pytest.skip('optional')  # noqa: CE071")


class TestCE072DollarAnchorNeedsFullmatch:
    """CE072 — a `$`-anchored pattern applied with `.match(` accepts a trailing newline."""

    @staticmethod
    def _ids(source: str) -> list[str]:
        import ast

        from tests.lint.rules.ce072_dollar_anchor_needs_fullmatch import DollarAnchorNeedsFullmatch

        return [v.rule_id for v in DollarAnchorNeedsFullmatch("/repo/src/coder_eval/x.py").check(ast.parse(source))]

    @pytest.mark.parametrize(
        "source",
        [
            'import re\nNAME = re.compile(r"^[A-Z_]+$")\ndef ok(v): return NAME.match(v)',
            'import re\ndef ok(v):\n    pat = re.compile(r"[a-z]+$")\n    return pat.match(v)',
            'import re\ndef ok(v): return re.match(r"^[a-z]+$", v)',
        ],
    )
    def test_match_on_a_dollar_anchored_pattern_violates(self, source: str) -> None:
        assert self._ids(source) == ["CE072"]

    @pytest.mark.parametrize(
        "source",
        [
            'import re\nNAME = re.compile(r"[A-Z_]+")\ndef ok(v): return NAME.match(v)',
            'import re\nNAME = re.compile(r"^[A-Z_]+$")\ndef ok(v): return NAME.fullmatch(v)',
            'import re\nNAME = re.compile(r"price \\$")\ndef ok(v): return NAME.match(v)',
            'import re\nNAME = re.compile(r"^[A-Z_]+\\Z")\ndef ok(v): return NAME.match(v)',
            'import re\nNAME = re.compile(r"x$")\ndef ok(v): return NAME.search(v)',
        ],
    )
    def test_safe_forms_pass(self, source: str) -> None:
        assert self._ids(source) == []

    def test_the_original_defect_is_caught_and_its_fix_holds(self) -> None:
        defect = 'import re\nNAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")\ndef ok(v): return NAME.match(v)'
        fix = 'import re\nNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")\ndef ok(v): return NAME.fullmatch(v)'
        assert self._ids(defect) == ["CE072"]
        assert self._ids(fix) == []
        assert re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$").match("XAI_API_KEY\n")
        assert not re.compile(r"[A-Za-z_][A-Za-z0-9_]*").fullmatch("XAI_API_KEY\n")

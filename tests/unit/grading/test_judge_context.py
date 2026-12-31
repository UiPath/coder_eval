"""The judge context: files, the reference and its scrub keys, the trajectory blocks, the
transcript, over the real `EnvWorkspace` and synthetic trajectories."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading import judge_context
from coder_eval.grading.checkers import CheckerMisuseError
from coder_eval.grading.judge_context import (
    COMMAND_CHARS,
    COMMAND_CUT,
    REDACTED,
    FileBlock,
    JudgeContext,
    ReferenceScrubber,
    build_judge_context,
    build_judge_transcript,
    collect_reference_secrets,
    format_details,
    iter_reference_files,
    reference_keys,
    render_reference_dir,
    summarize_commands,
    truncate,
)
from coder_eval.grading.live_cases import ToolCallSpec, trajectory_of
from coder_eval.schema.inputs.container_paths import resolve_host_path
from coder_eval.schema.inputs.criteria import LLMJudgeCriterion
from coder_eval.schema.inputs.criteria.judges import DEFAULT_REFERENCE_LIMITS
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import Outcome, Usage
from coder_eval.schema.records.views import tool_calls
from tests import factories
from tests.unit.grading.conftest import COMPOUND_HEAD, COMPOUND_STEP, Plant


def criterion(**overrides: Any) -> LLMJudgeCriterion:
    """A judge criterion carrying the context knobs; ``include_reference`` is passed to the build apart."""
    return LLMJudgeCriterion(description="judge", prompt="grade", **overrides)


async def build(
    workspace: EnvWorkspace,
    *,
    trajectory: Trajectory | None = None,
    reference_dir: Path | None = None,
    include_reference: bool = False,
    **overrides: Any,
) -> JudgeContext:
    return await build_judge_context(
        criterion(**overrides),
        workspace,
        include_reference=include_reference,
        reference_dir=reference_dir,
        trajectory=trajectory,
    )


def dialog(*turns: tuple[str, str]) -> Trajectory:
    """A trajectory of ``(user message, agent reply)`` pairs, one turn each."""
    steps = []
    entries = []
    for index, (user_text, agent_text) in enumerate(turns, 1):
        steps.append(factories.user_step(2 * index - 1, index, message=user_text))
        steps.append(factories.agent_step(2 * index, index, message=agent_text))
        entries.append(factories.turn_entry(index, final_reply=agent_text))
    return factories.trajectory(steps, turns=entries)


def pairs(ctx: JudgeContext) -> list[tuple[str, str]]:
    """The collected dialog's ``(prompt, reply)`` pairs, without the turn identity."""
    return [(turn.prompt, turn.reply) for turn in ctx.dialog]


def with_reply(
    reply: str | None, calls: list[ToolCallSpec] | None = None, *, streamed: str | None = None
) -> Trajectory:
    """One turn whose final reply is ``reply`` and streamed text ``streamed``, over the given calls.

    The calls' steps carry no text, so the turn's text is its entry's (`turn_text`).
    """
    trajectory = trajectory_of(calls or [])
    from coder_eval.schema.records.extension import TrajectoryExtension, extension_of, with_extension

    extension = extension_of(trajectory.extra, TrajectoryExtension)
    assert extension is not None
    turns = [entry.model_copy(update={"final_reply": reply, "agent_output": streamed}) for entry in extension.turns]
    return trajectory.model_copy(update={"extra": with_extension(None, extension.model_copy(update={"turns": turns}))})


def _retried(first: str, second: str | None) -> Trajectory:
    """Turn 1 in two attempts, each with a `Bash` call of the given command (none for ``None``)."""
    steps = [factories.user_step(1, 1), factories.tool_step(2, 1, call_id="toolu_a", arguments={"command": first})]
    steps.append(factories.user_step(3, 1, attempt=2))
    if second is not None:
        steps.append(factories.tool_step(4, 1, call_id="toolu_b", attempt=2, arguments={"command": second}))
    steps.append(factories.agent_step(len(steps) + 1, 1, attempt=2, message="done"))
    entries = [factories.turn_entry(1, outcome=Outcome.CRASHED), factories.turn_entry(1, attempt=2)]
    return factories.trajectory(steps, turns=entries)


def reference(tmp_path: Path, **files: str) -> Path:
    directory = tmp_path / "reference"
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = directory / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return directory


class TestFiles:
    async def test_empty_inputs(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace)
        assert (ctx.files, ctx.missing_files, ctx.degraded_notes) == ([], [], [])
        assert ctx.reference is None
        assert ctx.agent_output is None
        assert ctx.tool_calls_summary is None

    async def test_a_present_file(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"main.py": "print('hi')"})
        ctx = await build(workspace, files=["main.py"])
        assert ctx.files == [FileBlock(path="main.py", content="print('hi')")]
        assert ctx.missing_files == []

    async def test_a_missing_file(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, files=["missing.py"])
        assert ctx.files == [FileBlock(path="missing.py", content=None)]
        assert ctx.missing_files == ["missing.py"]

    async def test_mixed_present_and_missing(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"a.py": "x = 1"})
        ctx = await build(workspace, files=["a.py", "b.py"])
        assert [block.content for block in ctx.files] == ["x = 1", None]
        assert ctx.missing_files == ["b.py"]

    async def test_an_ambiguous_glob_is_an_error_block_not_a_missing_file(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"a__x.py": "1", "b__x.py": "2"})
        ctx = await build(workspace, files=["**/x.py"])
        assert ctx.files[0].content is not None
        assert ctx.files[0].content.startswith("<error reading file:")
        assert ctx.missing_files == []

    async def test_a_directory_is_an_error_block_not_a_missing_file(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"pkg__mod.py": "x = 1"})
        ctx = await build(workspace, files=["pkg"])
        assert ctx.files == [FileBlock(path="pkg", content="<error reading file: not a file>")]
        assert ctx.missing_files == []

    async def test_a_host_file_is_read_as_utf8(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        (tmp_path / "rubric.md").write_text("Café — rationale\nμ test", encoding="utf-8")
        ctx = await build(workspace, files=["$REFERENCE_DIR/rubric.md"], reference_dir=tmp_path)
        assert ctx.files[0].content == "Café — rationale\nμ test"

    @pytest.mark.parametrize("token", ["$TASK_DIRECTORY", "$REFERENCE_DIRECTORY"])
    async def test_a_name_that_is_not_the_reference_token_falls_through_to_the_workspace(
        self, workspace: EnvWorkspace, plant: Plant, token: str
    ) -> None:
        plant(**{f"{token}__x.md": "ws"})
        ctx = await build(workspace, files=[f"{token}/x.md"])
        assert ctx.files[0].content == "ws"

    async def test_long_content_is_truncated(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"big.py": "x" * 500})
        ctx = await build(workspace, files=["big.py"], max_file_chars=100)
        assert ctx.files[0].content is not None
        assert "... (truncated, orig 500 chars)" in ctx.files[0].content

    async def test_a_file_with_no_separator_in_the_budget_is_only_the_marker(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        """A cap never splits a word, so one minified line longer than the budget is dropped."""
        plant(**{"min.css": "a" * 500})
        ctx = await build(workspace, files=["min.css"], max_file_chars=100)
        assert ctx.files[0].content == "\n... (truncated, orig 500 chars)"

    async def test_no_truncation_at_the_exact_boundary(self, workspace: EnvWorkspace, plant: Plant) -> None:
        plant(**{"exact.py": "x" * 100})
        ctx = await build(workspace, files=["exact.py"], max_file_chars=100)
        assert ctx.files[0].content == "x" * 100


class TestAHostFileThatCannotBeRead:
    async def test_the_judge_does_not_grade_without_it(
        self, workspace: EnvWorkspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = reference(tmp_path, **{"rubric.md": "the rules"})

        def refusing(self: Path, **kwargs: Any) -> str:
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "read_text", refusing)
        with pytest.raises(CheckerMisuseError, match=r"rubric\.md cannot be read \(denied\)"):
            await build(workspace, files=["$REFERENCE_DIR/rubric.md"], reference_dir=directory)

    async def test_a_file_whose_state_cannot_be_read_is_not_a_missing_one(
        self, workspace: EnvWorkspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A parent directory that denies the search fails the stat, before any read."""
        directory = reference(tmp_path, **{"rubric.md": "the rules"})
        real_stat = Path.stat

        def refusing(self: Path, **kwargs: Any) -> os.stat_result:
            if self.name == "rubric.md":
                raise PermissionError("denied")
            return real_stat(self, **kwargs)

        monkeypatch.setattr(Path, "stat", refusing)
        with pytest.raises(CheckerMisuseError, match=r"rubric\.md cannot be read \(denied\)"):
            await build(workspace, files=["$REFERENCE_DIR/rubric.md"], reference_dir=directory)

    async def test_a_file_that_is_not_utf8_gets_no_grade(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path)
        (directory / "blob.bin").write_bytes(b"\xff\xfe\x00")
        with pytest.raises(CheckerMisuseError, match=r"blob\.bin cannot be read .*utf-8"):
            await build(workspace, files=["$REFERENCE_DIR/blob.bin"], reference_dir=directory)

    async def test_a_directory_gets_no_grade(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path)
        (directory / "sub").mkdir()
        with pytest.raises(CheckerMisuseError, match=r"/sub cannot be read \(not a regular file\)"):
            await build(workspace, files=["$REFERENCE_DIR/sub"], reference_dir=directory)

    async def test_a_path_under_a_file_is_missing(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"rubric.md": "the rules"})
        ctx = await build(workspace, files=["$REFERENCE_DIR/rubric.md/below"], reference_dir=directory)
        assert ctx.missing_files == ["$REFERENCE_DIR/rubric.md/below"]


class TestTheReference:
    async def test_the_reference_is_rendered_and_its_bytes_become_scrub_keys(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        directory = reference(tmp_path, **{"solution.py": "SOLUTION_BODY_12345"})
        ctx = await build(workspace, include_reference=True, reference_dir=directory)
        assert ctx.reference is not None
        assert "--- solution.py ---\nSOLUTION_BODY_12345" in ctx.reference
        assert ctx.reference_secrets == ["SOLUTION_BODY_12345"]

    async def test_an_empty_reference_is_treated_as_absent(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        ctx = await build(workspace, include_reference=True, reference_dir=reference(tmp_path))
        assert ctx.reference is None
        assert ctx.reference_secrets == []

    async def test_a_requested_reference_the_task_never_set_is_silently_omitted(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_reference=True, reference_dir=None)
        assert ctx.reference is None
        assert ctx.degraded_notes == []

    async def test_a_reference_not_requested_is_not_read(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"solution.py": "SOLUTION_BODY_12345"})
        ctx = await build(workspace, include_reference=False, reference_dir=directory)
        assert ctx.reference is None
        assert ctx.reference_secrets == []

    async def test_a_reference_dir_file_entry_is_a_scrub_key(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"solution.py": "SOLUTION_BODY_12345"})
        ctx = await build(workspace, files=["$REFERENCE_DIR/solution.py"], reference_dir=directory)
        assert ctx.files[0].content == "SOLUTION_BODY_12345"
        assert ctx.reference_secrets == ["SOLUTION_BODY_12345"]

    async def test_a_reference_dir_file_entry_that_is_absent_is_missing(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        ctx = await build(workspace, files=["$REFERENCE_DIR/absent.md"], reference_dir=reference(tmp_path))
        assert ctx.missing_files == ["$REFERENCE_DIR/absent.md"]
        assert ctx.files[0].content is None

    async def test_a_reference_dir_file_entry_without_a_reference_is_missing_not_a_workspace_read(
        self, workspace: EnvWorkspace, plant: Plant
    ) -> None:
        plant(**{"$REFERENCE_DIR__rubric.md": "planted"})
        ctx = await build(workspace, files=["$REFERENCE_DIR/rubric.md"], reference_dir=None)
        assert ctx.missing_files == ["$REFERENCE_DIR/rubric.md"]

    async def test_a_bare_reference_dir_token_resolves_to_the_directory(self, tmp_path: Path) -> None:
        directory = reference(tmp_path)
        assert resolve_host_path("$REFERENCE_DIR", directory) == directory.resolve()

    async def test_a_truncated_reference_file_yields_both_scrub_shapes(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        directory = reference(tmp_path, **{"solution.py": "S " * 150})
        ctx = await build(workspace, files=["$REFERENCE_DIR/solution.py"], reference_dir=directory, max_file_chars=100)
        assert len(ctx.reference_secrets) == 3, "the whole file, its truncated form, and its one long line"
        assert ctx.reference_secrets[0] == "S " * 150
        assert ctx.reference_secrets[1].startswith("S " * 50)
        assert ctx.reference_secrets[2] == ("S " * 150).strip()

    async def test_include_reference_records_the_truncated_form_too(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        directory = reference(tmp_path, **{"solution.py": "S " * 150})
        ctx = await build(workspace, include_reference=True, reference_dir=directory, max_file_chars=100)
        assert any(key.startswith("S " * 50) and len(key) < 300 for key in ctx.reference_secrets)

    def test_render_orders_files_deterministically(self, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"z.py": "zz", "a.py": "aa", "m__n.py": "nn"})
        rendered = render_reference_dir(directory, DEFAULT_REFERENCE_LIMITS, 1000) or ""
        assert rendered.index("--- a.py ---") < rendered.index("--- m/n.py ---") < rendered.index("--- z.py ---")

    def test_render_truncates_each_file(self, tmp_path: Path) -> None:
        rendered = render_reference_dir(reference(tmp_path, **{"a.py": "x" * 50}), DEFAULT_REFERENCE_LIMITS, 10) or ""
        assert "truncated, orig 50 chars" in rendered

    def test_render_drops_files_past_the_prompt_budget_and_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(judge_context, "MAX_RENDERED_REFERENCE_CHARS", 40)
        rendered = render_reference_dir(
            reference(tmp_path, **{"a.py": "a" * 20, "b.py": "b" * 20, "c.py": "c" * 20}), DEFAULT_REFERENCE_LIMITS, 100
        )
        assert rendered is not None
        assert "--- a.py ---" in rendered
        assert "further reference file(s) omitted: prompt budget" in rendered

    def test_render_of_an_empty_reference_is_none(self, tmp_path: Path) -> None:
        assert render_reference_dir(reference(tmp_path), DEFAULT_REFERENCE_LIMITS, 100) is None

    def test_a_missing_reference_directory_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(CheckerMisuseError, match="nope cannot be read"):
            collect_reference_secrets(tmp_path / "nope", DEFAULT_REFERENCE_LIMITS, None)

    def test_secrets_skip_symlinks(self, tmp_path: Path) -> None:
        outside = tmp_path / "secret.txt"
        outside.write_text("OUTSIDE_SECRET_BODY", encoding="utf-8")
        directory = reference(tmp_path, **{"real.txt": "REAL_SECRET_BODY_1"})
        (directory / "link.txt").symlink_to(outside)
        assert collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS, None) == ["REAL_SECRET_BODY_1"]

    def test_a_text_file_past_the_file_limit_is_refused_by_name(self, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"a.txt": "AAAAAAAAAA", "b.txt": "BBBBBBBBBB", "c.txt": "CCCCCCCCCC"})
        with pytest.raises(CheckerMisuseError, match=r"more than 2 text files .*c\.txt.*include_reference: false"):
            collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS._replace(files=2), None)

    def test_a_file_that_no_judge_sees_does_not_count(self, tmp_path: Path) -> None:
        """A binary and an empty file are never given to a judge, so neither uses up the file limit."""
        directory = reference(tmp_path, **{"a.txt": "AAAAAAAAAA", "b.txt": "BBBBBBBBBB", "z.txt": ""})
        (directory / "image.png").write_bytes(b"\x89PNG\xff\xfe")
        assert collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS._replace(files=2), None) == [
            "AAAAAAAAAA",
            "BBBBBBBBBB",
        ]

    def test_an_exact_fit_is_accepted_and_one_byte_over_is_refused(self, tmp_path: Path) -> None:
        fit = reference(tmp_path / "fit", **{"a.txt": "A" * 10, "b.txt": "B" * 10})
        assert collect_reference_secrets(fit, DEFAULT_REFERENCE_LIMITS._replace(bytes=20), None) == ["A" * 10, "B" * 10]
        over = reference(tmp_path / "over", **{"a.txt": "A" * 10, "b.txt": "B" * 11})
        with pytest.raises(CheckerMisuseError, match=r"20 bytes of text .*b\.txt"):
            collect_reference_secrets(over, DEFAULT_REFERENCE_LIMITS._replace(bytes=20), None)
        after_a_fit = reference(tmp_path / "after", **{"a.txt": "A" * 10, "b.txt": "B" * 10, "c.txt": "C"})
        with pytest.raises(CheckerMisuseError, match=r"20 bytes of text .*c\.txt"):
            collect_reference_secrets(after_a_fit, DEFAULT_REFERENCE_LIMITS._replace(bytes=20), None)

    def test_the_byte_limit_counts_bytes_and_not_characters(self, tmp_path: Path) -> None:
        with pytest.raises(CheckerMisuseError, match=r"a\.txt"):
            collect_reference_secrets(
                reference(tmp_path, **{"a.txt": "\u00e9" * 10}), DEFAULT_REFERENCE_LIMITS._replace(bytes=15), None
            )

    def test_a_binary_over_the_byte_limit_is_skipped(self, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"b.txt": "BBBBBBBBBB"})
        (directory / "a.bin").write_bytes(b"\xff" * 100)
        assert collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS._replace(bytes=15), None) == ["BBBBBBBBBB"]

    def test_a_text_over_the_limit_is_refused_without_a_read_to_its_end(self, tmp_path: Path) -> None:
        """The bad last byte makes a full read fail to decode, and a file that does not decode is skipped."""
        directory = reference(tmp_path)
        directory.mkdir(exist_ok=True)
        (directory / "big.txt").write_bytes(b"A" * 1_000_000 + b"\xff")
        with pytest.raises(CheckerMisuseError, match=r"big\.txt"):
            collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS._replace(bytes=15), None)

    async def test_a_judge_of_a_cut_reference_gets_no_context(self, workspace: EnvWorkspace, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{f"{n:03}.txt": "x" for n in range(201)})
        with pytest.raises(CheckerMisuseError):
            await build(workspace, include_reference=True, reference_dir=directory)

    @pytest.mark.parametrize("error", [FileNotFoundError("vanished"), PermissionError("denied")])
    def test_a_file_that_vanishes_or_does_not_read_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
    ) -> None:
        directory = reference(tmp_path, **{"real.txt": "real content", "ghost.txt": "ghost content"})
        real_open = Path.open

        def flaky_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self.name == "ghost.txt":
                raise error
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", flaky_open)
        with pytest.raises(CheckerMisuseError, match=r"ghost\.txt cannot be read.*include_reference: false"):
            collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS, None)

    def test_the_walk_order_is_sorted_rglob_order(self, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"a__b.txt": "1", "a.txt": "2", "a-b__c": "3", "A__z": "4", "ab": "5"})
        walked = [path for path, _ in iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS)]
        assert walked == [path for path in sorted(directory.rglob("*")) if path.is_file()]

    def test_the_walk_lists_no_directory_after_the_file_it_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = reference(tmp_path, **{"a.txt": "1", "b.txt": "2", "c.txt": "3", "z__d.txt": "4"})
        listed: list[str] = []
        real_iterdir = Path.iterdir

        def recording_iterdir(self: Path) -> Any:
            listed.append(self.name)
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", recording_iterdir)
        with pytest.raises(CheckerMisuseError):
            list(iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS._replace(files=2)))
        assert listed == ["reference"]

    @pytest.mark.parametrize("refused", ["reference", "b"], ids=["root", "sub-directory"])
    def test_a_directory_that_cannot_be_listed_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: str
    ) -> None:
        directory = reference(tmp_path, **{"a__1.txt": "one", "b__2.txt": "two", "c__3.txt": "three"})
        real_iterdir = Path.iterdir

        def refusing_iterdir(self: Path) -> Any:
            """Only below the reference: the temp-directory sensor lists its own root at teardown."""
            if self.name == refused and self.is_relative_to(directory):
                raise PermissionError("denied")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", refusing_iterdir)
        with pytest.raises(CheckerMisuseError, match=rf"{refused} cannot be read"):
            list(iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS))

    @pytest.mark.parametrize("error", [FileNotFoundError, NotADirectoryError])
    def test_a_directory_that_vanishes_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
    ) -> None:
        directory = reference(tmp_path, **{"a__1.txt": "one", "b__2.txt": "two"})
        real_iterdir = Path.iterdir

        def flaky_iterdir(self: Path) -> Any:
            if self == directory / "b":
                raise error("vanished")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", flaky_iterdir)
        with pytest.raises(CheckerMisuseError, match=r"b cannot be read \(vanished\)"):
            list(iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS))

    def test_each_file_that_no_judge_can_get_is_named_in_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = reference(tmp_path, **{"a.txt": "one", "empty.txt": "", "sub__b.txt": "two"})
        (directory / "latin.md").write_bytes("caf\u00e9".encode("latin-1"))
        (directory / "link.md").symlink_to(directory / "a.txt")
        assert [text for _, text in iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS)] == ["one", "two"]
        assert [record.args for record in caplog.records] == [(directory, "latin.md, link.md")]

    async def test_one_judge_context_names_the_skipped_files_once(
        self, workspace: EnvWorkspace, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        directory = reference(tmp_path, **{"a.txt": "one"})
        (directory / "blob.bin").write_bytes(b"\xff\xfe\x00")
        await build(workspace, include_reference=True, reference_dir=directory)
        assert [record.args for record in caplog.records if record.levelno == logging.WARNING] == [
            (directory, "blob.bin")
        ]

    def test_a_link_is_not_followed_to_learn_what_it_is(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A link into a directory that cannot be searched makes ``is_dir`` raise."""
        directory = reference(tmp_path, **{"a.txt": "one"})
        (directory / "link").symlink_to(tmp_path / "elsewhere")
        real_is_dir = Path.is_dir

        def refusing_is_dir(self: Path, **kwargs: Any) -> bool:
            if self.name == "link":
                raise PermissionError("denied")
            return real_is_dir(self, **kwargs)

        monkeypatch.setattr(Path, "is_dir", refusing_is_dir)
        assert [text for _, text in iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS)] == ["one"]

    def test_an_entry_that_gives_no_file_status_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A directory that lists its names and refuses their status, as mode 0444 does."""
        directory = reference(tmp_path, **{"a.txt": "one"})

        def refusing_lstat(self: Path) -> Any:
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "lstat", refusing_lstat)
        with pytest.raises(CheckerMisuseError, match=r"a\.txt cannot be read"):
            list(iter_reference_files(directory, DEFAULT_REFERENCE_LIMITS))

    def test_a_binary_file_is_skipped(self, tmp_path: Path) -> None:
        directory = reference(tmp_path, **{"text.txt": "TEXT_BODY_12345"})
        (directory / "blob.bin").write_bytes(b"\xff\xfe\x00")
        assert collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS, None) == ["TEXT_BODY_12345"]


class TestTheTrajectoryBlocks:
    async def test_a_one_message_turn_is_the_agent_output_and_has_no_final_reply_block(
        self, workspace: EnvWorkspace
    ) -> None:
        ctx = await build(workspace, include_agent_output=True, trajectory=with_reply("I did X"))
        assert (ctx.agent_output, ctx.final_reply) == ("I did X", None)

    async def test_the_agent_output_is_every_message_of_the_latest_turn(self, workspace: EnvWorkspace) -> None:
        """ADR 0031#judge-reads-whole-turn: a question asked before the last message reaches the judge."""
        steps = [
            factories.user_step(1, 1, message="plan it"),
            factories.agent_step(2, 1, message="Which folder: Shared or Finance?"),
            factories.tool_step(3, 1),
            factories.agent_step(4, 1, message="I planned it for Shared."),
        ]
        entry = factories.turn_entry(1, final_reply="I planned it for Shared.")
        ctx = await build(workspace, include_agent_output=True, trajectory=factories.trajectory(steps, turns=[entry]))
        assert ctx.agent_output == "Which folder: Shared or Finance?\n\nI planned it for Shared."
        assert ctx.final_reply == "I planned it for Shared."

    async def test_each_dialog_reply_is_every_message_of_its_turn(self, workspace: EnvWorkspace) -> None:
        steps = [
            factories.user_step(1, 1, message="hello"),
            factories.agent_step(2, 1, message="Which folder?"),
            factories.agent_step(3, 1, message="I'll wait."),
        ]
        trajectory = factories.trajectory(steps, turns=[factories.turn_entry(1, final_reply="I'll wait.")])
        ctx = await build(workspace, include_dialog=True, trajectory=trajectory)
        assert pairs(ctx) == [("hello", "Which folder?\n\nI'll wait.")]

    async def test_a_long_turn_keeps_its_start_and_its_final_reply(self, workspace: EnvWorkspace) -> None:
        text = "FIRST_QUESTION " + "y " * 400 + "FINAL_REPLY"
        ctx = await build(workspace, include_agent_output=True, max_file_chars=200, trajectory=with_reply(text))
        output = ctx.agent_output or ""
        assert len(output) <= 200
        assert output.startswith("FIRST_QUESTION")
        assert output.endswith("FINAL_REPLY")
        assert f"(truncated, orig {len(text)} chars)" in output

    async def test_agent_output_without_a_trajectory_is_a_degraded_note(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_agent_output=True, trajectory=None)
        assert ctx.agent_output is None
        assert "include_agent_output requested but no turn records available" in ctx.degraded_notes

    async def test_an_empty_final_reply_is_a_degraded_note(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_agent_output=True, trajectory=with_reply(""))
        assert ctx.agent_output is None
        assert "include_agent_output requested but latest agent output is empty" in ctx.degraded_notes

    async def test_the_agent_output_falls_back_to_the_streamed_text(self, workspace: EnvWorkspace) -> None:
        """A 0.12.7 codex turn keeps its answer in ``agent_output`` only."""
        ctx = await build(workspace, include_agent_output=True, trajectory=with_reply(None, streamed="I found X"))
        assert ctx.agent_output == "I found X"
        assert ctx.degraded_notes == []

    async def test_the_dialog_falls_back_to_the_streamed_text(self, workspace: EnvWorkspace) -> None:
        trajectory = factories.trajectory(
            [factories.user_step(1, 1, message="hello"), factories.agent_step(2, 1, message="")],
            turns=[factories.turn_entry(1, final_reply=None, agent_output="I found X")],
        )
        ctx = await build(workspace, include_dialog=True, trajectory=trajectory)
        assert pairs(ctx) == [("hello", "I found X")]

    async def test_tool_calls_are_the_latest_attempts_only(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_tool_calls=True, trajectory=_retried("ls first", "ls second"))
        assert ctx.tool_calls_summary is not None
        assert "ls second" in ctx.tool_calls_summary
        assert "ls first" not in ctx.tool_calls_summary

    async def test_a_retry_with_no_calls_has_no_tool_block(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_tool_calls=True, trajectory=_retried("ls first", None))
        assert ctx.tool_calls_summary is None

    async def test_the_agent_output_is_truncated(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_agent_output=True, max_file_chars=100, trajectory=with_reply("y" * 500))
        assert ctx.agent_output is not None
        assert "... (truncated" in ctx.agent_output

    async def test_tool_calls_are_summarised(self, workspace: EnvWorkspace) -> None:
        trajectory = with_reply("done", [ToolCallSpec(tool="Bash", parameters={"command": "ls"})])
        ctx = await build(workspace, include_tool_calls=True, trajectory=trajectory)
        assert ctx.tool_calls_summary is not None
        assert "Bash" in ctx.tool_calls_summary

    async def test_the_tool_call_block_is_cut_at_max_file_chars(self, workspace: EnvWorkspace) -> None:
        filler = "cd /work && " + "echo x && " * 28
        commands = [filler + "echo done"] * 29 + [filler + "echo LAST_PART"]
        trajectory = with_reply("done", [ToolCallSpec(tool="Bash", parameters={"command": c}) for c in commands])
        ctx = await build(workspace, include_tool_calls=True, max_file_chars=3_000, trajectory=trajectory)
        block = ctx.tool_calls_summary or ""
        assert len(block) <= 3_000
        assert block.startswith("  1. ")
        assert "echo LAST_PART" in block
        assert block.count("[truncated]") == 1
        roomy = await build(workspace, include_tool_calls=True, max_file_chars=20_000, trajectory=trajectory)
        assert "[truncated]" not in (roomy.tool_calls_summary or "")

    async def test_tool_calls_without_a_trajectory_is_a_degraded_note(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_tool_calls=True, trajectory=None)
        assert ctx.tool_calls_summary is None
        assert any("include_tool_calls" in note for note in ctx.degraded_notes)

    async def test_a_turn_with_no_calls_is_silently_omitted(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_tool_calls=True, trajectory=with_reply("done"))
        assert ctx.tool_calls_summary is None
        assert all("include_tool_calls" not in note for note in ctx.degraded_notes)

    async def test_the_dialog_collects_every_turn(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, trajectory=dialog(("hello", "hi"), ("add a button", "done")))
        assert pairs(ctx) == [("hello", "hi"), ("add a button", "done")]

    async def test_a_dialog_without_a_trajectory_is_a_degraded_note(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, trajectory=None)
        assert ctx.dialog == []
        assert any("include_dialog" in note for note in ctx.degraded_notes)

    async def test_a_trajectory_with_no_turn_entries_is_a_degraded_note(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, trajectory=factories.trajectory(turns=[]))
        assert ctx.dialog == []
        assert any("include_dialog" in note for note in ctx.degraded_notes)

    async def test_empty_messages_are_kept_as_an_empty_pair(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, trajectory=dialog(("", "")))
        assert pairs(ctx) == [("", "")]

    async def test_within_the_budget_nothing_is_dropped_and_no_note_is_written(self, workspace: EnvWorkspace) -> None:
        turns = [("hi", "hello")] * 3
        ctx = await build(workspace, include_dialog=True, max_dialog_chars=80_000, trajectory=dialog(*turns))
        assert len(ctx.dialog) == 3
        assert all("dropped" not in note for note in ctx.degraded_notes)

    async def test_long_messages_are_truncated_each(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, max_file_chars=100, trajectory=dialog(("u" * 500, "a" * 500)))
        assert "... (truncated" in ctx.dialog[0].prompt
        assert "... (truncated" in ctx.dialog[0].reply

    async def test_a_truncated_turn_keeps_its_turn_identity(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=True, max_file_chars=5, trajectory=_retried("ls first", "ls"))
        assert [(turn.turn, turn.attempt, turn.superseded) for turn in ctx.dialog] == [(1, 1, True), (1, 2, False)]
        assert all("... (truncated" in turn.prompt for turn in ctx.dialog)

    async def test_the_aggregate_budget_drops_trailing_turns_and_says_so(self, workspace: EnvWorkspace) -> None:
        turns = [("u" * 100, "a" * 100)] * 4
        ctx = await build(workspace, include_dialog=True, max_dialog_chars=500, trajectory=dialog(*turns))
        assert len(ctx.dialog) == 2
        assert any("dropped 2 trailing turn" in n and "max_dialog_chars=500" in n for n in ctx.degraded_notes)

    async def test_the_first_turn_is_kept_even_over_budget(self, workspace: EnvWorkspace) -> None:
        ctx = await build(
            workspace, include_dialog=True, max_dialog_chars=10, trajectory=dialog(("u" * 1000, "a" * 1000))
        )
        assert len(ctx.dialog) == 1
        assert all("dropped" not in note for note in ctx.degraded_notes)

    async def test_a_dialog_not_requested_is_not_collected(self, workspace: EnvWorkspace) -> None:
        ctx = await build(workspace, include_dialog=False, trajectory=dialog(("hi", "hello")))
        assert ctx.dialog == []


class TestScrub:
    def test_it_redacts_a_secret(self) -> None:
        assert ReferenceScrubber(["REF_SOLUTION_BLOCK_42"]).scrub("a REF_SOLUTION_BLOCK_42 b") == f"a {REDACTED} b"

    def test_a_secret_under_eight_characters_is_left_alone(self) -> None:
        assert ReferenceScrubber(["REF"]).scrub("a REF b") == "a REF b"
        assert ReferenceScrubber(["hello1"]).scrub("hello1") == "hello1"

    def test_every_secret_of_a_list_is_redacted(self) -> None:
        scrubber = ReferenceScrubber(["FIRST_SECRET_LONG_AAAAA", "SECOND_SECRET_LONG_BBBBB"])
        out = scrubber.scrub("open FIRST_SECRET_LONG_AAAAA and SECOND_SECRET_LONG_BBBBB")
        assert out.count(REDACTED) == 2

    def test_a_quoted_line_of_a_reference_is_redacted_and_a_short_one_is_kept(self, tmp_path: Path) -> None:
        line = "total = sum(price * qty for item)"
        directory = reference(tmp_path, **{"solution.py": f"import os\n    {line}\nreturn total_cost\n"})
        keys = collect_reference_secrets(directory, DEFAULT_REFERENCE_LIMITS, None)
        rationale = f"the agent wrote `{line}` and `import os`"
        assert ReferenceScrubber(keys).scrub(rationale) == f"the agent wrote `{REDACTED}` and `import os`"

    def test_a_whole_file_quote_is_one_redaction(self, tmp_path: Path) -> None:
        text = "def solve(numbers, reverse):\n    return sorted(numbers)[::-1]\n"
        keys = collect_reference_secrets(reference(tmp_path, **{"solution.py": text}), DEFAULT_REFERENCE_LIMITS, None)
        assert ReferenceScrubber(keys).scrub(f"see {text} end") == f"see {REDACTED} end"

    def test_the_longest_key_at_a_place_is_the_one_redacted(self) -> None:
        keys = ["S" * 20 + tail for tail in ("", "o", "on", "one")]
        assert ReferenceScrubber(keys).scrub("S" * 20 + "one") == REDACTED

    async def test_a_reference_named_in_files_gets_its_line_keys_too(
        self, workspace: EnvWorkspace, tmp_path: Path
    ) -> None:
        line = "SELECT name FROM users WHERE active"
        directory = reference(tmp_path, **{"q.sql": f"-- query\n{line}\n"})
        ctx = await build(workspace, files=["$REFERENCE_DIR/q.sql"], reference_dir=directory)
        assert line in ctx.reference_secrets
        assert reference_keys(f"-- query\n{line}\n", None) == [f"-- query\n{line}\n", line]

    def test_only_the_keys_that_occur_are_matched(self) -> None:
        """A large reference adds thousands of line keys; the alternation holds only the hits."""
        keys = [f"reference line number {index:05d}" for index in range(20_000)]
        assert ReferenceScrubber(keys).scrub(f"quoted {keys[123]} here") == f"quoted {REDACTED} here"
        assert ReferenceScrubber(keys).scrub("nothing quoted") == "nothing quoted"

    @pytest.mark.parametrize(("size", "scans"), [(19, 1), (20, 0), (1_000, 0), (1_001, 1)])
    def test_only_a_key_that_is_too_short_or_too_long_to_look_up_is_searched_for(self, size: int, scans: int) -> None:
        class Scanned(str):
            __slots__ = ()
            count = 0

            def __contains__(self, key: str, /) -> bool:
                Scanned.count += 1
                return super().__contains__(key)

        key = "k" * size
        assert ReferenceScrubber([key]).occurring(Scanned(f"a {key} b")) == {key}
        assert Scanned.count == scans

    @pytest.mark.parametrize("size", [8, 19, 20, 21, 45])
    @pytest.mark.parametrize("frame", ["{}", "{} after", "before {}", "12\t    {}\n13"])
    def test_a_key_of_any_length_is_redacted_anywhere(self, size: int, frame: str) -> None:
        key = "".join(chr(ord("a") + index % 26) for index in range(size))
        assert ReferenceScrubber([key]).scrub(frame.format(key)) == frame.format(REDACTED)

    @pytest.mark.parametrize(
        ("text", "keys"),
        [
            ("S" * 20 + "one", ["S" * 20, "S" * 20 + "one", "S" * 20 + "two", "S" * 20 + "one more"]),
            ("S" * 20 + "a" + "E" * 20, ["S" * 20 + "a" + "E" * 20, "S" * 20 + "b" + "E" * 20]),
            ("abcdefghij" * 3, ["abcdefghij" * 2, "fghijabcde" * 2, "abcdefghij" * 4]),
            ("=" * 60, ["=" * 7, "=" * 8, "=" * 30, "=" * 60, "=" * 61]),
            ("short", ["short", "x" * 20]),
            (
                "H" * (judge_context.MAX_LOOKUP_KEY_CHARS + 1),
                ["H" * (judge_context.MAX_LOOKUP_KEY_CHARS + n) for n in range(-1, 3)],
            ),
        ],
        ids=["shared start", "shared ends", "overlap", "one character", "short text", "longest lookup"],
    )
    def test_the_keys_found_are_exactly_those_in_the_text(self, text: str, keys: list[str]) -> None:
        expected = {key for key in keys if len(key) >= judge_context.MIN_SECRET_CHARS and key in text}
        assert ReferenceScrubber(keys).occurring(text) == expected

    def test_no_secrets_is_a_no_op(self) -> None:
        assert ReferenceScrubber().scrub("text") == "text"

    def test_scrub_runs_before_the_clip_so_no_fragment_survives(self) -> None:
        secret = "REFERENCE_SOLUTION_BLOCK_" + "A" * 5_000
        transcript = build_judge_transcript(
            raw_verdict='{"score": 0.5, "rationale": "ok"}',
            judge_prompt=f"REFERENCE SOLUTION:\n```\n{secret}\n```\n\nGRADING PROMPT: ...",
            judge_system_prompt="strict reviewer",
            max_chars=500,
            scrubber=ReferenceScrubber([secret]),
        )
        assert "REFERENCE_SOLUTION_BLOCK" not in transcript.judge_prompt
        assert "A" * 100 not in transcript.judge_prompt
        assert REDACTED in transcript.judge_prompt

    def test_a_verdict_that_echoes_the_reference_is_scrubbed_before_it_is_clipped(self) -> None:
        """The clip lands inside the echo; a truncate-first order would leave the head of the secret."""
        secret = "REFERENCE_SOLUTION_BLOCK_" + "A" * 5_000
        transcript = build_judge_transcript(
            raw_verdict=f'{{"score": 0.5, "rationale": "the reference is {secret}"}}',
            judge_prompt="GRADING PROMPT: ...",
            judge_system_prompt="strict reviewer",
            max_chars=500,
            scrubber=ReferenceScrubber([secret]),
        )
        assert "REFERENCE_SOLUTION_BLOCK" not in transcript.raw_verdict
        assert "A" * 100 not in transcript.raw_verdict
        assert REDACTED in transcript.raw_verdict


class TestSmallHelpers:
    def test_truncate(self) -> None:
        assert truncate("abc", 10) == "abc"
        assert truncate("abcde", 5) == "abcde"
        assert truncate("abc defgh ijk", 10) == "abc defgh \n... (truncated, orig 13 chars)"
        assert truncate("x" * 20, 10) == "\n... (truncated, orig 20 chars)", "no separator in the budget: dropped whole"

    def test_format_details(self) -> None:
        assert format_details(0.75, "solid", [], []) == "score=0.750\nrationale: solid"
        text = format_details(0.5, "meh", ["a.py"], ["note one", "note two"])
        assert "missing_files: ['a.py']" in text
        assert "notes: note one; note two" in text


class TestSummarizeCommands:
    """`summarize_commands`: one numbered line per tool call."""

    @staticmethod
    def calls(*specs: ToolCallSpec):
        return tool_calls(trajectory_of(list(specs)))

    def test_no_calls_is_none(self) -> None:
        assert summarize_commands([]) is None

    def test_a_bash_command_is_shown(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": "ls -la"})))
        assert summary == "  1. [success] Bash `ls -la` → ok"

    def test_a_read_file_path_is_shown(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Read", parameters={"file_path": "main.py"})))
        assert "Read main.py" in (summary or "")

    def test_a_grep_pattern_is_shown(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Grep", parameters={"pattern": "TODO"})))
        assert "Grep pattern=TODO" in (summary or "")

    def test_an_unknown_status_falls_back(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": "ls"}, status=None)))
        assert "[unknown]" in (summary or "")

    def test_a_command_up_to_the_cap_is_whole(self) -> None:
        """The nightly's longest command was 963 chars; past the cap the head and the end survive."""
        whole = (COMPOUND_HEAD + COMPOUND_STEP * 12)[: COMMAND_CHARS - len(" && echo ok")] + " && echo ok"
        assert len(whole) == COMMAND_CHARS
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": whole})))
        assert summary == f"  1. [success] Bash `{whole}` → ok"
        past = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": whole + " && echo END"})))
        assert past is not None
        assert past.startswith(f"  1. [success] Bash `{COMPOUND_HEAD}")
        assert COMMAND_CUT in past
        assert past.endswith("echo END` → ok")

    def test_a_command_with_no_separator_is_only_the_marker(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": "x" * 5000})))
        assert summary == f"  1. [success] Bash `{COMMAND_CUT}` → ok"

    def test_several_calls_are_numbered(self) -> None:
        summary = summarize_commands(
            self.calls(
                ToolCallSpec(tool="Bash", parameters={"command": "a"}),
                ToolCallSpec(tool="Bash", parameters={"command": "b"}),
            )
        )
        assert (summary or "").splitlines()[1].startswith("  2. ")

    def test_the_result_preview_follows_the_arrow(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Bash", parameters={"command": "ls"}))) or ""
        assert " → " in summary

    def test_the_numbering_ignores_gaps_in_the_sequence(self) -> None:
        summary = summarize_commands(
            self.calls(
                ToolCallSpec(tool="Bash", parameters={"command": "echo a"}, sequence=0),
                ToolCallSpec(tool="Bash", parameters={"command": "echo b"}, sequence=5),
                ToolCallSpec(tool="Bash", parameters={"command": "echo c"}, sequence=10),
            )
        )
        assert [line[:4] for line in (summary or "").splitlines()] == ["  1.", "  2.", "  3."]

    def test_the_agent_and_task_tools_show_their_description(self) -> None:
        summary = (
            summarize_commands(self.calls(ToolCallSpec(tool="Agent", parameters={"description": "explore"}))) or ""
        )
        assert "Agent (explore)" in summary
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Task", parameters={"description": "explore"}))) or ""
        assert "Task (explore)" in summary

    def test_a_glob_call_shows_its_pattern(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Glob", parameters={"pattern": "**/*.py"}))) or ""
        assert "Glob pattern=**/*.py" in summary

    def test_a_task_call_without_a_description_shows_no_detail(self) -> None:
        summary = summarize_commands(self.calls(ToolCallSpec(tool="Task", parameters={}))) or ""
        assert summary == "  1. [success] Task → ok"


class TestTheTranscript:
    def test_a_glob_call_shows_its_pattern(self) -> None:
        calls = tool_calls(trajectory_of([ToolCallSpec(tool="Glob", parameters={"pattern": "**/*.py"})]))
        transcript = build_judge_transcript(raw_verdict="v", max_chars=1000, scrubber=ReferenceScrubber(), calls=calls)
        assert transcript.tool_calls[0].detail == "pattern=**/*.py"

    def test_the_budget_splits_sixty_thirty_ten(self) -> None:
        transcript = build_judge_transcript(
            raw_verdict="v " * 500,
            judge_prompt="p " * 500,
            judge_system_prompt="s " * 500,
            max_chars=100,
            scrubber=ReferenceScrubber(),
        )
        assert transcript.truncated is True
        assert transcript.raw_verdict.startswith("v " * 30 + "\n")
        assert transcript.judge_prompt.startswith("p " * 15 + "\n")
        assert transcript.judge_system_prompt.startswith("s " * 5 + "\n")

    def test_within_budget_nothing_is_marked_truncated(self) -> None:
        transcript = build_judge_transcript(
            raw_verdict="v", judge_prompt="p", judge_system_prompt="s", max_chars=100, scrubber=ReferenceScrubber()
        )
        assert transcript.truncated is False
        assert (transcript.raw_verdict, transcript.judge_prompt, transcript.judge_system_prompt) == ("v", "p", "s")

    def test_tool_calls_take_their_share_first_and_trailing_ones_are_dropped(self) -> None:
        calls = tool_calls(
            trajectory_of([ToolCallSpec(tool="Bash", parameters={"command": "x" * 50}) for _ in range(5)])
        )
        transcript = build_judge_transcript(raw_verdict="v", max_chars=150, scrubber=ReferenceScrubber(), calls=calls)
        assert 0 < len(transcript.tool_calls) < 5
        assert transcript.truncated is True

    def test_a_long_judge_command_keeps_its_tail(self) -> None:
        command = "cd /work && " + "echo x && " * 298 + "echo LAST_PART"
        calls = tool_calls(trajectory_of([ToolCallSpec(tool="Bash", parameters={"command": command})]))
        transcript = build_judge_transcript(raw_verdict="v", max_chars=5_000, scrubber=ReferenceScrubber(), calls=calls)
        detail = transcript.tool_calls[0].detail
        assert detail.endswith("echo LAST_PART")
        assert COMMAND_CUT in detail

    def test_the_usage_and_duration_are_carried(self) -> None:
        transcript = build_judge_transcript(
            raw_verdict="v",
            max_chars=100,
            scrubber=ReferenceScrubber(),
            token_usage=Usage(output=3),
            duration_seconds=1.5,
        )
        assert transcript.token_usage == Usage(output=3)
        assert transcript.duration_seconds == 1.5

    def test_a_tool_calls_detail_is_scrubbed_too(self) -> None:
        secret = "SECRET_IN_A_COMMAND_LINE"  # noqa: S105 — a canary, not a credential
        calls = tool_calls(trajectory_of([ToolCallSpec(tool="Bash", parameters={"command": f"cat {secret}"})]))
        transcript = build_judge_transcript(
            raw_verdict="v", max_chars=1000, scrubber=ReferenceScrubber([secret]), calls=calls
        )
        assert transcript.tool_calls[0].detail == f"cat {REDACTED}"

    def test_a_reference_longer_than_the_preview_cap_is_scrubbed_before_it_is_clipped(self) -> None:
        """A judge that reads a reference file back gets its first 200 chars into the result preview otherwise."""
        secret = "REFERENCE_SOLUTION_BLOCK_" + "A" * 5_000
        spec = ToolCallSpec(tool="Bash", parameters={"command": f"echo {secret}"}, result=secret)
        calls = tool_calls(trajectory_of([spec]))
        transcript = build_judge_transcript(
            raw_verdict="v", max_chars=5_000, scrubber=ReferenceScrubber([secret]), calls=calls
        )
        call = transcript.tool_calls[0]
        assert "REFERENCE_SOLUTION_BLOCK" not in call.result_preview
        assert "REFERENCE_SOLUTION_BLOCK" not in call.detail
        assert REDACTED in call.result_preview
        assert REDACTED in call.detail

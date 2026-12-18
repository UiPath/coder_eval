---
description: >-
  A/B-test AI coding agents with Coder Eval's experiment layer — Claude Code vs.
  Codex vs. Gemini, model vs. model, skill on vs. off, prompt vs. prompt — on
  identical tasks.
---

# A/B Experiment Guide

This page tells how to run the same tasks across several configuration [variants](GLOSSARY.md#variant) ("arms") and
compare them: model A against model B, a skill on against off, prompt X against prompt Y.

The experiment layer is part of resolution. It expands `tasks × variants` into fully
resolved tasks in the plan, the run executes them like any other task, and `run.json` and
`run.md` compare the variants.

## Table of Contents

- [Quick Start](#quick-start)
- [Experiment YAML Structure](#experiment-yaml-structure)
- [The 5-Layer Config Merge](#the-5-layer-config-merge)
- [What a Variant Can Override](#what-a-variant-can-override)
- [Recipe: A/B a Skill](#recipe-ab-a-skill)
- [Recipe: A/B a Model](#recipe-ab-a-model)
- [Recipe: A/B a Prompt](#recipe-ab-a-prompt)
- [Recipe: Smoke vs. e2e Flavors (Early Stop)](#recipe-smoke-vs-e2e-flavors-early-stop)
- [Replicates (Statistical Power)](#replicates-statistical-power)
- [Measuring the Difference](#measuring-the-difference)
- [CLI Reference](#cli-reference)
- [Reading the Report](#reading-the-report)

## Quick Start

```bash
# Run every task under tasks/ against the variants in an experiment:
coder-eval run -e experiments/model-comparison.yaml

# Scope to specific tasks:
coder-eval run -e experiments/plugin-comparison.yaml tasks/hello_date.yaml
```

`-e` takes the path of the experiment file. With no `-e`, the packaged default experiment applies
as one implicit variant (`default`). It is `experiments/default.yaml` in a source checkout (the
installed CLI reads its packaged copy). To change a default, pass your own experiment with `-e` or
override a value with `-D`. Add `-e` to make a run an A/B comparison. Use
`coder-eval plan -e <file>` first to see the resolved config of each variant.

## Experiment YAML Structure

An experiment file has four top-level keys:

```yaml
experiment_id: my-comparison # kebab-case, required
description: "What this experiment measures"

defaults: # optional — applied to every variant
  agent:
    type: claude-code
    by_type:
      claude-code:
        permission_mode: bypassPermissions
        allowed_tools: ["Skill", "Bash", "Read", "Write", "Edit", "Glob", "Grep"] # the only tools offered
  repeats: 3 # default replicate count for all variants

variants: # required — at least 1, unique variant_id
  - variant_id: arm-a
    description: "Baseline"
    agent:
      plugins: []
  - variant_id: arm-b
    description: "Treatment"
    agent:
      plugins:
        - type: "local"
          path: "$PLUGIN_PATH"
```

`defaults` is an `ExperimentDefaults` block. Each entry under `variants` is an
`ExperimentVariant`. Both carry **partial** `agent` dicts: you give only the keys that differ
from the layers below. The fields of all three models are in the
[experiment reference](TASK_REFERENCE.md#experiment-files-experimentdefinition).

## The 5-Layer Config Merge

Each resolved task is the merge of five layers. **The later layer wins**:

| #   | Layer               | Source                                                    |
| --- | ------------------- | --------------------------------------------------------- |
| 1   | Baseline defaults   | the packaged default experiment                           |
| 2   | Experiment defaults | `defaults:` block in your experiment YAML                 |
| 3   | Task config         | `tasks/<task>.yaml` (`agent:`, `run_limits:`, …)          |
| 4   | Variant overrides   | the per-variant block in your experiment YAML             |
| 5   | CLI flags           | `-D path=value` / `--set` and its two aliases (`--model`, `--driver`) — always wins |

One resolver merges all five layers. Each field declares once, on its model, how it merges.
A field merges the same way, whichever layer supplied it. The strategies are:

- **Replace.** Scalars (`agent.model`, `agent.permission_mode`, `run_limits.*`) and most lists
  (`allowed_tools`, `disallowed_tools`, `plugins`, …): the last layer wins. A variant's
  `allowed_tools: ["Read"]` replaces the lower list completely. `run_limits` merges per field,
  so a variant that sets `run_limits.max_tool_calls` keeps the task's `task_timeout`.
- **Deep.** Nested models (`sandbox.docker`, `python`, `node`, `limits`) and free-form dicts
  (`agent.sdk_options`): a higher layer that sets one sub-key (e.g. `docker.network`) keeps
  the siblings from below (e.g. `docker.image`).
- **Append.** `sandbox.docker.env_passthrough_extra` appends in layer order.
  `sandbox.template_sources` appends **task-first**: the task's own templates, then the
  experiment defaults' and the variant's after them.

A variant sets sandbox fields with a partial `sandbox:` block, such as
`sandbox: {driver: docker}`, which merges above the task's. It adds templates with
`template_sources:`, not with `sandbox.template_sources`. `plan` shows the layer that set each
field.

### Per-kind defaults with by_type

Layers 1 and 2 can have `by_type:` in their `agent:` block. Each entry is a sub-layer that
applies only when the resolved agent kind matches. It sits directly above its own layer, so
it stays **below the task**:

```yaml
defaults:
  agent:
    type: claude-code
    by_type:
      claude-code:
        model: claude-sonnet-4-6
        permission_mode: acceptEdits
      pi:
        model: openrouter/moonshotai/kimi-k3
```

The kind is the final `agent.type` across all five layers. Thus `--type pi` selects the `pi`
entry and does not get the `claude-code` one. `plan` refuses an entry for a kind that is not
registered, and an entry field that the kind's config does not have, also when the run does
not select that kind. An entry for a kind whose extra is not installed is refused, and the error
names the extra. `by_type` is not allowed on a task or on a variant, and an entry must not set
`type`.

Use `by_type` for a value that only one [harness](GLOSSARY.md#harness) honours. A harness refuses a field that it
does not support, so a plain `permission_mode: acceptEdits` in the defaults makes
`--type pi` fail at `plan` (see [Run-Limit Parity](agents/HARNESS_PARITY.md)).

## What a Variant Can Override

A variant and the `defaults` block set the same fields: `agent`, `simulation`, `repeats`,
`template_sources`, `prompt_mutations`, `initial_prompt`, `run_limits`, `checker_context`,
`sandbox`, `pre_run` and `post_run`. Each field and its type is in the
[`ExperimentVariant` reference](TASK_REFERENCE.md#experimentvariant). The driver is
`sandbox.driver`; a top-level `driver:` is refused.

- `pre_run` commands append in layer order, so a variant's run last. `post_run` commands run in
  the reverse order, so a variant's run first.
- A variant `initial_prompt` replaces the task's prompt. A `defaults` `initial_prompt` is a
  fallback: it fills only a task that has no prompt, is not simulated and is not `type: none`.
  The `prompt_mutations` then apply to it.
- A `${row.x}` in a variant or `defaults` `initial_prompt` is not substituted. Put row values in
  the task's own prompt.

The `agent` dict is the lever for most A/B tests. Any agent config field can change: `model`,
`permission_mode`, `allowed_tools`, `disallowed_tools`, `plugins`, `system_prompt`, and the
fields that a kind adds (for Claude Code: `setting_sources`,
`claude_settings`, `sdk_options`, `system_prompt_mode`; see the
[Claude Code agent guide](agents/CLAUDE_CODE.md)).

`checker_context` is not reachable with `-D`: the `-D` roots are `agent`, `run_limits` and
`sandbox`.

> **`system_prompt_mode` is a poor A/B lever.** A `replace` arm sends no default Claude Code
> prompt, so the difference measures the missing guidance (tool-call batching, conciseness),
> not your prompt text. To A/B the prompt content, change `system_prompt` and keep both arms
> on `append`.

> **Path resolution.** A plugin `path` in a variant resolves against the **working directory**
> of the command, after `$VAR` expansion. A prompt is inline text: give it as `initial_prompt` or
> `system_prompt`, with a YAML block scalar (`|`) for a long one.

## Recipe: A/B a Skill

Skills load **only** through the `plugins` field. So the skill A/B is "plugin absent against
plugin present":

```yaml
experiment_id: my-skill-impact
description: "Does the uipath-agents skill improve task completion?"

defaults:
  agent:
    type: claude-code
    by_type:
      claude-code:
        permission_mode: bypassPermissions
        model: claude-sonnet-5
        allowed_tools: ["Skill", "Bash", "Read", "Write", "Edit", "Glob", "Grep"]

variants:
  - variant_id: bare
    description: "No skill — baseline"
    agent:
      plugins: [] # skill unavailable

  - variant_id: with-skill
    description: "uipath-agents skill loaded"
    agent:
      plugins:
        - type: "local"
          path: "$PLUGIN_PATH" # plugin root or bare skills directory
```

Notes:

- Keep `"Skill"` in `allowed_tools` for **both** arms. The baseline has no plugin, so the
  tool has nothing to invoke. Thus the only variable is the skill. The list restricts the
  offered tools, also under `bypassPermissions`, so `plan` refuses an arm that stages a plugin
  with a list that has no `Skill`.
- A plugin only **offers** the skill. The model decides whether to invoke it. Add a
  [`skill_triggered`](TASK_DEFINITION_GUIDE.md#skill_triggered) [criterion](GLOSSARY.md#criterion) to measure _whether
  it fired_, beside the criteria that measure _whether the outcome improved_.
- `path` names a plugin root (`<path>/skills/<name>/SKILL.md`) or a bare skills directory
  (`<path>/<name>/SKILL.md`). Both are staged. A path with no skill fails `plan`, so the
  `with-skill` arm cannot silently match the baseline.
- The shipped `experiments/plugin-comparison.yaml` expects a `$PLUGIN_PATH` variable that
  points at your plugin root or skills directory.

Run it:

```bash
coder-eval run -e experiments/my-skill-impact.yaml tasks/skills/*.yaml
```

## Recipe: A/B a Model

```yaml
experiment_id: model-comparison
description: "Sonnet vs. Opus on the same tasks"

variants:
  - variant_id: sonnet
    agent: { model: claude-sonnet-5 }
  - variant_id: opus
    agent: { model: claude-opus-5 }
```

## Recipe: A/B a Prompt

Use `prompt_mutations` (transform the task prompt) or `initial_prompt` (replace it). The two
are mutually exclusive on one variant: a variant that sets both fails at load.

```yaml
experiment_id: prompt-phrasing
description: "Terse vs. detailed instructions"

variants:
  - variant_id: terse # uses the task's prompt unchanged
  - variant_id: detailed
    prompt_mutations:
      - type: suffix
        content: "Think step by step and validate your work before finishing."
```

### The mutation catalog

There are four mutation types: `prefix`, `suffix`, `replace` and `template`. They apply to the
base `initial_prompt` at variant resolution, before the plan is written. Their fields are in
the reference: [`PromptPrefix`](TASK_REFERENCE.md#promptprefix),
[`PromptSuffix`](TASK_REFERENCE.md#promptsuffix),
[`PromptReplace`](TASK_REFERENCE.md#promptreplace) and
[`PromptTemplate`](TASK_REFERENCE.md#prompttemplate).

- **Ordered.** `prompt_mutations` is a list. Each mutation operates on the result of the one
  before it. A `replace` after a `suffix` also rewrites the appended text. Keep the list short,
  and order it deliberately.
- **`prefix` / `suffix`** join with `separator`, default `"\n\n"`. Quote it in YAML, so that
  the escape is interpreted.
- **`replace`** is a literal replacement by default. With `regex: true`, `pattern` is a
  Python regular expression and `replacement` follows `re.sub`: `\1` backreferences work,
  and a pattern with no anchor can match more than you expect.
- **`template`** replaces each literal `{name}` with its value. It is not `str.format`, and it
  is not the `${row.<field>}` syntax of [datasets](DATASETS.md). A `{name}` with no entry in
  `variables` stays in the prompt, and no error occurs. Read the rendered prompt in `plan` to
  make sure.

Every mutation model forbids unknown fields, so a misspelled field (`text:` for `content:`)
fails at load.

When `defaults.prompt_mutations` and a variant's `prompt_mutations` are both set, they
**compose**: the defaults' mutations apply first, then the variant's.

## Recipe: Smoke vs. e2e Flavors (Early Stop)

Run the **same** task file as a fast `smoke` flavor and a full `e2e` flavor. Arm the criteria
that define "the interesting thing happened" with `stop_early:` blocks in the task file. The
`smoke` variant stops as soon as they are decided, and `e2e` runs to completion. The field
merge is per key, so the variant sets only `stop_early` (the run-level kill switch) and keeps
the task's `max_tool_calls`.

```yaml
experiment_id: early-stop-ab
description: "Smoke vs. e2e from one file via opt-in early stop"

variants:
  - variant_id: e2e
    run_limits:
      stop_early: false # kill switch: disarm the blocks (the reference flavor)
  - variant_id: smoke
    # no override needed: the task's stop_early: blocks arm the monitor
```

The task file supplies the arming (`stop_early:` blocks on the criteria that gate the
flavor) and a `max_tool_calls` that is large enough for `e2e`. See
[`stop_early`](TASK_DEFINITION_GUIDE.md#stop_early-opt-in-early-stop). This recipe ships as
`experiments/early-stop-ab.yaml`.

Expect the `smoke` variant to use fewer turns, less time and fewer tokens. The verdicts agree
in one direction only. An early-stopped run is gated on the armed subset only (the other
criteria become advisory, and the report marks them). A **fail-stop** keeps the verdict. A
**pass-stop** stops the run when the positives are decided, so a distractor that would fire
on a later tool call is not observed. Thus the authoritative precision and recall come from
the `e2e` (`stop_early: false`) variant.

## Replicates (Statistical Power)

Agents are stochastic. One run per arm is noise, not signal. Set `repeats` to run each
`(task, variant)` pair N times. The report shows the per-[replicate](GLOSSARY.md#replicate) scores, so you see the
variance, not only a point estimate.

```yaml
defaults:
  repeats: 5 # every arm runs 5×
variants:
  - variant_id: bare
  - variant_id: with-skill
    repeats: 10 # this arm overrides to 10×
```

CLI `--repeats N` overrides both. On a simulated dialog task, `simulation.n_trials` wins over
`repeats` when it is more than 1.

## Measuring the Difference

`run.json` holds the experiment statistics when the run has two or more variants: for each
task, the best variant, a tie flag, the score spread and every replicate's weighted score.
With exactly two variants that each scored at least two tasks, it also holds a Welch t-test
p-value, unless a variant's rows include ungraded ones and none is measured. `run.md` renders them in its experiment section, with the win rates and the
aggregate metrics per variant. A Model row names the models of each variant. With two
variants, the Duration, Assistant Turns and Tokens rows also show a Welch p-value. When the
variants ran different models, the Assistant Turns row is labelled "(cross-model)" and shows no
p-value, because a turn count then measures how each model batches its tool calls. The section starts with the experiment's `description` when it
has one. When a variant changes the prompt, a Prompt Configuration list names the override or
the mutations of each variant.

For a skill experiment, add a `skill_triggered` criterion to your task. On a
**dataset-backed** task, it gives suite-level classification metrics that you can gate with
`suite_thresholds`:

```yaml
success_criteria:
  - type: skill_triggered
    description: "uipath-agents activation"
    skill_name: uipath-agents
    expected_skill: "${row.expected_skill}" # "" for rows where it must not fire
    suite_thresholds:
      recall.yes: 0.70 # fired on ≥70% of rows that needed it
      precision.yes: 0.80 # ≤20% false activations
```

The metric keys are `accuracy`, `macro_f1`, `weighted_f1`, `micro_f1`, and per label
`precision.<label>`, `recall.<label>` and `f1.<label>` (the labels are `yes` / `no`). A suite
gate fails the run (non-zero exit) when a listed metric is below its minimum. Each variant
gets its own suite verdict.

## CLI Reference

| Flag | Effect |
| --- | --- |
| `-e, --experiment <path>` | Experiment YAML. |
| `--sample N` | For dataset-backed tasks, use a fixed-seed random sample of N rows. |
| `--repeats N` | Run each `(task, variant)` N times. Overrides the YAML `repeats`. |
| `--driver tempdir\|docker` | Override the sandbox driver for all tasks. |
| `-j, --max-parallel N` | Run up to N tasks at the same time. |
| `-t, --tags` / `--exclude-tags` | Filter the tasks that run. |
| `-D path=value` / `--set` | A layer-5 override of a resolved task-config field, applied to **every** variant, e.g. `-D agent.model=opus -D run_limits.max_tool_calls=30`. Repeatable. Validated against the schema. |
| `--model`, `--driver` | Aliases for `-D` (`--model` is `-D agent.model`, `--driver` is `-D sandbox.driver`). |
| `--type` | The agent type, applied to every variant. |

Layer-5 flags win over the variant config. If you override the thing that you A/B-test (e.g.
`--model` on a model comparison), all arms get the same value. Set the variable in the
variant block, not on the CLI.

## Reading the Report

Each run writes to `runs/<timestamp>/`. The replicates are nested **variant-first**:
`runs/<ts>/<variant_id>/<task_id>/<NN>/`, where `<NN>` is the zero-padded replicate index
(`00`, `01`, …). There is no `<experiment_id>` segment.

The comparison lives at the run root:

- **`run.json`**: the typed rows and the tallies. `tallies.by_variant` has one tally per
  variant, `tallies.by_variant_suite` has one per (variant, suite) with the suite verdict,
  and `tallies.experiment` has the cross-variant statistics.
- **`run.md`**: the rendered report, with an experiment section when the run has two or
  more variants. `run.html` renders the same run for a browser.

Each variant folder has **`variant.md`** and **`variant.html`**: the run report over the rows of
that variant. `coder-eval report <run> --variant <id>` shows it.

The fields are in the [record format](RECORD_FORMAT.md#runjson).

---

**See also:** [TASK_DEFINITION_GUIDE.md](TASK_DEFINITION_GUIDE.md) for the task and criterion
narrative, including [`skill_triggered`](TASK_DEFINITION_GUIDE.md#skill_triggered).

---
description: >-
  The words Coder Eval's docs and records use — replicate, variant,
  trajectory, ATIF, unmeasured, lineage, run directory, harness and
  criterion — each in one to three plain sentences.
---

# Glossary

The words that the docs, the reports and the records use, in plain language.

### criterion

One check in a task's `success_criteria`, for example `file_exists` or `llm_judge`. Each
criterion gives a score from 0.0 to 1.0, passes at its own `pass_threshold`, and has a weight. The
task passes when every gating criterion passes; the weighted score is reported beside the verdict. The [Criteria Reference](CRITERIA.md) lists every type.

### harness

The part of Coder Eval that drives one coding agent: Claude Code, Codex, Antigravity, OpenCode,
Pi, Grok Build, Freehand or Delegate (with the `[uipath]` extra), or `none`, which runs no agent. You choose it with
`agent.type`. The
[Run-Limit Parity](agents/HARNESS_PARITY.md) page shows what each harness honours.

### variant

One configuration of the agent in an experiment, for example "Sonnet" against "Haiku", or "with
the skill" against "without it". A run without an experiment has one variant, `default`. See
[A/B Experiments](AB_EXPERIMENTS.md).

### replicate

One repeat of one task under one variant. `--repeats 3` (or `repeats:` in an experiment) runs
each task three times, and each replicate has its own directory (`00/`, `01/`, `02/`). See
[Replicates](USER_GUIDE.md#replicates).

### run directory

The directory that one `coder-eval run` writes, under `runs/<timestamp>/`. It holds `plan.json`,
`run.json`, the reports, and one directory per variant, task and replicate with the records.
`runs/latest` points to the most recent one. See
[Output Structure](USER_GUIDE.md#output-structure).

### trajectory

What the agent did in one replicate: every message, tool call and tool result, with tokens,
cost and timing. Coder Eval writes it to `trajectory.json`, in [ATIF](#atif). See the
[Record Format](RECORD_FORMAT.md#trajectoryjson).

### ATIF

The Agent Trajectory Interchange Format: an open JSON format for an agent's steps, tool calls and
metrics. `trajectory.json` uses it, and Coder Eval's own fields sit under `extra`.

### Unmeasured

A value that nobody measured. A score is then `{"kind": "unmeasured"}`, and a count or a cost is
`null`. It is never written as `0`, because `0` is a measurement: a harness that reports no cache
tokens is not a run with zero cache tokens.

### lineage

The record of which configuration layer set each field of a resolved task:
the packaged default experiment, the experiment's `defaults:`, the task file, the variant or a
`-D` flag. `coder-eval plan` shows it, and
`plan.json` stores it. See [The 5-Layer Config Merge](AB_EXPERIMENTS.md#the-5-layer-config-merge).

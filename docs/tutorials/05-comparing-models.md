---
description: >-
  A/B-test two Claude models on the same task with Coder Eval's experiment layer
  and read the cross-variant report — a fair, like-for-like coding-agent model
  comparison.
---

# Tutorial 05 — Comparing Two Models

By the end you'll have A/B-tested two Claude models on the same task through the
experiment layer and read the cross-variant comparison report. Agents are
stochastic, so eyeballing two separate runs is noise — the experiment layer runs
both arms under identical conditions and scores them side by side. ~10 minutes.

## Prerequisites

- A working `coder-eval` checkout with an API key configured — see
  [Tutorial 01](01-first-evaluation.md). This tutorial uses the built-in
  `tasks/hello_date.yaml`.

## 1. Define the experiment

An experiment runs the same task once per **variant** and reports the arms side
by side — one config file, no copy-pasted tasks. Create
`experiments/haiku-vs-sonnet.yaml`:

```yaml
experiment_id: haiku-vs-sonnet
description: "Compare Haiku vs Sonnet on the same task"

defaults:
  agent:
    type: claude-code
    permission_mode: bypassPermissions

variants:
  - variant_id: haiku
    agent:
      model: claude-haiku-4-5-20251001
  - variant_id: sonnet
    agent:
      model: claude-sonnet-5
```

A variant declares only what differs — here just `agent.model`. Everything else
merges in from `defaults` and the task itself, so both arms are identical except
for the model. (The repo ships `experiments/model-comparison.yaml` as a
Sonnet-vs-Opus version of the same shape.)

## 2. Run both arms

```bash
uv run coder-eval run tasks/hello_date.yaml -e experiments/haiku-vs-sonnet.yaml
```

Run `uv run coder-eval plan tasks/hello_date.yaml -e experiments/haiku-vs-sonnet.yaml`
first to see the resolved config of each variant, without spending tokens.

## 3. Read the comparison

The run writes the comparison when it finishes. `coder-eval report` shows it again
at any time:

```bash
uv run coder-eval report runs/latest
```

With two or more variants, the report has an experiment section: the aggregate
metrics of each variant, the win rates, and the per-task results and replicates side
by side. Drill down from there:

- `runs/latest/run.json` — the typed rows and the tallies. `tallies.by_variant` has
  one tally per variant, and `tallies.experiment` has the cross-variant statistics.
  See the [record format](../RECORD_FORMAT.md#runjson).
- `runs/latest/<variant_id>/<task_id>/<NN>/` (for example
  `runs/latest/haiku/hello_date_smoke_test/00/`) — the records of one replicate.

## 4. Add statistical power (optional)

Agents are stochastic — one run per arm is noise, not signal. Repeat each arm to
see variance instead of a point estimate:

```bash
uv run coder-eval run tasks/hello_date.yaml -e experiments/haiku-vs-sonnet.yaml --repeats 5
```

(or set `repeats: 5` under `defaults:` in the experiment file). The report then
shows every replicate's score per variant, the spread, and — with exactly two
variants that each scored at least two tasks — a Welch t-test p-value.

## Where to go deeper

- **Variants, prompt mutations, replicates, skill on/off comparisons** →
  [A/B Experiments](../AB_EXPERIMENTS.md)
- **Write the task you're comparing on** → [Tutorial 04](04-writing-a-task.md)
- **Full CLI & config reference** → [User Guide](../USER_GUIDE.md)

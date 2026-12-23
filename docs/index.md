---
title: "Evaluate AI coding agents and their skills — Coder Eval"
description: >-
  Coder Eval is Playwright for coding agents: an open-source, agent-agnostic
  framework to evaluate, benchmark, and A/B-test AI coding agents and their skills
  in a sandbox — declarative YAML tasks, weighted scoring, cost/token telemetry, and
  CI gates for Claude Code, Codex, Antigravity (Gemini), OpenCode, Pi, Grok Build, Freehand, and Delegate.
---

# Evaluate AI coding agents and their skills — Coder Eval

**Coder Eval** (`uv tool install coder-eval` or `pip install coder-eval`) is an open-source,
**agent-agnostic** framework for **evaluating AI coding agents and their skills**. It is for
benchmark authors, CLI builders and skill builders. It runs a real agent — **Claude Code**,
**Codex**, **Antigravity (Gemini)**, **OpenCode**, **Pi**, **Grok Build**, **Freehand** or **Delegate** — against
declarative YAML tasks in a sandbox, and it records what the agent did. To change the
[harness](GLOSSARY.md#harness), change one field
(`agent.type`). When the target harness cannot honor a field, `coder-eval plan` warns, and
`plan --strict` refuses the task, before a token is spent. Every harness records its turns in the same way, so the telemetry
means the same thing on every harness. Coder Eval is **not a fixed leaderboard**: you bring the
tasks and the scoring.

Use Coder Eval when you ask: *"How do I benchmark coding agents on my own domain tasks?"*,
*"Does my skill trigger?"*, *"How do Claude Code, Codex, Gemini and OpenCode compare on the same
suite?"* or *"How do I gate CI on coding-agent quality?"*

<p align="center">
  <strong>Playwright for coding agents</strong> — one declarative test file, any agent
  runtime, a real sandbox, and a pass/fail gate in CI.
</p>

<p align="center">
  <img src="assets/hero.gif" alt="Coder Eval running a sandboxed coding-agent evaluation from a YAML task and browsing the scored result in evalboard" width="100%">
</p>

## What Coder Eval does

- **Declarative YAML tasks** with pinned dependencies and clear success criteria
- **Sandboxed execution** in a temp directory, or in a fresh Docker container per task
- **Weighted, continuous scoring** (0.0–1.0) with fractional credit and thresholds
- **Many [criterion](GLOSSARY.md#criterion) types** — from file checks to code similarity and LLM-graded rubrics
  (see the [criteria reference](CRITERIA.md))
- **Agent-agnostic by design** — Claude Code, Codex, Antigravity (Gemini), OpenCode, Pi, Grok
  Build, Freehand and Delegate today; add your own harness through the [plugin SPI](EXTENDING.md)
- **Experiment layer** — A/B agent configurations (models, tools, prompts) side by side
- **Full telemetry** — every tool call, the token counts and the cost, with live streaming
- **Typed records** — each run writes a plan, per-[replicate](GLOSSARY.md#replicate) records and a run index, with a
  JSON Schema for each (see the [record format](RECORD_FORMAT.md))

## Use cases

- **Benchmark coding agents** — score an agent across a suite of tasks with weighted pass/fail
  thresholds
- **Compare models and configurations** — A/B-test Claude Code vs. Codex vs. Gemini vs.
  OpenCode vs. Pi, model vs. model, tool on vs. tool off, prompt vs. prompt
- **Test whether a skill triggers** — make sure that an agent engages a target skill
  (`skill_triggered`), and score skill-driven suites on the harness your users run
- **Keep skills fresh in CI** — validate skills again on each change or on a schedule, and catch
  silent regressions when models, prompts or the skills change
- **Gate CI on agent quality** — run the suite in GitHub Actions and fail the build on a
  regression
- **Bring your own dataset** — fan one task out over many rows for larger benchmark suites

## Quick start

```bash
# 1. Install the coder-eval CLI on your PATH (in its own environment)
uv tool install coder-eval

# 2. Get the example tasks
git clone https://github.com/UiPath/coder_eval.git
cd coder_eval

# 3. Credentials: a cached `claude login` works; otherwise set ANTHROPIC_API_KEY in .env
cp .env.example .env

# 4. Validate, run, and read your first evaluation
coder-eval plan tasks/hello_date.yaml                                     # no tokens spent
coder-eval run tasks/hello_date.yaml --model claude-haiku-5-5
coder-eval report runs/latest
```

To use Coder Eval as a project dependency instead of a CLI tool, run `uv add coder-eval` or
`pip install coder-eval`. To work on Coder Eval itself, clone the repository, run `make sync`,
and put `uv run` in front of each command.

New to Coder Eval? Start with **[Tutorial 01 — Your First Evaluation](tutorials/01-first-evaluation.md)**.

## Where to go next

<!-- docs-index:start:docs -->
| Guide | What's in it |
| --- | --- |
| [Tutorials](tutorials/README.md) | Step-by-step walkthroughs — start here |
| [User Guide](USER_GUIDE.md) | Full CLI, configuration, output, and environment-variable reference |
| [Task Definition Guide](TASK_DEFINITION_GUIDE.md) | How to write a task file — agent, run limits, sandbox, criteria, scoring, templates |
| [Task Reference](TASK_REFERENCE.md) | Every task and experiment field, generated from the models |
| [Criteria Reference](CRITERIA.md) | Every criterion type and its fields, generated from the models |
| [Glossary](GLOSSARY.md) | The words the docs and the records use, each in plain sentences |
| [Claude Code](agents/CLAUDE_CODE.md) | Configuring and running the default Claude Code agent |
| [Codex](agents/CODEX.md) | Running the OpenAI Codex agent |
| [Antigravity (Gemini)](agents/ANTIGRAVITY.md) | Running the Google Antigravity / Gemini agent |
| [OpenCode](agents/OPENCODE.md) | Running the OpenCode agent on open-weight models |
| [Pi](agents/PI.md) | Running the Pi agent on open-weight models |
| [Grok Build](agents/GROK_BUILD.md) | Running xAI's Grok Build agent on the direct, Bedrock or LiteLLM route |
| [Freehand](agents/FREEHAND.md) | Running the Freehand agent with the Anthropic or the OpenAI provider, on the direct, Bedrock or LiteLLM route |
| [Delegate (UiPath)](agents/DELEGATE.md) | Running UiPath's Delegate agent over its public SDK, with the uipath extra |
| [Run-Limit Parity](agents/HARNESS_PARITY.md) | What each run_limits and agent field means on every harness |
| [A/B Experiments](AB_EXPERIMENTS.md) | Compare models / tools / prompts across the same tasks |
| [Bring Your Own Dataset](DATASETS.md) | Fan a single task out over a dataset |
| [Dialog Mode](DIALOG_MODE.md) | Evaluate agents in multi-turn conversation via a simulated user |
| [Docker Isolation](DOCKER_ISOLATION.md) | The container sandbox driver, custom images, and the grading boundary |
| [CI Gate & GitHub Action](CI_GATE.md) | Run Coder Eval as a CI gate — the GitHub Action, JUnit output, exit codes |
| [Claude Code Plugin](PLUGIN.md) | Install the Claude Code plugin — author, run, and analyze suites from inside the agent |
| [Extending Coder Eval](EXTENDING.md) | Author a custom harness, criterion, workspace step, or model pricing through the plugin SPI |
| [Report Schema](REPORT_SCHEMA.md) | How to read the results: which file holds which fact, and the consumer gotchas |
| [Record Format](RECORD_FORMAT.md) | Field-level reference for plan.json, the replicate records and run.json |
| [How It Compares](comparison.md) | vs. SWE-bench, SkillsBench, Harbor, OpenAI Evals, hand-rolled scripts |
<!-- docs-index:end:docs -->

For contributors: the design decisions are recorded one per file in
[`docs/adr/`](https://github.com/UiPath/coder_eval/tree/main/docs/adr), the decision log.

## How Coder Eval compares

- **vs. SWE-bench and fixed benchmarks** — SWE-bench is a fixed dataset. Coder Eval is a
  *framework*: you write your own tasks in YAML, so you evaluate the skills and workflows that
  you care about. You can also wrap a fixed dataset with
  [Bring Your Own Dataset](DATASETS.md).
- **vs. other agent-eval frameworks (for example Harbor) and LLM-eval tools (OpenAI Evals)** —
  OpenAI Evals grades model text. Harbor targets large-scale agent evaluation and RL
  optimization. Coder Eval is made for coding-agent and skill suites: weighted 0.0–1.0
  file and command scoring, a `skill_triggered` activation check, and an experiment layer for
  A/B tests.
- **vs. hand-rolled scripts** — reproducible sandboxes, weighted criteria, cost and token
  telemetry, A/B experiments, and CI-ready pass/fail gates are included.

See the full [comparison](comparison.md) for details.

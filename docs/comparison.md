---
title: "Coder Eval vs. SWE-bench, SkillsBench, Harbor & OpenAI Evals: how it compares"
description: >-
  How Coder Eval compares to SWE-bench, SkillsBench, Harbor and OpenAI Evals for
  evaluating AI coding agents and their skills, and when to choose each.
  Grounded in each project's own docs.
---

# How Coder Eval compares

**Coder Eval** is an agent-agnostic framework that evaluates AI coding agents and their
skills. It runs a real agent in a sandbox against declarative YAML tasks: Claude Code, OpenAI
Codex, Antigravity (Gemini), OpenCode, Pi, Grok Build, Freehand or Delegate, one `agent.type` field apart. It scores the files
and commands that the agent produced on a weighted 0.0–1.0 scale. It records token and cost
telemetry per generation, and it has an A/B experiment layer, skill-activation checks and CI
pass/fail gates.

The tools below overlap with parts of that scope. This page describes what each one is
designed for and when to choose it. Every claim about another project comes from that
project's own documentation; see [Sources](#sources).

## At a glance

| | Coder Eval | SWE-bench | SkillsBench | Harbor | OpenAI Evals | Hand-rolled |
| --- | --- | --- | --- | --- | --- | --- |
| **What it grades** | Files and commands the agent produced | Whether a patch passes the repo's tests | Skill value on a fixed task set | Agent task success in sandboxes | Model text output | Whatever you wire up |
| **Task source** | Your own (YAML) | Fixed benchmark (and a collection script) | Fixed (87 tasks, 8 domains) | Your own (framework) and Terminal-Bench 2.0 | Your own (YAML/JSON) and a registry | Manual |
| **Runs a real agent with tools** | ✅ Claude Code, Codex, Antigravity (Gemini), OpenCode, Pi, Grok Build, Freehand, Delegate | Runs your patch or scaffold | ✅ several harnesses | ✅ Claude Code, OpenHands, Codex | ❌ grades model output | ❌ |
| **Sandboxed and reproducible** | ✅ tempdir or Docker | ✅ Docker | ✅ deterministic verifiers | ✅ Docker and cloud (Daytona, Modal) | not applicable (grades text) | ❌ |
| **Scoring** | Weighted 0.0–1.0 and thresholds | Pass/fail (tests) | Pass/fail (verifiers) | Task-level | Match or model-graded | ❌ |
| **A/B experiments (model, tool, prompt)** | ✅ built in | ❌ | Skills on/off only | unknown | Compare model versions | ❌ |
| **Token and cost telemetry** | ✅ per generation | ❌ | ❌ | unknown | limited | ❌ |
| **Skill-activation testing** | ✅ `skill_triggered` | ❌ | Measures effect, not trigger | ❌ | ❌ | ❌ |
| **CI pass/fail gate** | ✅ GitHub Action and JUnit | ❌ | ❌ | ❌ | ❌ | ❌ |
| **Primary interface** | CLI and YAML | Python harness and HF dataset | Research benchmark | Python CLI | Python and YAML/JSON | Your choice |

## vs. SWE-bench and fixed benchmarks

[SWE-bench](https://www.swebench.com/) is a fixed benchmark of real GitHub issues. A model
generates a patch, and the repository's tests grade it in Docker. SWE-bench Verified is a
human-validated subset of 500 problems, and there are more variants (Lite, Multimodal,
Multilingual). It includes a procedure that builds tasks from other repositories, but its
primary use is a shared leaderboard on a canonical dataset.

Coder Eval is a framework in which you write your own tasks in YAML. It gives a continuous
0.0–1.0 score and cost telemetry, not a single pass/fail. You can wrap a fixed dataset as tasks
with [Bring Your Own Dataset](DATASETS.md).

**Choose SWE-bench** for a standard model leaderboard on patch-and-test tasks. **Choose Coder
Eval** to evaluate your own tasks, agents and skills, and to gate CI on them.

## vs. SkillsBench and skill benchmarks

[SkillsBench](https://arxiv.org/abs/2602.12670) is a fixed research benchmark for agent skills:
87 tasks across 8 domains, each with curated skills and deterministic verifiers. It compares
agents with and without the curated skills across 18 model-harness configurations, and it
reports a change in average pass rate from 33.9% to 50.5%. It measures whether skills improve
performance on that task set.

Coder Eval answers a related but different question about a specific set of skills:

- **Activation vs. effectiveness.** The `skill_triggered` criterion checks whether the agent
  engaged the skill: a `Skill` tool call on Claude Code, or a read of the skill's files on an
  agent without that tool. SkillsBench measures the effect on task success. The two signals are
  different: a skill that does not activate cannot contribute.
- **Reusable in CI.** You can build a skill-on/off comparison with the
  [experiment layer](AB_EXPERIMENTS.md), gate each change on it, and schedule it to find
  regressions over time.

**Choose SkillsBench** for a standard measure of skill value across domains. **Choose Coder
Eval** to author, activation-test and regression-check your own skills.

## vs. Harbor

[Harbor](https://www.harborframework.com/) is a Python framework from the Terminal-Bench team
that evaluates and optimizes agents and language models. It runs agents (Claude Code,
OpenHands, Codex CLI) in sandboxes on Docker and cloud providers (Daytona, Modal, LangSmith).
It is the official harness for Terminal-Bench 2.0, it can run across many environments in
parallel, and it can generate rollouts for RL optimization. Its emphasis is scale and
optimization.

Coder Eval focuses on scoring and workflow for coding-agent and skill suites:

- 14 built-in criterion types (file, regex and JSON checks, `run_command`, reference
  comparison, trajectory checks, and LLM and agent judges), plus `uipath_eval` behind the
  `[uipath]` extra. Each has a weight and a pass threshold on a 0.0–1.0 scale. See the
  [criteria reference](CRITERIA.md).
- An [experiment layer](AB_EXPERIMENTS.md) for model, tool and prompt A/B tests,
  `skill_triggered` activation checks, token and cost telemetry, and CI pass/fail gates.

The two work together. `coder-eval export --format harbor` writes a task as a Harbor task
directory, and `coder-eval harbor reward` writes Harbor's reward file from a graded run.

**Choose Harbor** for large-scale agent evaluation and RL-optimization rollouts, particularly
around Terminal-Bench. **Choose Coder Eval** for weighted, skill-aware task suites gated in CI.

## vs. OpenAI Evals

[OpenAI Evals](https://github.com/openai/evals) is a framework and registry that evaluates model
output. Data is in JSON and parameters are in YAML, and grading uses exact or pattern match or
model-graded templates. It evaluates model output, and it does not run an autonomous coding
agent with tools in a sandbox. It restricts contributions of custom-code evals: model-graded
YAML evals are the accepted path.

Coder Eval runs the full agent and scores the files and commands that it produced, with token
and cost telemetry and skill-activation checks.

**Choose OpenAI Evals** to grade model output and compare model versions. **Choose Coder Eval**
to evaluate agent behaviour: the tools it calls, the files it writes, the commands it runs and
the skills it triggers.

## vs. hand-rolled scripts

A `claude -p` loop is quick to start. A durable harness needs sandboxing, weighted criteria,
retries, token and cost accounting, A/B configuration, reports and CI output. Coder Eval gives
you these parts, so you can work on tasks and criteria instead of harness infrastructure.

## When to choose Coder Eval

- To benchmark coding agents on your own domain tasks instead of a fixed leaderboard.
- To evaluate how well agents use a CLI or a skill (Claude Code skills included).
- To A/B-test agents, models, tools or prompts on the same tasks: Claude Code vs. Codex vs.
  Antigravity (Gemini) vs. OpenCode vs. Pi.
- To find skill regressions when a model or a prompt changes.
- To gate CI on coding-agent quality.
- To produce reproducible, sandboxed runs, scored per file and per command.

## Next steps

- [Tutorial 01: Your First Evaluation](tutorials/01-first-evaluation.md)
- [Tutorial 02: Running Coder Eval in CI](tutorials/02-ci-pipeline.md)
- [A/B Experiments](AB_EXPERIMENTS.md)
- [Bring Your Own Dataset](DATASETS.md)

## Sources

Claims about other projects come from their own documentation:

- SWE-bench: [swebench.com](https://www.swebench.com/) and the
  [SWE-bench repository](https://github.com/SWE-bench/SWE-bench) (real GitHub issues,
  Docker-reproducible test-based evaluation, Verified = 500 problems).
- SkillsBench: [*Benchmarking How Well Agent Skills Work Across Diverse Tasks*](https://arxiv.org/abs/2602.12670)
  (87 tasks in 8 domains, deterministic verifiers, 18 model-harness configurations, pass rate
  from 33.9% to 50.5%).
- Harbor: [harborframework.com](https://www.harborframework.com/) and the
  [harbor-framework/harbor repository](https://github.com/harbor-framework/harbor) (a Python
  framework from the Terminal-Bench creators; Docker and multi-cloud sandboxes; the official
  Terminal-Bench 2.0 harness; parallel across thousands of environments; RL-optimization
  rollouts).
- OpenAI Evals: [openai/evals](https://github.com/openai/evals) (framework and registry; JSON
  data and YAML parameters; match and model-graded evals).

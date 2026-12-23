# Evaluation Run Report

**Run ID**: `live-opencode2`
**Date**: 2026-02-25 08:44:52
**Duration**: 24.49s
**Model**: `openrouter/deepseek/deepseek-v4-pro`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 0
- **Errors**: 1
- **Pass Rate**: 0.0% (0/1)
- **Error Share**: 100.0% of tasks never produced a gradeable attempt and count as misses
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 24.5s
- **Crashed Partials**: 3 (0 recovered, 3 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| opencode_smoke_test | ERROR | 0.000 | 24.5s | openrouter/deepseek/deepseek-v4-pro | smoke, basic, pure-python, opencode |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency |
|---------|---------------|-------|------------|------------------|
| opencode_smoke_test | 24.5s | 3 | 0 | 1.6s |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: openrouter/deepseek/deepseek-v4-pro

## Environment

- **git_commit**: da1229da
- **skills_git_commit**: 8594a09f6
- **cli_version**: 1.201.0
- **tool_plugins**: {}
- **coder_eval**: 0.12.0
- **claude_code_cli**: 2.1.269 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
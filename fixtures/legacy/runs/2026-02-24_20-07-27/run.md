# Evaluation Run Report

**Run ID**: `2026-02-24_20-07-27`
**Date**: 2026-02-24 20:07:27
**Duration**: 91.19s
**Model**: `openrouter/anthropic/claude-haiku-4.5`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 1
- **Errors**: 0
- **Pass Rate**: 0.0% (0/1)
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 91.2s
- **Crashed Partials**: 1 (0 recovered, 1 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model |
|---------|--------|-------------------|---------|-------|
| timing-pi-smoke | TIMEOUT | 0.000 | 91.2s | openrouter/anthropic/claude-haiku-4.5 |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency |
|---------|---------------|-------|------------|------------------|
| timing-pi-smoke | 91.2s | 1 | 0 | 90.0s |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: openrouter/anthropic/claude-haiku-4.5

## Environment

- **git_commit**: 48426ae3
- **skills_git_commit**: 8594a09f6
- **cli_version**: 1.201.0
- **tool_plugins**: {}
- **coder_eval**: 0.12.0
- **claude_code_cli**: 2.1.269 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
# Evaluation Run Report

**Run ID**: `2026-02-24_21-23-06`
**Date**: 2026-02-24 21:23:06
**Duration**: 122.50s
**Model**: `claude-sonnet-4-6`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 1
- **Errors**: 0
- **Pass Rate**: 0.0% (0/1)
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 122.5s
- **Total Assistant Turns**: 1
- **Crashed Partials**: 3 (0 recovered, 3 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model |
|---------|--------|-------------------|---------|-------|
| gemini-smoke | TIMEOUT | 0.000 | 122.5s | claude-sonnet-4-6 |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency |
|---------|---------------|-------|------------|------------------|
| gemini-smoke | 122.5s | 3 | 1 | 34.2s |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-sonnet-4-6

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
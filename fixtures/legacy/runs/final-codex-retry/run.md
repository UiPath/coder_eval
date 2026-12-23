# Evaluation Run Report

**Run ID**: `final-codex-retry`
**Date**: 2026-02-25 15:36:20
**Duration**: 13.38s
**Model**: `claude-sonnet-4-6`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 1
- **Errors**: 0
- **Pass Rate**: 0.0% (0/1)
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 13.4s
- **Total Assistant Turns**: 1

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| live_parallel_codex | FAILURE | 0.000 | 13.4s | claude-sonnet-4-6 | live-timing |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| live_parallel_codex | 13.4s | 1 | 1 | 11.7s | — | — | — | — |

## Agent Settings

- **Permission Mode**: bypassPermissions
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-sonnet-4-6

## Environment

- **git_commit**: 92026999
- **skills_git_commit**: 8594a09f6
- **cli_version**: 1.201.0
- **tool_plugins**: {}
- **coder_eval**: 0.12.0
- **claude_code_cli**: 2.1.270 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
# Evaluation Run Report

**Run ID**: `timing-pi-orph`
**Date**: 2026-02-26 08:22:21
**Duration**: 26.21s
**Model**: `openrouter/anthropic/claude-haiku-4.5`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 0
- **Errors**: 1
- **Pass Rate**: 0.0% (0/1)
- **Error Share**: 100.0% of tasks never produced a gradeable attempt and count as misses
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 26.2s
- **Total Assistant Turns**: 1
- **Crashed Partials**: 1 (0 recovered, 1 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-orphan-sleep | ERROR | 0.000 | 26.2s | openrouter/anthropic/claude-haiku-4.5 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-orphan-sleep | 26.2s | 1 | 1 | 25.0s | — | — | — | — |


## Command Telemetry

**Total Commands**: 1
**Success Rate**: 0/1 (0.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 1 | 100.0% |

## Agent Settings

- **Permission Mode**: bypassPermissions
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: openrouter/anthropic/claude-haiku-4.5

## Environment

- **git_commit**: 130ff534
- **skills_git_commit**: 8594a09f6
- **cli_version**: 1.201.0
- **tool_plugins**: {}
- **coder_eval**: 0.12.0
- **claude_code_cli**: 2.1.270 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
# Evaluation Run Report

**Run ID**: `timing-cc-orph2`
**Date**: 2026-02-26 08:23:13
**Duration**: 26.19s
**Model**: `claude-haiku-4-5-20251001`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 0
- **Errors**: 1
- **Pass Rate**: 0.0% (0/1)
- **Error Share**: 100.0% of tasks never produced a gradeable attempt and count as misses
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 26.2s
- **Total Assistant Turns**: 2
- **Crashed Partials**: 1 (0 recovered, 1 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-orphan-sleep | ERROR | 0.000 | 26.2s | claude-haiku-4-5-20251001 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-orphan-sleep | 26.2s | 1 | 2 | 25.0s | 1.82s | 1.78s | — | 21.43s |


## Token Usage

**Total Tokens**: 38,893 (input: 9, output: 204)
**Cache Tokens**: write: 2,754, read: 35,926
**Total Cost**: $0.0081
**Avg Tokens/Task**: 38,893

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-orphan-sleep | 9 | 204 | 2,754 | 35,926 | 38,893 | $0.0081 |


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
- **Model**: claude-haiku-4-5-20251001
- **Max Turns**: 2
- **Plugins**: (none)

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
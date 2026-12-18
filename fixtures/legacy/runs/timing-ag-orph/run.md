# Evaluation Run Report

**Run ID**: `timing-ag-orph`
**Date**: 2026-02-26 08:21:52
**Duration**: 26.71s
**Model**: `gemini-3.5-flash`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 0
- **Errors**: 1
- **Pass Rate**: 0.0% (0/1)
- **Error Share**: 100.0% of tasks never produced a gradeable attempt and count as misses
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 26.7s
- **Total Assistant Turns**: 2
- **Crashed Partials**: 1 (0 recovered, 1 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-orphan-sleep | ERROR | 0.000 | 26.7s | gemini-3.5-flash | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-orphan-sleep | 26.7s | 1 | 2 | 25.0s | 2.18s | 3.47s | 19.36s | 0ms |


## Token Usage

**Total Tokens**: 29,708 (input: 7,797, output: 1,259)
**Cache Tokens**: write: 0, read: 20,652
**Total Cost**: $0.0261
**Avg Tokens/Task**: 29,708

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-orphan-sleep | 7,797 | 1,259 | 0 | 20,652 | 29,708 | $0.0261 |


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
- **Model**: gemini-3.5-flash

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
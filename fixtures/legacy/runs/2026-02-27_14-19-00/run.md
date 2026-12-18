# Evaluation Run Report

**Run ID**: `2026-02-27_14-19-00`
**Date**: 2026-02-27 14:19:00
**Duration**: 23.38s
**Model**: `claude-haiku-4-5-20251001`

## Summary

- **Total Tasks**: 3
- **Succeeded**: 0
- **Failed**: 3 (incl. 1 token budget, 0 cost budget exceeded)
- **Errors**: 0
- **Pass Rate**: 0.0% (0/3)
- **Avg Reliability Score**: 0.167
- **Avg Generation Latency**: 7.8s
- **Total Assistant Turns**: 10

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| smoke_task_timeout | TOOL_CALLS_EXHAUSTED | 0.000 | 10.0s | claude-haiku-4-5-20251001 | smoke-fail |
| smoke_negative_path | FAILURE | 0.500 | 8.1s | claude-haiku-4-5-20251001 | smoke, smoke-fail |
| smoke_budget_exceeded | TOKEN_BUDGET_EXCEEDED | 0.000 | 5.2s | claude-haiku-4-5-20251001 | smoke-fail |

## Run-time Notes

> **WARNING:** [smoke_task_timeout] tool-call cap reached


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| smoke_task_timeout | 10.0s | 1 | 4 | 8.6s | 2.61s | 5.66s | 345ms | 0ms |
| smoke_negative_path | 8.1s | 1 | 4 | 7.4s | 2.55s | 4.08s | 9ms | 799ms |
| smoke_budget_exceeded | 5.2s | 1 | 2 | 4.5s | 3.20s | 742ms | — | 535ms |


## Token Usage

**Total Tokens**: 254,931 (input: 1,235, output: 804)
**Cache Tokens**: write: 14,296, read: 238,596
**Total Cost**: $0.0534
**Avg Tokens/Task**: 84,977

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| smoke_task_timeout | 17 | 419 | 5,731 | 93,326 | 99,493 | $0.0186 |
| smoke_negative_path | 630 | 287 | 5,835 | 110,573 | 117,325 | $0.0248 |
| smoke_budget_exceeded | 588 | 98 | 2,730 | 34,697 | 38,113 | $0.0100 |


## Command Telemetry

**Total Commands**: 3
**Success Rate**: 2/3 (66.7%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 2 | 66.7% |
| Write | 1 | 33.3% |

### Performance

- **Average Command Time**: 118.1ms
- **Total Command Time**: 0.35s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 341ms | {'command': 'sleep 300', 'description': 'Wait for ... |
| Write | 9ms | {'file_path': '/private/var/folders/3l/fabricatedt... |
| Bash | 4ms | {'command': 'sleep 300', 'description': 'Wait for ... |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash
- **Model**: claude-haiku-4-5-20251001
- **Plugins**: (none)

## Environment

- **git_commit**: 4c7f9345
- **skills_git_commit**: 4070fa003
- **cli_version**: 1.201.0
- **tool_plugins**: {'maestro-tool': '1.201.0', 'orchestrator-tool': '1.201.0'}
- **coder_eval**: 0.12.1
- **claude_code_cli**: 2.1.273 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
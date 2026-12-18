# Evaluation Run Report

**Run ID**: `2026-02-27_20-19-03`
**Date**: 2026-02-27 20:19:03
**Duration**: 23.47s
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
| smoke_negative_path | FAILURE | 0.500 | 8.1s | claude-haiku-4-5-20251001 | smoke, smoke-fail |
| smoke_budget_exceeded | TOKEN_BUDGET_EXCEEDED | 0.000 | 3.8s | claude-haiku-4-5-20251001 | smoke-fail |
| smoke_task_timeout | FAILURE | 0.000 | 11.5s | claude-haiku-4-5-20251001 | smoke-fail |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| smoke_negative_path | 8.1s | 1 | 4 | 6.8s | 2.33s | 3.89s | 27ms | 569ms |
| smoke_budget_exceeded | 3.8s | 1 | 2 | 3.0s | 1.97s | 633ms | — | 404ms |
| smoke_task_timeout | 11.5s | 1 | 4 | 10.7s | 1.67s | 8.47s | 11ms | 549ms |


## Token Usage

**Total Tokens**: 255,987 (input: 1,818, output: 1,171)
**Cache Tokens**: write: 14,402, read: 238,596
**Total Cost**: $0.0603
**Avg Tokens/Task**: 85,329

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| smoke_negative_path | 628 | 321 | 5,843 | 93,326 | 100,118 | $0.0233 |
| smoke_budget_exceeded | 586 | 76 | 2,722 | 34,697 | 38,081 | $0.0099 |
| smoke_task_timeout | 604 | 774 | 5,837 | 110,573 | 117,788 | $0.0272 |


## Command Telemetry

**Total Commands**: 2
**Success Rate**: 1/2 (50.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Write | 1 | 50.0% |
| Bash | 1 | 50.0% |

### Performance

- **Average Command Time**: 19.3ms
- **Total Command Time**: 0.04s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Write | 27ms | {'file_path': '/private/var/folders/3l/fabricatedt... |
| Bash | 11ms | {'command': 'sleep 300', 'description': 'Sleep for... |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Write
- **Model**: claude-haiku-4-5-20251001
- **Plugins**: (none)

## Environment

- **git_commit**: 726a961b
- **skills_git_commit**: 4070fa003
- **cli_version**: 1.201.0
- **tool_plugins**: {'maestro-tool': '1.201.0', 'orchestrator-tool': '1.201.0'}
- **coder_eval**: 0.12.1
- **claude_code_cli**: 2.1.274 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5
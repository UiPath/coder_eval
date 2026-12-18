# Evaluation Run Report

**Run ID**: `timing-pi-conc`
**Date**: 2026-02-26 08:19:21
**Duration**: 9.06s
**Model**: `openrouter/anthropic/claude-haiku-4.5`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 9.1s
- **Total Assistant Turns**: 2

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-concurrent-sleep | SUCCESS | 1.000 | 9.1s | openrouter/anthropic/claude-haiku-4.5 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-concurrent-sleep | 9.1s | 1 | 2 | 7.9s | 221ms | 4.62s | 3.04s | 11ms |


## Token Usage

**Total Tokens**: 17,824 (input: 23, output: 492)
**Cache Tokens**: write: 8,830, read: 8,479
**Total Cost**: $0.0135
**Avg Tokens/Task**: 17,824

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-concurrent-sleep | 23 | 492 | 8,830 | 8,479 | 17,824 | $0.0135 |


## Command Telemetry

**Total Commands**: 3
**Success Rate**: 3/3 (100.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 3 | 100.0% |

### Performance

- **Average Command Time**: 3036.6ms
- **Total Command Time**: 9.11s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 3040ms | {'command': 'sleep 3 && echo three > three.txt'} |
| Bash | 3036ms | {'command': 'sleep 3 && echo two > two.txt'} |
| Bash | 3033ms | {'command': 'sleep 3 && echo one > one.txt'} |

**Most Common Pattern**: `Bash → Bash → Bash`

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
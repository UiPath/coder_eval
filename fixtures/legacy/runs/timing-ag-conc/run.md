# Evaluation Run Report

**Run ID**: `timing-ag-conc`
**Date**: 2026-02-26 08:19:42
**Duration**: 21.20s
**Model**: `gemini-3.5-flash`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 21.2s
- **Total Assistant Turns**: 2

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-concurrent-sleep | SUCCESS | 1.000 | 21.2s | gemini-3.5-flash | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-concurrent-sleep | 21.2s | 1 | 2 | 19.5s | 2.21s | 8.18s | 9.13s | 5ms |


## Token Usage

**Total Tokens**: 30,835 (input: 16,563, output: 1,641)
**Cache Tokens**: write: 0, read: 12,631
**Total Cost**: $0.0415
**Avg Tokens/Task**: 30,835

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-concurrent-sleep | 16,563 | 1,641 | 0 | 12,631 | 30,835 | $0.0415 |


## Command Telemetry

**Total Commands**: 3
**Success Rate**: 3/3 (100.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 3 | 100.0% |

### Performance

- **Average Command Time**: 5893.0ms
- **Total Command Time**: 17.68s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 8821ms | {'command': 'sleep 3 && echo three > three.txt', '... |
| Bash | 5818ms | {'command': 'sleep 3 && echo two > two.txt', 'work... |
| Bash | 3040ms | {'command': 'sleep 3 && echo one > one.txt', 'work... |

**Most Common Pattern**: `Bash → Bash → Bash`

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
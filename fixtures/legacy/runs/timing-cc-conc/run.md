# Evaluation Run Report

**Run ID**: `timing-cc-conc`
**Date**: 2026-02-26 08:18:39
**Duration**: 22.98s
**Model**: `claude-haiku-4-5-20251001`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 23.0s
- **Total Assistant Turns**: 14

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-concurrent-sleep | SUCCESS | 1.000 | 23.0s | claude-haiku-4-5-20251001 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-concurrent-sleep | 23.0s | 1 | 14 | 21.8s | 2.51s | 18.74s | 200ms | 368ms |


## Token Usage

**Total Tokens**: 480,845 (input: 725, output: 1,602)
**Cache Tokens**: write: 114,832, read: 363,686
**Total Cost**: $0.2748
**Avg Tokens/Task**: 480,845

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-concurrent-sleep | 725 | 1,602 | 114,832 | 363,686 | 480,845 | $0.2748 |


## Command Telemetry

**Total Commands**: 3
**Success Rate**: 3/3 (100.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 3 | 100.0% |

### Performance

- **Average Command Time**: 68.1ms
- **Total Command Time**: 0.20s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 191ms | {'command': 'sleep 3 && echo one > one.txt', 'run_... |
| Bash | 7ms | {'command': 'sleep 3 && echo two > two.txt', 'run_... |
| Bash | 6ms | {'command': 'sleep 3 && echo three > three.txt', '... |

**Most Common Pattern**: `Bash → Bash → Bash`

## Agent Settings

- **Permission Mode**: bypassPermissions
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-haiku-4-5-20251001
- **Max Turns**: 6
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
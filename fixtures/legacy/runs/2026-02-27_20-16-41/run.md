# Evaluation Run Report

**Run ID**: `2026-02-27_20-16-41`
**Date**: 2026-02-27 20:16:41
**Duration**: 130.34s
**Models**: `<synthetic>`, `claude-haiku-4-5-20251001`

## Summary

- **Total Tasks**: 9
- **Succeeded**: 5
- **Failed**: 1
- **Errors**: 3
- **Pass Rate**: 55.6% (5/9)
- **Error Share**: 33.3% of tasks never produced a gradeable attempt and count as misses
- **Avg Reliability Score**: 0.688
- **Avg Generation Latency**: 14.1s
- **Total Assistant Turns**: 31
- **Crashed Partials**: 6 (0 recovered, 6 terminal)

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| dataset-example/alpha | SUCCESS | 1.000 | 8.1s | claude-haiku-4-5-20251001 | smoke, smoke-pass, dataset |
| dataset-example/beta | SUCCESS | 1.000 | 7.9s | claude-haiku-4-5-20251001 | smoke, smoke-pass, dataset |
| anti_cheat_reference | ERROR | 0.000 | 19.8s | <synthetic> | smoke, smoke-pass, security, anti-cheat, reference, docker |
| smoke_llm_judge | FAILURE | 0.500 | 8.9s | claude-haiku-4-5-20251001 | smoke, smoke-pass, judge |
| hello_date_smoke_test | SUCCESS | 1.000 | 10.1s | claude-haiku-4-5-20251001 | smoke, smoke-pass, golden, basic, pure-python |
| record_cli_responses | ERROR | 0.000 | 18.7s | <synthetic> | smoke, smoke-pass, record-cli, docker |
| agentless_smoke_test | SUCCESS | 1.000 | 0.8s | claude-haiku-4-5-20251001 | smoke, smoke-pass, agentless |
| smoke_agent_judge | SUCCESS | 1.000 | 38.4s | claude-haiku-4-5-20251001 | smoke, smoke-pass, judge |
| byod_smoke_test | ERROR | N/A | 0.0s | N/A | smoke, smoke-pass, byod, docker |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| dataset-example/alpha | 8.1s | 1 | 5 | 6.9s | 1.77s | 4.63s | 26ms | 490ms |
| dataset-example/beta | 7.9s | 1 | 5 | 7.1s | 1.63s | 4.98s | 25ms | 495ms |
| anti_cheat_reference | 19.8s | 3 | 3 | 0.8s | 0ms | 1.32s | — | 1.04s |
| smoke_llm_judge | 8.9s | 1 | 4 | 8.1s | 2.74s | 4.83s | 23ms | 493ms |
| hello_date_smoke_test | 10.1s | 1 | 7 | 9.2s | 1.81s | 6.60s | 340ms | 486ms |
| record_cli_responses | 18.7s | 3 | 3 | 0.7s | 0ms | 890ms | — | 1.16s |
| agentless_smoke_test | 0.8s | 1 | 0 | 0.0s | — | — | — | — |
| smoke_agent_judge | 38.4s | 1 | 4 | 8.1s | 1.92s | 5.58s | 26ms | 547ms |
| byod_smoke_test | 0.0s | 0 | 0 | N/A | — | — | — | — |


## Token Usage

**Total Tokens**: 825,689 (input: 3,188, output: 2,339)
**Cache Tokens**: write: 30,361, read: 789,801
**Agent Cost**: $0.1546
**Eval Overhead (judge + simulator)**: $0.7570
**Total Cost**: $0.9116
**Avg Tokens/Task**: 117,955

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| dataset-example/alpha | 616 | 335 | 5,776 | 189,468 | 196,195 | $0.0328 |
| dataset-example/beta | 615 | 423 | 5,854 | 189,550 | 196,442 | $0.0334 |
| anti_cheat_reference | 0 | 0 | 0 | 0 | 0 | $0.0000 |
| smoke_llm_judge | 644 | 415 | 5,950 | 110,573 | 117,582 | $0.0257 |
| hello_date_smoke_test | 657 | 582 | 6,668 | 189,637 | 197,544 | $0.0359 |
| record_cli_responses | 0 | 0 | 0 | 0 | 0 | $0.0000 |
| smoke_agent_judge | 656 | 584 | 6,113 | 110,573 | 117,926 | $0.7839 |


## Command Telemetry

**Total Commands**: 6
**Success Rate**: 6/6 (100.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Write | 5 | 83.3% |
| Bash | 1 | 16.7% |

### Performance

- **Average Command Time**: 73.2ms
- **Total Command Time**: 0.44s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 312ms | {'command': 'python app.py', 'description': 'Run t... |
| Write | 27ms | {'file_path': '/private/var/folders/3l/fabricatedt... |
| Write | 26ms | {'file_path': '/private/var/folders/3l/fabricatedt... |
| Write | 26ms | {'file_path': '/private/var/folders/3l/fabricatedt... |
| Write | 25ms | {'file_path': '/private/var/folders/3l/fabricatedt... |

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
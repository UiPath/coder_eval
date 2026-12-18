# Variant Report: default

**Experiment**: default
**Description**: Default experiment - provides baseline agent configuration

## Summary

- **Tasks Run**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Average Score**: 1.000
- **Average Duration**: 2.5s
- **Total Tokens**: N/A

## Task Details

| Task | Score | Status | Avg Duration |
|------|-------|--------|--------------|
| agentless_smoke_test | 1.000 | SUCCESS | 2.5s |


## Generation Metrics

| Task ID | Total Latency (end-to-end) | Agent Wall | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|----------------------------|------------|-------|------------|------------------|---------|------------|-----------|----------|
| agentless_smoke_test | 2.5s | N/A | 1 | 0 | 0.0s | — | — | — | — |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-sonnet-4-6

## Environment

- **git_commit**: f36a571c
- **skills_git_commit**: unknown
- **cli_version**: unknown
- **tool_plugins**: {}
- **coder_eval**: 0.12.20
- **claude_code_cli**: Not Found
- **uv**: Not Found
- **anthropic**: 1.17.0
- **openai**: Not Installed
- **pydantic**: 2.14.4
- **api_routing**: anthropic_direct
- **eval_routing**: anthropic_direct
- **simulator_routing**: anthropic_direct
- **judge_transport**: anthropic
- **system_prompt_semantics**: unknown
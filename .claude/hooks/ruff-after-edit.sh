#!/usr/bin/env bash
# PostToolUse on Edit|Write: sorts the imports of the edited Python file, formats it and hands
# the remaining ruff findings to the agent (exit 2). F401 waits for the commit gate: an import
# often lands one edit before its first use.
set -uo pipefail

file="$(jq -r '.tool_input.file_path // empty')"
project="$(cd "${CLAUDE_PROJECT_DIR:?}" && pwd -P)"
ruff="$project/.venv/bin/ruff"

case "$file" in
  *.py | *.pyi) ;;
  *) exit 0 ;;
esac
[[ -f "$file" && -x "$ruff" ]] || exit 0
file="$(cd "$(dirname "$file")" && pwd -P)/$(basename "$file")"
[[ "$file" == "$project"/* ]] || exit 0

"$ruff" check --quiet --fix --select I "$file" >/dev/null 2>&1
"$ruff" format --quiet "$file"
if ! findings="$("$ruff" check --quiet --extend-ignore F401 "$file" 2>&1)"; then
  echo "ruff found problems in $file:" >&2
  echo "$findings" >&2
  exit 2
fi

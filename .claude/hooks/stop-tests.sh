#!/usr/bin/env bash
# Claude Code Stop hook: run the test suite when Python-related files changed.
#  - skips when no *.py, requirements*.txt or pyproject.toml changed
#  - pytest exit 1 (failures) or 2 (collection errors/interrupted) blocks the stop
#    with the tail of the output; any other exit code only reports
#  - a repeated stop (stop_hook_active) always passes
# Works from Git Bash on Windows, using the repo's .venv-win environment.

input=$(cat)
if printf '%s' "$input" | grep -Eq '"stop_hook_active"[[:space:]]*:[[:space:]]*true'; then
  exit 0
fi

root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" || exit 0

report() { # message only, never blocks
  printf '{"systemMessage":"%s"}\n' "$1"
  exit 0
}

# Changed files: working tree (incl. untracked) plus commits ahead of main.
changed=$(git status --porcelain --untracked-files=all | sed -E 's/^.{3}//; s/.* -> //')
base=$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null)
if [ -n "$base" ]; then
  changed="$changed
$(git diff --name-only "$base" HEAD)"
fi
if ! printf '%s\n' "$changed" | grep -Eq '(\.py|(^|/)requirements[^/]*\.txt|(^|/)pyproject\.toml)"?$'; then
  exit 0
fi

# Test environment: .venv-win in this checkout, or in the main checkout when
# running from a git worktree.
python=""
main_root=$(cd "$(git rev-parse --git-common-dir)/.." 2>/dev/null && pwd)
for dir in "$root" "$main_root"; do
  if [ -x "$dir/.venv-win/Scripts/python.exe" ]; then
    python="$dir/.venv-win/Scripts/python.exe"
    break
  fi
done
[ -n "$python" ] || report "Stop hook: .venv-win not found, tests were not run."

output=$("$python" -m pytest tests/ -q 2>&1)
code=$?

case $code in
  0) exit 0 ;;
  1|2)
    tail_out=$(printf '%s\n' "$output" | tail -n 40)
    reason="Tests failed (pytest exit $code). Fix them before stopping. Last output lines:
$tail_out"
    # JSON-encode via sed/awk (no python dependency on PATH)
    esc=$(printf '%s' "$reason" | tr -d '\r' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\t/\\t/g' | awk '{printf "%s\\n", $0}')
    printf '{"decision":"block","reason":"%s"}\n' "$esc"
    exit 0
    ;;
  *) report "Stop hook: pytest exited with code $code (environment problem), not blocking." ;;
esac

#!/usr/bin/env bash
# Claude Code Stop hook: run the test suite when Python-related files changed.
#  - skips when no *.py, requirements*.txt or pyproject.toml changed
#  - pytest exit 1 (failures) or 2 (collection errors/interrupted) blocks the stop
#    with the tail of the output; any other exit code only reports
#  - a repeated stop (stop_hook_active) always passes
# Works from Git Bash on Windows. Home Assistant 2026.x needs Linux (fcntl) and
# Python 3.14, so the tests run through WSL in the repo's .venv-wsl environment.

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
changed=$(git status --porcelain --no-renames --untracked-files=all | sed -E 's/^.{3}//')
base=$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null)
if [[ -n "$base" ]]; then
  changed="$changed
$(git diff --name-only --no-renames "$base" HEAD)"
fi
if ! printf '%s\n' "$changed" | grep -Eq '(\.py|(^|/)requirements[^/]*\.txt|(^|/)pyproject\.toml)"?$'; then
  exit 0
fi

# Test environment: .venv-wsl in this checkout, or in the main checkout when
# running from a git worktree. It is a Linux venv, so pytest runs through WSL.

main_root=$(cd "$(git rev-parse --git-common-dir)/.." 2>/dev/null && pwd)
command -v wsl >/dev/null 2>&1 || report "Stop hook: wsl not found, tests were not run."
for dir in "$root" "$main_root"; do
  candidate=$(wsl wslpath -a "$(cygpath -m "$dir/.venv-wsl/bin/python")" 2>/dev/null | tr -d '\r')
  if [[ -n "$candidate" ]] && wsl test -x "$candidate"; then
    venv_python="$dir/.venv-wsl/bin/python"
    break
  fi
done
[[ -n "$venv_python" ]] || report "Stop hook: .venv-wsl not found, tests were not run."
wsl_python=$(wsl wslpath -a "$(cygpath -m "$venv_python")" 2>/dev/null | tr -d '\r')
wsl_root=$(wsl wslpath -a "$(cygpath -m "$root")" 2>/dev/null | tr -d '\r')
[[ -n "$wsl_python" && -n "$wsl_root" ]] || report "Stop hook: wslpath failed, tests were not run."

output=$(wsl --cd "$wsl_root" "$wsl_python" -m pytest tests/ -q -p no:cacheprovider 2>&1)
code=$?

case $code in
  0) exit 0 ;;
  1|2)
    tail_out=$(printf '%s\n' "$output" | tail -n 40)
    reason="Tests failed (pytest exit $code). Fix them before stopping. Last output lines:
$tail_out"
    # json.dumps escapes every control character (e.g. ANSI escapes in pytest output)
    printf '%s' "$reason" | wsl "$wsl_python" -I -c 'import json,sys; print(json.dumps({"decision":"block","reason":sys.stdin.read()}))'
    exit 0
    ;;
  *) report "Stop hook: pytest exited with code $code (environment problem), not blocking." ;;
esac

#!/usr/bin/env bash
# Run the checks CI runs (.github/workflows/test.yml) in the same order, and stop at the
# first failure. Home Assistant needs Linux and Python 3.14, so run this in WSL or on
# Linux with the repo's .venv-wsl environment (CLAUDE.md, Commands).
#
# Beyond CI it runs the glossary check (warnings only) and, when diff-cover is installed,
# scripts/new-code-coverage.sh after the tests.

set -u -o pipefail
# shellcheck source=scripts/_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

usage() {
  cat <<'EOF'
Usage: scripts/check.sh [--fast] [--base REF]

  --fast      skip the test suite and the coverage check
  --base REF  compare with REF for the whitespace, glossary and coverage checks
              (default: origin/main; fetch it first: git fetch origin main)

From PowerShell:  wsl --cd $PWD --exec ./scripts/check.sh
VENV_DIR=PATH uses another virtualenv than ./.venv-wsl. Without one, the first complete
.venv-wsl of another worktree of this repository is used; the script names the ones it skips.
EOF
}

base=origin/main
fast=0
while (($#)); do
  case $1 in
    --fast) fast=1 ;;
    --base)
      shift
      base=${1:?--base needs a ref}
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

VENV=$(find_venv ruff mypy pytest) || exit 2
export PATH="$VENV/bin:$PATH"
cd "$ROOT" || exit 2
start=$SECONDS
echo "Using $VENV: $(python --version), $(ruff --version), $(mypy --version)"

# step <name> <command...>: run one check and show how long it took; stop the script if it fails.
step() {
  local name=$1 began=$SECONDS
  shift
  printf '\n== %s ==\n' "$name"
  if "$@"; then
    printf -- '-- %s: ok (%ss)\n' "$name" "$((SECONDS - began))"
  else
    printf -- '-- %s: FAILED (%ss)\n' "$name" "$((SECONDS - began))" >&2
    exit 1
  fi
}

whitespace() {
  if [[ $GIT_MODE == none ]]; then
    echo "skipped: git cannot open this repository from here"
    return 0
  fi
  if ! gitx rev-parse --verify --quiet "$base^{commit}" >/dev/null; then
    echo "$base not found; run: git fetch origin main" >&2
    return 1
  fi
  gitx diff --check "$base...HEAD" && gitx diff --check HEAD
}

new_code_coverage() {
  if ! command -v diff-cover >/dev/null 2>&1; then
    echo "skipped: diff-cover is not installed (uv pip install --python $VENV/bin/python -r requirements-dev.txt)"
    return 0
  fi
  bash "$ROOT/scripts/new-code-coverage.sh" --base "$base"
}

step "git diff --check $base...HEAD" whitespace
step "ruff format --check ." ruff format --check .
step "ruff check ." ruff check .
step "mypy" mypy
step "compileall" python -m compileall -q custom_components tests
step "glossary _Avoid_ words (warnings only)" python scripts/check_glossary_avoid.py --base "$base"
if ((fast)); then
  echo
  echo "--fast: skipped the test suite and the coverage check"
else
  step "pytest with coverage" python -m pytest -q --cov=custom_components --cov-branch --cov-report=xml
  step "new-code coverage (diff-cover)" new_code_coverage
fi
printf '\nAll checks passed in %ss.\n' "$((SECONDS - start))"

#!/usr/bin/env bash
# List the changed lines that the last test run did not cover, and fail when fewer than 80%
# of the changed lines are covered. This checks line coverage against SonarCloud's new-code
# threshold (its quality gate needs 80% of new lines and branches covered), so the lines
# SonarCloud would report show up before the push. Branches are not counted here, so
# SonarCloud's figure can be a few points lower.
#
# Needs coverage.xml from the last run of
#   python -m pytest -q --cov=custom_components --cov-branch --cov-report=xml
# (scripts/check.sh makes it) and diff-cover (requirements-dev.txt).

set -u -o pipefail
# shellcheck source=scripts/_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

usage() {
  cat <<'EOF'
Usage: scripts/new-code-coverage.sh [--base REF] [--threshold PERCENT]

Compares the working tree with the merge base of REF (default origin/main) and reports the
changed lines under custom_components/ that coverage.xml shows as not run. Untracked files
under custom_components/ count as changed lines too.

From PowerShell:  wsl --cd $PWD --exec ./scripts/new-code-coverage.sh
VENV_DIR=PATH uses another virtualenv than ./.venv-wsl. Without one, the first complete
.venv-wsl of another worktree of this repository is used; the script names the ones it skips.
EOF
}

base=origin/main
threshold=80
while (($#)); do
  case $1 in
    --base)
      shift
      base=${1:?--base needs a ref}
      ;;
    --threshold)
      shift
      threshold=${1:?--threshold needs a percentage}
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

if ! command -v diff-cover >/dev/null 2>&1; then
  if VENV=$(find_venv diff-cover 2>/dev/null); then
    export PATH="$VENV/bin:$PATH"
  else
    echo "diff-cover is not installed; run: uv pip install --python <virtualenv>/bin/python -r requirements-dev.txt" >&2
    exit 2
  fi
fi
cd "$ROOT" || exit 2

if [[ ! -f coverage.xml ]]; then
  echo "coverage.xml not found; run: python -m pytest -q --cov=custom_components --cov-branch --cov-report=xml" >&2
  exit 2
fi
if [[ $GIT_MODE == none ]]; then
  echo "git cannot open this repository from here" >&2
  exit 2
fi

merge_base=$(gitx_text merge-base "$base" HEAD) || {
  echo "no merge base with $base; run: git fetch origin main" >&2
  exit 2
}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
gitx diff --no-color --no-ext-diff "$merge_base" >"$tmp/change.diff" || exit 2
while IFS= read -r file; do
  [[ -n $file ]] || continue
  # exit status 1 only means "the files differ"
  gitx diff --no-index --no-color -- /dev/null "$file" >>"$tmp/change.diff"
done < <(gitx_text ls-files --others --exclude-standard -- custom_components)

mapfile -t git_env < <(tool_git_env)
env "${git_env[@]}" diff-cover coverage.xml --diff-file "$tmp/change.diff" \
  --fail-under="$threshold" --total-percent-float

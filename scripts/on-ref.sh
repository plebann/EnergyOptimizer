#!/usr/bin/env bash
# Run a command against a git ref in a throwaway copy, to compare behaviour before and
# after a change without touching the working tree. Home Assistant needs Linux and
# Python 3.14, so run this in WSL or on Linux (CLAUDE.md, Commands).

set -u -o pipefail
# shellcheck source=scripts/_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

usage() {
  cat <<'EOF'
Usage: scripts/on-ref.sh REF COMMAND [ARGS...]

Exports REF (git archive) into a temporary directory, runs COMMAND there with the repo's
.venv-wsl first on PATH and PYTHONPATH set to the copy, then deletes the copy. The copy has
no .git directory. The exit status is the command's.

  scripts/on-ref.sh origin/main python -m pytest --collect-only -q
  scripts/on-ref.sh 00fb031 python -m pytest -q tests/test_helpers.py

From PowerShell:  wsl --cd $PWD --exec ./scripts/on-ref.sh origin/main python ...
VENV_DIR=PATH uses another virtualenv than ./.venv-wsl. Without one, the first complete
.venv-wsl of another worktree of this repository is used; the script names the ones it skips.
EOF
}

if (($# == 0)) || [[ $1 == -h || $1 == --help ]]; then
  usage
  (($# == 0)) && exit 2
  exit 0
fi
if (($# < 2)); then
  echo "missing COMMAND" >&2
  usage >&2
  exit 2
fi
ref=$1
shift

VENV=$(find_venv pytest) || exit 2
if ! gitx rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then
  echo "unknown ref: $ref" >&2
  exit 2
fi

copy=$(mktemp -d)
trap 'rm -rf "$copy"' EXIT
if ! gitx archive --format=tar "$ref" | tar -x -C "$copy"; then
  echo "could not export $ref" >&2
  exit 1
fi
cd "$copy" || exit 1
PATH="$VENV/bin:$PATH" PYTHONPATH="$copy" "$@"

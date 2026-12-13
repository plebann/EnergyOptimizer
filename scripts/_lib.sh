# Helpers shared by scripts/check.sh, scripts/on-ref.sh and scripts/new-code-coverage.sh.
# Source this file; do not run it.
#
# These scripts run where Home Assistant's tests run: Linux, or WSL on Windows. WSL's own
# git cannot open a worktree that Windows git created (its .git file holds a Windows
# path), so git calls go through gitx, which falls back to the Windows git.exe that WSL
# can start.

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

if git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  GIT_MODE=git
elif command -v git.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1 &&
  git.exe -C "$(wslpath -w "$ROOT")" rev-parse --git-dir >/dev/null 2>&1; then
  GIT_MODE=git.exe
else
  GIT_MODE=none
fi

# gitx <git arguments>: git in the repo, raw output (safe for `git archive`).
gitx() {
  case $GIT_MODE in
    git) git -C "$ROOT" "$@" ;;
    git.exe) git.exe -C "$(wslpath -w "$ROOT")" "$@" ;;
    *)
      echo "git cannot open this repository from here" >&2
      return 127
      ;;
  esac
}

# gitx_text <git arguments>: like gitx, for text without carriage returns.
gitx_text() {
  gitx "$@" | tr -d '\r'
}

# required_python: the Python version (major.minor) that CI runs the tests with, read from
# the workflow so that there is one place to change it. Prints nothing if it cannot be read.
required_python() {
  sed -n 's/^[[:space:]]*python-version:[[:space:]]*"\{0,1\}\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' \
    "$ROOT/.github/workflows/test.yml" 2>/dev/null | head -n 1
}

# venv_problem DIR TOOL...: print why DIR cannot run the checks; print nothing when it can.
venv_problem() {
  local dir=$1 tool have want
  local -a missing=()
  shift
  [[ -x $dir/bin/python ]] || {
    echo "no bin/python"
    return 0
  }
  want=$(required_python)
  if [[ -n $want ]]; then
    have=$("$dir/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
    if [[ -z $have || $(printf '%s\n%s\n' "$want" "$have" | sort -V | head -n 1) != "$want" ]]; then
      echo "Python ${have:-?}, the tests need $want or newer"
      return 0
    fi
  fi
  for tool in "$@"; do
    [[ -x $dir/bin/$tool ]] || missing+=("$tool")
  done
  if ((${#missing[@]})); then
    echo "missing ${missing[*]}"
  elif ! "$dir/bin/python" -c 'import importlib.metadata as m; m.version("pytest-homeassistant-custom-component")' >/dev/null 2>&1; then
    echo "pytest-homeassistant-custom-component is not installed"
  fi
}

# find_venv TOOL...: print the virtualenv to use, or say why none fits. $VENV_DIR is used
# as given, as an absolute path (callers change directory). Otherwise the candidates are
# ./.venv-wsl and the .venv-wsl of every worktree of this repository (a worktree has no
# environment of its own until someone makes one; an old one is skipped). The first with
# the Python version of CI, python, every TOOL and the Home Assistant pytest plugin (which
# the tests need for the hass fixture) wins.
find_venv() {
  local candidate problem path dir
  local -a candidates=() reasons=()
  if [[ -n ${VENV_DIR:-} ]]; then
    dir=$(cd "$VENV_DIR" 2>/dev/null && pwd) || dir=$VENV_DIR
    problem=$(venv_problem "$dir" "$@")
    if [[ -z $problem ]]; then
      printf '%s\n' "$dir"
      return 0
    fi
    echo "VENV_DIR=$VENV_DIR cannot be used: $problem" >&2
    return 1
  fi
  candidates=("$ROOT/.venv-wsl")
  if [[ $GIT_MODE != none ]]; then
    while IFS= read -r path; do
      [[ $path == "worktree "* ]] || continue
      path=${path#worktree }
      case $path in
        [A-Za-z]:[/\\]*) path=$(wslpath -u "$path") ;;
      esac
      [[ $path == "$ROOT" ]] || candidates+=("$path/.venv-wsl")
    done < <(gitx_text worktree list --porcelain)
  fi
  for candidate in "${candidates[@]}"; do
    problem=$(venv_problem "$candidate" "$@")
    if [[ -z $problem ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
    reasons+=("  $candidate: $problem")
  done
  echo "No usable virtualenv. Tried:" >&2
  printf '%s\n' "${reasons[@]}" >&2
  echo "Create .venv-wsl as described in CLAUDE.md, Commands, or set VENV_DIR." >&2
  return 1
}

# tool_git_env: print VAR=value lines that let a tool which runs `git` itself (diff-cover
# does, even with --diff-file) open this repository from WSL. Only the work tree location
# is looked up; nothing is written. Prints nothing when plain git already works.
# Use:  mapfile -t env_vars < <(tool_git_env);  env "${env_vars[@]}" some-tool
tool_git_env() {
  [[ $GIT_MODE == git.exe ]] || return 0
  local git_dir
  git_dir=$(gitx_text rev-parse --absolute-git-dir) || return 1
  printf 'GIT_DIR=%s\nGIT_WORK_TREE=%s\n' "$(wslpath -u "$git_dir")" "$ROOT"
}

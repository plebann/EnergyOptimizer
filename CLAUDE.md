# CLAUDE.md

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

## Commands

Home Assistant 2026.10+ imports `fcntl` and needs Python 3.14, so the test suite does not run on native Windows. CI runs on `ubuntu-latest` with Python 3.14 (`.github/workflows/test.yml`); locally use Linux or WSL with the `.venv-wsl` environment (git-ignored). From PowerShell or Git Bash open one WSL shell with `wsl --cd <repo path>`, activate the environment in it and run the commands there; a separate `wsl --cd ...` call per command does not inherit the activation (use `./.venv-wsl/bin/python -m ...` paths in that case).

```bash
# First-time setup, inside WSL (needs uv)
uv venv --python 3.14 .venv-wsl
uv pip install --link-mode=copy --python .venv-wsl/bin/python -r requirements-dev.txt
source .venv-wsl/bin/activate
```

The checks CI runs, in its order, exactly as written in `.github/workflows/test.yml`; every one must pass before a PR:

```bash
pip install -r requirements-dev.txt
git diff --check "origin/<base branch>...HEAD"   # whitespace errors
ruff format --check .
ruff check .
mypy
python -m compileall -q custom_components tests
python -m pytest -q --cov=custom_components --cov-branch --cov-report=xml
```

`scripts/check.sh` runs those checks in one go and stops at the first failure. It adds the glossary check and, once the tests have run, `scripts/new-code-coverage.sh`, which lists the changed lines the tests did not cover (the lines SonarCloud flags; it counts lines, not branches, against SonarCloud's 80% threshold). `--fast` skips the tests and that coverage check. From PowerShell: `wsl --cd $PWD --exec ./scripts/check.sh`. A worktree without its own `.venv-wsl` uses the first complete one from another worktree of the repo (it names the ones it skips); `VENV_DIR=<path>` overrides that. `scripts/on-ref.sh <ref> <command>` runs a command against a throwaway copy of a git ref, e.g. the test count on `origin/main`: `scripts/on-ref.sh origin/main python -m pytest --collect-only -q`.

Tools (ruff, mypy, pre-commit, pytest, diff-cover) are pinned in `requirements-dev.txt`; ruff and mypy settings live in `pyproject.toml`, pytest settings in `pytest.ini` (asyncio auto mode).

Narrower test runs while iterating:

```bash
python -m pytest tests/test_helpers.py -v        # one file
python -m pytest tests/ -k "test_name" -v        # by keyword
```

### Git hooks

`.pre-commit-config.yaml` runs `ruff check --fix` and `ruff format` on commit and `python -m pytest -q` (the full suite) on push. The hooks use the tools from the active environment, so activate `.venv-wsl` before committing. Install once per clone, inside WSL:

```bash
pre-commit install --hook-type pre-commit --hook-type pre-push
pre-commit run --all-files   # check every file without committing
```

`.claude/settings.json` also registers a Claude Code Stop hook (`.claude/hooks/stop-tests.sh`) that runs the suite through WSL when Python files changed.

## Coding standards

Standards, patterns and code examples are in `.github/copilot-instructions.md`; these are the rules that must not be broken:

- **Entity naming (HACS validation fails otherwise):** every entity sets `_attr_has_entity_name = True` (`EnergyOptimizerEntity` in `entities/base.py` does it for its subclasses). New entities name themselves through `translation_key` and `translations/`, not hard-coded English names.
- **Config flow only:** setup is UI-based through the async config flow, no YAML.
- **Async everywhere:** never block the event loop with synchronous I/O.
- **Guards live in the decision engine:** business safety guards belong in `decision_engine/`, not only in the scheduler, so scheduled triggers and manual service calls are both protected.
- **Optional sensors degrade gracefully:** missing or invalid optional sensor data disables only the dependent branch of a decision. Read them with `get_float_state_info()` (`helpers.py`).
- **Public entry points keep their signature:** decision engines expose `async_run_*()` module-level wrappers (e.g. `async_run_morning_charge`); keep their signatures unless a migration is explicit.
- **Tests:** prefer a real `hass` (`async_setup_component()` or `hass.config_entries.async_setup()`) over mocking Home Assistant, as the `*_real_hass.py` tests do; unit tests may import integration modules directly.
- Use the vocabulary of `GLOSSARY.md`; do not use the terms it lists under _Avoid_. `scripts/check_glossary_avoid.py` warns about them in added docs text (CI annotates the PR); `glossary-ok` on a line silences one false hit.

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues via the `gh` CLI; external PRs are not a triage request surface. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the default triage label vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, and `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

This repo uses a single-context domain docs layout: root `GLOSSARY.md` plus root `docs/adr/`. See `docs/agents/domain.md`.

## Repo documentation

Pointers into this repo's own docs, reached when a task touches them.

- **Architecture** — `docs/EnergyOptimizer_Architecture.md` maps the HACS integration (data / decision-engine / control layers, scheduler). Read it before exploring structure or decision-engine actions, starting from its model instead of re-deriving the architecture.
- **Research notes** — `docs/research/` holds investigated questions; `.copilot-tracking/wayfinder/market-window-module/map.md` maps the Market Window module work and its research and tickets. Check them before researching a question that may already be answered there.

## SonarCloud

CI scans every push and pull request with SonarCloud (project `plebann_EnergyOptimizer`, config in `sonar-project.properties`) and uploads the pytest branch-coverage report (`coverage.xml`).

- Open issues of a pull request: `https://sonarcloud.io/api/issues/search?componentKeys=plebann_EnergyOptimizer&pullRequest=<PR number>&resolved=false`. Read it directly instead of guessing from line numbers; the target is 0 issues.
- The quality gate, the uncovered lines and the Copilot review of a pull request: `docs/agents/pr-checks.md`.
- Suppress a false positive on one line with `# NOSONAR` plus a reason, or `# NOSONAR(S1234)` to name the rule (alphanumeric ID only, no `python:` prefix). Prefer fixing the code.
- Pin new GitHub Actions to a full commit SHA with the version in a trailing comment; unpinned actions raise rule S7637.

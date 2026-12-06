# EnergyOptimizer - OpenCode Agent Guide

Home Assistant custom integration (HACS-compatible) for price-aware battery
optimization with programmable SOC targets.

## Quick Start

- Integration code: `custom_components/energy_optimizer/`
- Domain name: `energy_optimizer`
- All tests: `tests/` (pytest, asyncio auto mode)
- Existing instruction files: `CLAUDE.md`, `.github/copilot-instructions.md`,
  `GLOSSARY.md` (glossary)

## Essential Commands

Home Assistant 2026.10+ imports `fcntl` and needs Python 3.14, so it does not run
on Windows. Run the tests in WSL, from the repo root, with the `.venv-wsl`
environment CI mirrors (`.github/workflows/test.yml`, `requirements-dev.txt`):

```bash
# First-time setup, inside WSL (needs uv)
uv venv --python 3.14 .venv-wsl
uv pip install --link-mode=copy --python .venv-wsl/bin/python -r requirements-dev.txt
```

From PowerShell or Git Bash prefix each command with `wsl --cd <repo path>`:

```bash
# Run full test suite
./.venv-wsl/bin/python -m pytest tests/ -q

# Run a single test file
./.venv-wsl/bin/python -m pytest tests/test_helpers.py -v

# Run tests matching keyword
./.venv-wsl/bin/python -m pytest tests/ -k "test_name" -v

# Fast smoke set (decision engine refactors)
./.venv-wsl/bin/python -m pytest tests/test_decision_engine_morning.py tests/test_decision_engine_evening_sell.py tests/test_decision_engine_evening.py -q
```

Git hooks (`.pre-commit-config.yaml`) run `ruff check --fix` and `ruff format` on
commit and the full test suite on push. They use the tools pinned in
`requirements-dev.txt` from the active environment, so activate `.venv-wsl`
(`source .venv-wsl/bin/activate`) before committing. Install them once per clone, in WSL:

```bash
pre-commit install --hook-type pre-commit --hook-type pre-push
pre-commit run --all-files   # check every file without committing
```

## Architecture Notes

- Service handlers: `custom_components/energy_optimizer/service_handlers/`
  (`morning.py`, `afternoon.py`, `overnight.py`)
- Decision engines expose public `async_run_*()` entry points as module-level
  wrappers — preserve these signatures unless migration is explicit.
- Shared orchestration lives in thin base strategies; scenario-specific rules
  go in subclass hooks.
- Data refresh follows HA's `DataUpdateCoordinator` pattern with appropriate
  intervals and error handling.

## Critical Patterns (Do Not Violate)

**Entity naming (HACS validation will fail):**
- All entities MUST set `_attr_has_entity_name = True`
- Main feature entities: `_attr_name = None` (inherits device name)
- Additional entities use `translation_key` or descriptive name
- Never hard-code English names

**Config flow only:** Setup is UI-based via async config flow, no YAML.

**Async everywhere:** Never block the event loop with synchronous I/O; use
`async def` for all operations.

**Service guards in decision-engine functions:** Business safety guards must
be in the decision-engine, not scheduler-only. This protects both scheduled
triggers and manual service calls.

**Optional sensors degrade gracefully:** Missing or invalid optional sensor
data should disable only the dependent feature branch, not break the whole
decision flow. Use `get_float_state_info()` for graceful degradation.

**Test via HA API:** Always use `async_setup_component()` or
`hass.config_entries.async_setup()`. Never import integration modules directly
in tests (breaks HACS validation).

## Domain Vocabulary (see GLOSSARY.md)

Key terms: Market Window, Buy/Sell/Consume/High-Tariff Windows, Arbitrage
Margin, Arbitrage Buy Reference, Solar Charge Block, Forced Battery Discharge,
Safety SOC Floor (`min_soc`), Program 2 Normal SOC Target, Morning Charge
Completion, Afternoon Charge Completion.

## Reference Docs

- `.github/copilot-instructions.md` — Full standards, patterns, pitfalls, and
  code examples
- `GLOSSARY.md` — Domain glossary and terminology
- `README.md` — Feature overview and installation
- HA docs: https://developers.home-assistant.io/
# EnergyOptimizer - Agent Guide

Home Assistant custom integration (HACS-compatible) for price-aware battery
optimization with programmable SOC targets.

Tests, lint and type checks need Linux or WSL (`.venv-wsl`), not native Windows:
`./scripts/check.sh` runs the CI checks. Other commands, git hooks and coding standards
are in `CLAUDE.md`; this file describes the layout and architecture.

## Layout

- Integration code: `custom_components/energy_optimizer/`
- Domain name: `energy_optimizer`
- Tests: `tests/` (pytest, asyncio auto mode)
- Docs: `docs/` (architecture, one page per action), decision records in `docs/adr/`
- Specs: `specs/NNN-<name>/spec.md`, next number = highest + 1
- A user-visible change ships with a `CHANGELOG.md` entry under `[Unreleased]`; a new
  option also goes into the README option list and a new domain term into
  `GLOSSARY.md`. An ADR records a decision that is hard to reverse.
- Language: English for code, commits, PRs and docs; Polish for the per-action docs
  (`docs/*_Action.md`), the architecture doc and `docs/zasady_*.md`.

## Architecture Notes

- Service handlers: `custom_components/energy_optimizer/service_handlers/`
  (`morning.py`, `overnight.py`, `charge_completion.py`, `sell_restore.py`, with
  shared helpers in `control.py` and `logging.py`)
- Shared orchestration lives in thin base strategies (`decision_engine/charge_base.py`,
  `decision_engine/sell_base.py`); scenario-specific rules go in subclass hooks.
- Data refresh follows HA's `DataUpdateCoordinator` pattern
  (`custom_components/energy_optimizer/coordinator.py`) with appropriate intervals
  and error handling.

## Domain Vocabulary (see GLOSSARY.md)

Key terms: Market Window, Buy/Sell/Consume/High-Tariff Windows, Arbitrage
Margin, Arbitrage Buy Reference, Solar Charge Block, Forced Battery Discharge,
Safety SOC Floor (`min_soc`), Normal SOC Target, Morning Charge Completion,
Afternoon Charge Completion.

## Reference Docs

- `.github/copilot-instructions.md` — Full standards, patterns, pitfalls, and
  code examples
- `docs/agents/pr-checks.md` — requesting the Copilot review of a PR and reading its
  SonarCloud result
- `GLOSSARY.md` — Domain glossary and terminology
- `README.md` — Feature overview and installation
- HA docs: https://developers.home-assistant.io/

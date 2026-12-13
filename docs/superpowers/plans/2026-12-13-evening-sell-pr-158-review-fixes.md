# PR #158 Evening Sell Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the three new Copilot correctness findings and all seven SonarCloud maintainability findings on PR #158 without changing the approved Evening Sell behavior or the Daily Export Budget feature.

**Architecture:** Keep the existing Decision Engine, scheduler, restore-handler, and charge-completion seams. Fail closed on non-finite Running From Grid price averages, restore an overdue recomputed checkpoint immediately, preserve per-program completion ownership across partial retries, and reduce Sonar complexity through focused helpers rather than suppressions.

**Tech Stack:** Python 3.14, Home Assistant, pytest with asyncio auto mode, Ruff, mypy, SonarCloud.

**Spec:** `docs/superpowers/specs/2026-12-13-evening-sell-ranking-and-restore-design.md`; existing Evening Sell session and ownership requirements remain binding.

## Global Constraints

- The Running From Grid sell gate permits a session only when `sell_price > average_future_buy_price * 1.2`; empty or incomplete buy-price ranges fail closed, and the calculated average is never persisted.
- The active sell-hour end remains distinct from the next planned restore checkpoint; after refresh, continue only for an adjacent selected hour, otherwise restore at the current session boundary.
- A recomputed restore checkpoint that is already due at startup must execute through the shared restore path immediately; only future checkpoints receive time listeners.
- An intermediate restore before charge completion restores the pre-sell SOC. At or after a completion, sell restore must not overwrite the Normal SOC Target.
- A successful program's SOC ownership survives when another program in the same charge-completion plan fails and is retried.
- `evening_sell_tomorrow` excludes the Day Buy Window for tomorrow's calendar date, not the date of the currently active Night Buy plan.
- Preserve the Daily Export Budget behavior from ADR 0006, including applying it before DC and export-power limits; preserve A/B allocation, Safety SOC Floor, reserve, and existing price rules.
- Do not add a user setting or change the Running From Grid multiplier.
- Add one concise entry under `CHANGELOG.md` `[Unreleased]`; do not add a README option or new glossary term.
- Do not suppress the Sonar rules; refactor the flagged functions and use `monkeypatch` for mutable test globals.
- SonarCloud's PR gate requires new-code coverage of at least 80%, duplication at most 3%, A ratings for reliability/security/maintainability, and 100% reviewed security hotspots; the repository's review guide targets zero open Sonar issues.

## Review Focus

1. **Non-finite future buy average:** `NaN`, positive infinity, and negative infinity must not pass the strict price gate. Pin with RFG decision tests.
2. **Recomputed checkpoint is overdue:** a restart after a ranking change must restore immediately, not leave a time listener for tomorrow. Pin with a startup scheduler test.
3. **Partial charge-completion failure:** a successfully restored Program 5 remains owned even if Program 4 fails and is the only program retried. Pin the persisted sell-restore marker and final SOC behavior.
4. **Tomorrow date during the active night:** at 02:00, tomorrow's Evening Sell ranking must exclude tomorrow's Day Buy plan, not today's Day Buy plan. Pin with a calendar-date test.
5. **Behavior-preserving complexity refactors and test isolation:** the three refactored functions retain their existing observable behavior, and test modifications to global time state are restored by pytest's `monkeypatch` fixture.

---

### Task 1: Fail closed on invalid Running From Grid averages

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Consume the existing `average_buy_price_between(...)` result and `ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER`.
- Keep `EveningSellStrategy._evaluate_sell() -> DecisionOutcome | SellRequest` and the public `async_run_evening_sell()` signature unchanged.

- [ ] **Step 1: Add a failing RFG test for non-finite averages.**

Assert that `NaN`, positive infinity, and negative infinity do not permit Evening Sell and do not write inverter state. Keep equality and finite strict-comparison cases unchanged.

- [ ] **Step 2: Run the focused test and confirm RED.**

Run: `python -m pytest tests/test_decision_engine_evening_sell.py -k "non_finite or future_average" -q`

Expected: invalid-average cases fail because a non-finite average currently bypasses the `<=` guard.

- [ ] **Step 3: Make the gate a strict successful comparison and reduce `_evaluate_sell` complexity.**

Extract the Running From Grid gate into a focused helper while preserving the active-sell stop path and all existing decision details. A sell is allowed only if the positive strict comparison itself succeeds.

- [ ] **Step 4: Run decision-engine tests and confirm GREEN.**

Run: `python -m pytest tests/test_decision_engine_evening_sell.py -q`

Expected: all existing and new tests pass, including the NaN/infinity fail-closed cases.

- [ ] **Step 5: Commit the task.**

### Task 2: Restore overdue checkpoints immediately and simplify scheduler orchestration

**Files:**
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Modify if needed: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Test: `tests/test_scheduled_actions.py`, `tests/test_sell_restore.py`

**Interfaces:**
- Reuse `async_update_sell_restore_checkpoint(...)` and `async_handle_sell_restore(...)` as the persistence and shared restore paths.
- Keep `ActionScheduler._schedule_sell_restores() -> None` and the scheduled-action snapshot schema unchanged.

- [ ] **Step 1: Add a failing startup test for an overdue recomputed checkpoint.**

Start with a persisted future checkpoint, a changed ranking that shortens it to before `now`, and assert startup awaits persistence, invokes the shared restore immediately, and does not install a past time listener.

- [ ] **Step 2: Run the focused test and confirm RED.**

Run: `python -m pytest tests/test_scheduled_actions.py -k "overdue_recomputed_checkpoint" -q`

Expected: the old path only registers a time-of-day callback, so immediate restoration is not observed.

- [ ] **Step 3: Handle expired checkpoints and decompose `_schedule_sell_restores`.**

Persist the effective checkpoint before using it. If due at or before the current instant, call the shared restore path immediately; register a time listener only for a future checkpoint. Extract focused helpers so `_schedule_sell_restores` is below Sonar's cognitive-complexity limit without changing active-session or diagnostics behavior.

- [ ] **Step 4: Run focused scheduler and restore tests and confirm GREEN.**

Run: `python -m pytest tests/test_scheduled_actions.py tests/test_sell_restore.py -q`

- [ ] **Step 5: Commit the task.**

### Task 3: Preserve successful SOC ownership during partial completion retries

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/charge_completion.py`
- Test: `tests/test_charge_completion.py`, `tests/test_sell_restore.py`

**Interfaces:**
- Reuse `_record_sell_restore_completion_ownership(hass, entry, entities)`.
- Keep retry plans limited to targets in `failures` and keep existing five-minute retry behavior.

- [ ] **Step 1: Add a failing mixed-success test.**

Make Program 5 complete successfully while Program 4 fails; assert Program 5's ownership is persisted in the sell-restore payload and only Program 4 remains in the retry plan.

- [ ] **Step 2: Run the focused test and confirm RED.**

Run: `python -m pytest tests/test_charge_completion.py -k "partial_program_completion" -q`

- [ ] **Step 3: Record ownership for successful targets before replacing/removing the plan.**

Use the restored target set minus failed targets, regardless of whether a different target or charge-current reset failed.

- [ ] **Step 4: Run completion and restore tests and confirm GREEN.**

Run: `python -m pytest tests/test_charge_completion.py tests/test_sell_restore.py -q`

- [ ] **Step 5: Commit the task.**

### Task 4: Refactor sell setup and isolate mutable test state

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `tests/test_sell_restore.py`

**Interfaces:**
- Keep `BaseSellStrategy.run() -> None`, all `async_run_*()` wrappers, and sell-restore payload compatibility unchanged.
- Preserve the executing-window and contiguous-checkpoint behavior verified in `test_run_checkpoints_after_current_hour_or_adjacent_block`.

- [ ] **Step 1: Run existing sell setup/restore tests as the refactor baseline.**

Run: `python -m pytest tests/test_sell_restore.py tests/test_decision_engine_evening_sell.py -q`

Expected: the current behavior is green before restructuring.

- [ ] **Step 2: Decompose `BaseSellStrategy.run()` into focused setup/evaluation helpers.**

Lower Sonar's cognitive-complexity score while preserving every early return, the current active restore metadata, the Daily Export Budget calculation, and the inverter write sequence. Use the existing behavior tests as the contract.

- [ ] **Step 3: Replace direct `_FakeStore` class-state assignments with `monkeypatch.setattr`.**

Update the legacy-startup, future-legacy, and checkpoint-update tests flagged by Sonar so `_FakeStore.load_data` and `_FakeStore.saved_data` are automatically restored at test teardown.

- [ ] **Step 4: Run sell behavior and restore tests.**

Run: `python -m pytest tests/test_sell_restore.py tests/test_decision_engine_evening_sell.py -q`

- [ ] **Step 5: Commit the task.**

### Task 5: Changelog, full CI checks, and Sonar preparation

**Files:**
- Modify: `CHANGELOG.md`
- Test: full `tests/` suite

- [ ] **Step 1: Add a concise `[Unreleased]` `Fixed` entry** covering invalid RFG averages, overdue restores, and partial completion ownership.
- [ ] **Step 2: Run repository checks** with `./scripts/check.sh`; resolve changed-line coverage below Sonar's 80% target if reported.
- Confirm the existing 02:00 tomorrow-Day-Buy exclusion regression remains green.
- [ ] **Step 3: Commit the changelog and any final coverage-only fixes.**

No PR reply or thread resolution is part of this plan; those remain gated on separate user approval.

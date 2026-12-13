# SonarCloud Issues Cleanup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve the four open SonarCloud issues on PR #158 while preserving all sell, restore, lock, and scheduler behavior.

**Architecture:** Extract focused helpers from the three high-complexity functions without moving work outside the existing per-entry lock or changing operation order. Make the base declined-sell hook synchronous and optionally awaitable so the no-op path is truly synchronous while Evening Sell keeps its async override.

**Tech Stack:** Python 3.14, Home Assistant, pytest with asyncio auto mode, Ruff, mypy, SonarCloud.

**Spec:** `docs/superpowers/specs/2026-12-13-sonarcloud-issues-cleanup-design.md`

## Global Constraints

- Keep the shared per-entry lock around checkpoint validation, persistence, and due restore execution.
- Preserve generation and executing-hour checks before mutating a checkpoint.
- Preserve restore step ordering and legacy payload behavior.
- Preserve cancellation of every registered listener and task during scheduler stop.
- Keep Evening Sell's declined hook asynchronous and preserve its expired-session restore behavior.
- Do not suppress or weaken the Sonar rules.
- Do not commit, push, post review replies, or resolve threads without separate authorization.

## Review Focus

- A no-op base declined hook must not be awaited as a coroutine; Evening Sell's async override must still be awaited. Pin with a base-hook sync-contract test and the existing expired-session tests in `tests/test_decision_engine_evening_sell.py`.
- Restore must still honor persisted `skip_prog_soc`, charge-completion ownership, and an overdue completion plan. Pin with `tests/test_sell_restore.py::test_evening_restore_respects_completion_checkpoint_ownership` and `tests/test_sell_restore.py::test_startup_completion_owns_soc_before_overdue_sell_restore`.
- Restore must still handle saved discharge-current and export-power regulators plus legacy fallback export power. Pin with `tests/test_sell_restore.py::test_restore_callback_restores_previous_discharge_current`, the new `test_restore_callback_restores_previous_export_power`, and `tests/test_sell_restore.py::test_restore_callback_restores_work_mode_and_soc`.
- A stale generation or different executing-hour end must not update or consume a newer checkpoint. Pin with `tests/test_sell_restore.py::test_reconcile_ignores_stale_checkpoint_after_newer_sell` and `tests/test_sell_restore.py::test_evening_restore_listener_ignores_later_checkpoint`.
- Scheduler stop must invalidate queued restore work, remove listeners and unregister only its own callback. Pin with `tests/test_scheduled_actions.py::test_start_registers_and_stop_clears_sell_restore_schedule_callback` and the restore-listener tests.

---

### Task 1: Make the declined-sell default hook synchronous

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Create: `tests/test_sell_strategy_hooks.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Produces: `BaseSellStrategy._on_sell_decision_declined() -> Awaitable[DecisionOutcome | None] | None`; the default returns `None`, and `EveningSellStrategy` continues to provide an async override.
- Consumes: `DecisionOutcome` and the current `_handle_declined_sell()` call site.

- [ ] **Step 1: Add a failing test** `test_base_declined_sell_hook_is_synchronous_noop` in `tests/test_sell_strategy_hooks.py`, asserting the base method is not a coroutine function and returns `None`; assert in the same focused module that `EveningSellStrategy._on_sell_decision_declined` remains a coroutine function.
- [ ] **Step 2: Run the focused test** and verify it fails because the base hook is currently declared `async`.
- [ ] **Step 3: Change the base hook and caller** so `_handle_declined_sell()` awaits a non-`None` awaitable result and treats `None` as no declined-sell outcome. Import `Awaitable` from `collections.abc` for the hook return type.
- [ ] **Step 4: Run the hook test and existing declined/expired Evening Sell tests**; verify they pass.

### Task 2: Reduce restore handler complexity

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Test: `tests/test_sell_restore.py`

**Interfaces:**
- Produces: `_async_restore_work_mode`, `_async_restore_program_soc`, and `_async_restore_regulator` for restore writes; `_async_validate_expected_window_end_locked` for the stale executing-hour check.
- Consumes: the existing controller functions, `program_completion_at`, `morning_charge_lock`, and `Store` behavior.

- [ ] **Step 1: Add `test_restore_callback_restores_previous_export_power`** to prove the stored `export_power` regulator is restored, then run it with `test_restore_callback_restores_work_mode_and_soc`, `test_restore_callback_restores_previous_discharge_current`, `test_evening_restore_respects_completion_checkpoint_ownership`, `test_startup_completion_owns_soc_before_overdue_sell_restore`, `test_reconcile_ignores_stale_checkpoint_after_newer_sell`, and `test_evening_restore_listener_ignores_later_checkpoint`; record the passing baseline.
- [ ] **Step 2: Extract `_async_restore_work_mode`, `_async_restore_program_soc`, and `_async_restore_regulator`** from `_async_handle_sell_restore_locked()`; keep their call order and `Context`/audit inputs unchanged.
- [ ] **Step 3: Extract `_async_validate_expected_window_end_locked`** from `async_reconcile_sell_restore_checkpoint()`; keep both generation checks, checkpoint persistence, due-time comparison, and restore execution in their current order and within the same lock.
- [ ] **Step 4: Run all of `tests/test_sell_restore.py`**; verify SOC ownership, regulator restoration, stale-checkpoint rejection, and lock serialization pass.

### Task 3: Reduce scheduler stop complexity

**Files:**
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Test: `tests/test_scheduled_actions.py`

**Interfaces:**
- Produces: `_stop_optional_listener(attribute_name: str)`, `_stop_listener_collection(attribute_name: str)`, `_cancel_scheduled_tasks()`, and `_unregister_entry_callbacks(entry_data: dict[str, Any])`.
- Consumes: the existing scheduler fields and the shared restore schedule generation in entry data.

- [ ] **Step 1: Add `test_stop_cancels_all_registered_listeners_and_invalidates_restore_generation`** and run it with `test_start_registers_and_stop_clears_sell_restore_schedule_callback`, `test_startup_reinstalls_persisted_future_sell_restore_listener_without_ranking`, and `test_legacy_future_evening_restore_is_rearmed_without_ranking`; record the passing baseline.
- [ ] **Step 2: Extract listener, task, and callback cleanup from `ActionScheduler.stop()`** into the four named helpers; preserve generation invalidation first, idempotent clearing, callback ownership checks, and final snapshot clearing.
- [ ] **Step 3: Run all of `tests/test_scheduled_actions.py`**; verify listener lifecycle and stale queued restore behavior pass.

### Task 4: Verify all reported issues

**Files:**
- Verify: the three modified production modules and their tests.

- [ ] **Step 1: Run `./scripts/check.sh` in WSL** and confirm pytest, Ruff, mypy, compile, and changed-line coverage pass.
- [ ] **Step 2: Push only after separate authorization and wait for the SonarCloud PR analysis**; verify the exact open-issues endpoint returns zero issues. A green quality gate alone is not sufficient.
- [ ] **Step 3: Report the resulting commit/checks and any remaining advisory warnings**; do not resolve or reply to review threads unless separately authorized.

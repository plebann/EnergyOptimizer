# PR #158 Evening Sell Final Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix all five newly surfaced Copilot findings, the remaining SonarCloud cognitive-complexity issue, and correct Program SOC cleanup across adjacent-hour transitions on PR #158 without changing the approved Evening Sell ranking, price gates, Daily Export Budget, reserve, A/B allocation, or Safety SOC Floor behavior.

**Architecture:** Keep `MarketWindowResolver` as the selected-window source, resolve the Program SOC entity active at that selected hour, and preserve the existing sell-restore payload as the recovery record. Reuse the existing per-entry inverter-control lock for sell writes, charge completion ownership, checkpoint mutation, and restore consumption; make checkpoint persistence and overdue dispatch one serialized operation. Stop an expired active session when a following decision declines to sell, and re-arm restore scheduling after every successful sell.

**Tech Stack:** Python 3.14, Home Assistant, pytest with asyncio auto mode, Ruff, mypy, SonarCloud.

**Spec:** `docs/superpowers/specs/2026-12-13-evening-sell-ranking-and-restore-design.md`; this plan adds the review-confirmed SOC-selection, rejected-continuation, manual-checkpoint, and synchronization requirements.

## Global Constraints

- Search complete local sell hours in `[12:00, 22:00)`, exclude Day Buy overlap, and never treat the 17:00 fallback as sell authorization.
- During Running From Grid, permit selling only when `sell_price > average_future_buy_price * 1.2`; invalid or incomplete prices fail closed, and the average is not persisted.
- Preserve the current executing hour through a mid-session manual call; at or after its end, a declined next decision must restore rather than leave the prior sell target active.
- Resolve the Program SOC entity using the selected sell window's start time; persist and restore that same entity and its pre-sale baseline.
- If a completed charge owns SOC and another sell starts, rebase both restore entity and value to the Program SOC active for the new selected window, then clear the stale completion-ownership marker.
- If adjacent selected hours switch active Program SOC entities, restore the outgoing program's saved baseline before applying the new program's sell target; keep Work Mode and Export Power active across the boundary.
- Keep Daily Export Budget, reserve calculations, A/B allocation, and Safety SOC Floor behavior unchanged.
- Do not add a README option or glossary term. Update the changelog and the inverter-control ownership table when user-visible writer ownership changes.
- Do not post review replies, resolve GitHub threads, commit, or push as part of this implementation.

## Review Focus

1. **Earlier selected window:** a noon sale writes and restores Program 3 (and a 13:00 sale Program 4) using the entity active at that selected window, even when a manual call occurs at another wall-clock hour.
2. **Completed SOC ownership:** a new sell after charge completion restores the completed Normal SOC Target instead of leaving the sell target or restoring a stale pre-completion value.
3. **Declined adjacent decision:** when the prior active hour has ended, price rejection or no sellable surplus restores immediately; a manual no-action call before that end does not interrupt the current hour.
4. **Manual call after checkpoint:** a successful sell re-arms the scheduler, and an already-due checkpoint is persisted and dispatched immediately rather than waiting for another refresh or restart.
5. **Overlapping async operations:** checkpoint changes, sell writes, completion ownership, and restore consumption cannot interleave into a stale or resurrected record.

---

### Task 1: Target the Program SOC active in the selected sell hour (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Modify: `tests/test_decision_engine_evening_sell.py`
- Modify: `docs/EnergyOptimizer_Architecture.md`

**Interfaces:**
- Use `custom_components.energy_optimizer.utils.programs.get_active_program_entity(hass, config, current_time)` with the selected window start.
- Keep `EveningSellStrategy._get_prog_soc_state() -> tuple[str, float] | None` and the public `async_run_evening_sell()` signature unchanged.
- Continue persisting the selected entity in `sell_restore["prog_soc_entity"]`; the existing restore handler consumes that field.

- [x] **Step 1: Add failing selected-window SOC tests.**

Add `test_evening_sell_uses_program_active_at_selected_window_start`, parametrized with Program 3 starting at 06:00, Program 4 at 13:00, and Program 5 at 15:00. Assert selected windows at 12:00, 13:00, and 15:00 capture and write the corresponding entity. Add `test_manual_evening_sell_uses_selected_window_program_soc` with a different wall-clock hour to prove the selected window, not `now`, chooses the entity.

- [x] **Step 2: Run the focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -k "program_active_at_selected_window_start or manual_evening_sell_uses_selected_window_program_soc" -q`

Expected: early-hour cases fail because `EveningSellStrategy._get_prog_soc_state()` always reads Program 5.

- [x] **Step 3: Resolve the active SOC entity from the selected window.**

Resolve the current A/B window context before selecting its program. Use that window's `start` with `get_active_program_entity`; read the resulting configured SOC through the existing required-float validation. If no active configured Program SOC can be resolved, do not write an unrelated program. Keep the chosen entity and original value in the restore record.

- [x] **Step 4: Update the shared-control ownership table.**

Update `docs/EnergyOptimizer_Architecture.md` §5.2.2 so Evening Sell is listed as a writer of whichever configured Program SOC is active at the selected hour, and the sell restore is listed as its restorer.

- [x] **Step 5: Run the focused tests and confirm GREEN.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -q`

Expected: all Evening Sell decision tests pass, including the selected-window SOC cases.

### Task 2: Rebase restore data after completed charge ownership (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `tests/test_sell_restore.py`

**Interfaces:**
- Keep the existing sell-restore payload and `completion_owns_prog_soc` compatibility.
- Preserve the original baseline for overlapping sells unless the existing payload says charge completion already owns the SOC.

- [x] **Step 1: Add a failing completed-ownership re-sell test.**

Add `test_execute_sell_rebases_completed_soc_ownership_before_new_sell`. Seed an evening restore record with `completion_owns_prog_soc: true`, make the current Program SOC equal the completed Normal SOC Target, and execute another sell. Assert the updated record uses that current value as `prog_soc_value`, clears the stale completion marker, and the eventual restore writes that value.

- [x] **Step 2: Run the focused test and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py -k "rebases_completed_soc_ownership" -q`

Expected: the existing-sell branch preserves the ownership flag and does not rebase the SOC baseline.

- [x] **Step 3: Rebase only after completed SOC ownership.**

When a same-type evening restore carries `completion_owns_prog_soc`, refresh the Program SOC active for the selected window while holding the shared lock, update both `prog_soc_entity` and `prog_soc_value`, clear that marker, then persist the new sell checkpoint. Leave pending completion plans and ordinary overlapping-sell baselines unchanged.

- [x] **Step 4: Run sell-restore tests and confirm GREEN.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py -q`

Expected: the new re-sell case passes and existing baseline-preservation tests remain green.

### Task 3: Serialize inverter writes and the sell-restore lifecycle (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/charge_completion.py`
- Modify: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Modify: `tests/test_charge_completion.py`
- Modify: `tests/test_sell_restore.py`
- Modify: `tests/test_scheduled_actions.py`
- Modify: `docs/EnergyOptimizer_Architecture.md`

**Interfaces:**
- Reuse the existing per-entry lock key shared by `morning_charge_lock()` and `afternoon_charge_lock()`; do not create a second lock or acquire the same lock recursively.
- Add `async_reconcile_sell_restore_checkpoint(hass, entry, *, restore_at: datetime) -> bool` in `service_handlers/sell_restore.py`. It atomically persists the effective checkpoint and dispatches the shared restore when it is already due; the return value is true only when it restored.
- Keep public restore/checkpoint entry points available to current callers; have them delegate to lock-aware internal helpers.

- [x] **Step 1: Add failing concurrency tests.**

Add `test_sell_restore_lock_serializes_checkpoint_update_with_restore_consumption`, `test_sell_restore_lock_serializes_new_sell_with_completion_ownership`, and `test_reconcile_overdue_sell_restore_checkpoint_persists_before_restore`. Use `asyncio.Event` gates around a fake `Store.async_save` and inverter write to prove a checkpoint update cannot overwrite a concurrently consumed restore, and a restore cannot consume a newer sell record while an earlier save is yielding. Assert that charge completion's successful-target ownership update is performed under the same per-entry lock; the overdue-reconciliation test proves persistence completes before the shared restore runs.

- [x] **Step 2: Run the focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_charge_completion.py -k "sell_restore_lock_serializes or reconcile_overdue_sell_restore_checkpoint" -q`

Expected: the tests expose interleaving because sell-record and restore operations currently have no shared lock.

- [x] **Step 3: Reuse the existing shared per-entry lock.**

Hold the shared lock for the full sell write sequence in `BaseSellStrategy._execute_sell`, for sell-restore consumption, for checkpoint read/modify/save, and for charge-completion ownership mutation. Refactor lock-taking public helpers into internal already-locked helpers where needed to prevent recursive acquisition. Keep charge-completion wrappers and startup recovery on the same lock.

- [x] **Step 4: Make checkpoint persistence and overdue dispatch atomic.**

Implement `async_reconcile_sell_restore_checkpoint(...)` so checkpoint persistence and any immediately due restore occur under one lock acquisition. Update the scheduler's persistence/dispatch path to call it and publish the snapshot only when it reports a completed restore. Ensure startup legacy checkpoint reconstruction uses the same serialized update path.

- [x] **Step 5: Update the collision documentation and run focused tests.**

Update `docs/EnergyOptimizer_Architecture.md` §5.2.3 to include sell writes, completion ownership, and restore consumption in the existing shared per-entry lock. Run:

`./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_charge_completion.py tests/test_scheduled_actions.py -q`

Expected: concurrency, ownership, startup, and checkpoint tests pass without deadlock.

### Task 4: Reconcile restore scheduling after every successful sell (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Test: `tests/test_scheduled_actions.py`
- Test: `tests/test_sell_restore.py`

**Interfaces:**
- Register one scheduler callback in entry runtime data during `ActionScheduler.start()` and remove it during `stop()`.
- Reuse `_schedule_sell_restores()` for future listeners and the atomic `async_reconcile_sell_restore_checkpoint(...)` path for immediate overdue restore.

- [x] **Step 1: Add failing tests for manual overdue and future checkpoints.**

Add `test_start_registers_and_stop_clears_sell_restore_schedule_callback`, `test_successful_sell_reconciles_overdue_restore_checkpoint`, and `test_successful_sell_rearms_future_restore_checkpoint`. Assert scheduler lifecycle registers/clears the callback, a successful manual sell invokes it, an already-due checkpoint reaches the shared restore without a past listener, and a future checkpoint installs the correct listener.

- [x] **Step 2: Run the focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_scheduled_actions.py tests/test_sell_restore.py -k "start_registers_and_stop_clears_sell_restore_schedule_callback or successful_sell_reconciles_overdue_restore_checkpoint or successful_sell_rearms_future_restore_checkpoint" -q`

Expected: the strategy currently saves the record but does not ask the scheduler to re-arm or dispatch its checkpoint.

- [x] **Step 3: Reconcile after a successful inverter write.**

Register the synchronous scheduler callback at startup, clear it on scheduler stop, and invoke it after a successful sell has completed its inverter writes and released the shared lock. Do not invoke it for failed or no-action sells.

- [x] **Step 4: Run the focused tests and confirm GREEN.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_scheduled_actions.py tests/test_sell_restore.py -q`

Expected: successful manual calls re-arm future checkpoints and immediately dispatch overdue ones through the shared restore path.

### Task 5: Stop expired active sessions when the next decision declines (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Keep all price, surplus, reserve, RFG, and Safety SOC Floor decision rules unchanged.
- Add a focused helper that detects whether the persisted active sell hour has ended and restores only when a decision declines after that boundary.

- [x] **Step 1: Add failing early-exit, no-surplus, and mid-session tests.**

Add `test_rejected_adjacent_primary_window_restores_expired_sell_session`, `test_no_surplus_in_adjacent_primary_window_restores_expired_sell_session`, and `test_manual_mid_session_no_action_preserves_active_sell_hour`. With an active restore whose `sell_window_end` is 18:00 and a single selected 18:00 window, assert that a rejected tomorrow-price comparison and a no-surplus result restore immediately at/after 18:00. Assert a manual no-action call before 18:00 leaves the current sell hour intact.

- [x] **Step 2: Run the focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -k "expired_sell_session or mid_session_no_action" -q`

Expected: primary-only decline paths return `no_action` without stopping the expired active sell.

- [x] **Step 3: Restore an expired session on every declined decision path.**

Before returning a no-action outcome for a fallback, early exit, or sell evaluation, check the active record's executing-hour end against the current instant. If the end has passed, call the shared restore path; if not, preserve the current hour. Do not gate this safety check on whether a Secondary window exists.

- [x] **Step 4: Run Evening Sell behavior tests and confirm GREEN.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -q`

Expected: rejected adjacent decisions restore, mid-session manual calls do not interrupt, and existing sale allocation/gates remain unchanged.

### Task 6: Reduce Sonar complexity and document the completed behavior (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Modify: `docs/superpowers/specs/2026-12-13-evening-sell-ranking-and-restore-design.md`
- Modify: `docs/EnergyOptimizer_Architecture.md`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Keep `_evaluate_sell() -> DecisionOutcome | SellRequest` and public `async_run_evening_sell()` unchanged.
- Do not add `NOSONAR`; reduce cognitive complexity through behavior-preserving focused helpers.

- [x] **Step 1: Run the behavior tests as the refactor baseline.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py tests/test_sell_restore.py -q`

- [x] **Step 2: Extract focused evaluation helpers until `_evaluate_sell` is below Sonar's cognitive-complexity threshold.**

Keep the fallback, Running From Grid gate, single-window path, A/B allocation, and active-session stop behavior covered by the existing and new tests. The Sonar target is cognitive complexity at most 15.

- [x] **Step 3: Update the design and changelog.**

Record selected-window Program SOC ownership and immediate restoration when a post-boundary continuation decision declines in the existing Evening Sell spec. Add a concise `[Unreleased]` `Fixed` entry for correct Program SOC targeting, completed-SOC re-sell baselines, manual overdue restores, rejected continuations, and serialized restore state.

- [x] **Step 4: Run the complete repository checks.**

Run: `./scripts/check.sh` inside WSL using Python 3.14.

Expected: formatting, lint, type checking, compile, all tests, glossary checks, and changed-line coverage pass; changed-code coverage remains at least 80%.

### Task 7: Restore the outgoing Program SOC at a contiguous program transition (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `tests/test_sell_restore.py`
- Modify: `docs/superpowers/specs/2026-12-13-evening-sell-ranking-and-restore-design.md`
- Modify: `docs/EnergyOptimizer_Architecture.md`

**Interfaces:**
- Keep the one-program `sell_restore` payload compatible; it tracks the program currently receiving the sell target.
- Keep Work Mode and Export Power unchanged when only the active Program SOC changes between adjacent sell hours.

- [x] **Step 1: Add a failing contiguous-program-transition test.**

Add `test_execute_sell_restores_previous_program_when_selected_program_changes`. Seed an active Program 3 restore baseline, execute the adjacent selected hour using Program 4, and assert Program 3 is returned to its baseline before Program 4 receives the sell target; assert the final restore payload tracks Program 4 and its pre-sale value.

- [x] **Step 2: Restore only the outgoing SOC program at the transition.**

Under the existing per-entry lock, when the same evening sell record moves to a different selected Program SOC and no completion-ownership marker applies, write the old program's saved baseline before replacing the record's entity/value with the new program's baseline. Do not restore Work Mode or Export Power at this transition.

- [x] **Step 3: Document the contiguous Program SOC transition.**

Add the behavior to the spec and update the inverter-control ownership table so the row covers Evening Sell writes/restores for the active selected Program SOC.

- [x] **Step 4: Run focused restore tests.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_charge_completion.py -q`

Expected: outgoing SOC baselines are restored at Program transitions and charge completion ownership remains unchanged.

### Task 8: Restore expired sells after setup or execution declines (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_sell_restore.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Add a base-strategy decline hook returning `DecisionOutcome | None`; non-evening strategies keep the default no-op.
- Evening Sell uses the existing `sell_window_end`-based helper; restore only after the active hour has ended.

- [x] **Step 1: Add failing setup and execution-decline tests.**

Add `test_expired_active_sell_restores_when_soc_setup_fails`, `test_expired_active_sell_restores_when_daily_export_budget_is_exhausted`, `test_expired_active_sell_restores_when_safety_soc_floor_prevents_sell`, and `test_new_sell_refreshes_restore_baseline_after_charge_completion_wins_lock`. Assert expired settings restore on each abort without inverter writes, and a first sell records the Program SOC value after a completion that held the shared lock.

- [x] **Step 2: Run the focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_decision_engine_evening_sell.py -k "expired_active_sell_restores or refreshes_restore_baseline_after_charge_completion_wins_lock" -q`

Expected: setup failures and `_execute_sell_locked()` no-action returns currently bypass the expired-session restore helper.

- [x] **Step 3: Route all declined sell paths through the expiration hook.**

Invoke the hook when setup/preparation fails, an early/evaluation outcome declines, or sell execution returns false. The Evening Sell override restores only if the active `sell_window_end` has passed; avoid accessing price/window fields that setup may not have populated. When a first sell establishes a record under the shared lock, refresh the selected Program SOC baseline there so a completion that won the lock cannot leave a stale pre-completion value.

- [x] **Step 4: Run focused decline-path tests.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_decision_engine_evening_sell.py -q`

### Task 9: Guard stale restore work and overdue legacy manual restores (complete)

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Test: `tests/test_sell_restore.py`
- Test: `tests/test_scheduled_actions.py`

**Interfaces:**
- Extend `async_reconcile_sell_restore_checkpoint()` with optional expected executing-hour end and schedule generation; stale queued work returns `False` without changing current state.
- Extend `async_handle_sell_restore()` with an optional `only_if_due_at` guard for scheduled listeners; manual safety restores remain unconditional.

- [x] **Step 1: Add failing stale-work and legacy-manual-recovery tests.**

Add `test_reconcile_ignores_stale_checkpoint_after_newer_sell`, `test_evening_restore_listener_ignores_later_checkpoint`, and `test_startup_overdue_legacy_manual_restore_is_not_moved_to_tomorrow`. Assert stale work cannot overwrite or consume a newer checkpoint, and a same-day manual restore whose saved hour has passed is executed immediately.

- [x] **Step 2: Run focused tests and confirm RED.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_scheduled_actions.py -k "stale_checkpoint or later_checkpoint or overdue_legacy_manual_restore" -q`

Expected: queued work currently applies to whichever record is active, listeners restore without checking the current checkpoint, and legacy dating moves a late manual checkpoint to tomorrow.

- [x] **Step 3: Validate restore identity under the shared lock.**

Pass the captured `sell_window_end` and current scheduler generation to reconciliation; ignore a queued task if the session moved or a newer ranking refresh superseded it. For clock listeners, restore only if the current checkpoint is due at the callback's time. For a legacy Evening Sell checkpoint in the valid `[12, 22]` saved-hour range, keep the timestamp's local date so an already-past manual checkpoint is overdue; retain next-day rollover for legacy overnight hours outside that range.

- [x] **Step 4: Run focused scheduler and restore tests.**

Run: `./.venv-wsl/bin/python -m pytest tests/test_sell_restore.py tests/test_scheduled_actions.py -q`

## Final Verification

- Run `git diff --check` and inspect the complete diff for accidental changes to Daily Export Budget, RFG pricing, A/B allocation, reserve, or Safety SOC Floor behavior.
- Run `./scripts/check.sh` in WSL again after Tasks 8–9. SonarCloud requires a new PR analysis to verify the issue count reaches zero; no push is authorized by this plan.
- Leave GitHub review comments and resolution state unchanged.

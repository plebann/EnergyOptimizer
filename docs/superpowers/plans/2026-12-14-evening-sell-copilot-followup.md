# Evening Sell Copilot Follow-up Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve the three new Copilot findings on PR #158 while preserving approved Evening Sell behavior.

**Architecture:** Revalidate the captured sell-hour identity under the existing per-entry restore lock. Route Running From Grid rejection through the expiration-aware outcome path, and remove only the legacy SOC-skip flag when updating an Evening Sell checkpoint.

**Tech Stack:** Python 3.14, Home Assistant, pytest with asyncio auto mode, Ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-14-evening-sell-copilot-followup-design.md`

## Global Constraints

- Keep executing-hour identity validation, due validation, and restore consumption in one shared per-entry lock acquisition.
- Preserve the current executing hour for a manual Running From Grid rejection before its end.
- Preserve `completion_owns_prog_soc` and the restore handler's actual pending-completion-time check.
- Do not alter Morning Sell or its `skip_prog_soc` behavior.
- Do not reply to or resolve the new Copilot threads without separate approval.

## Review Focus

- A queued expiry must not consume a newer session after waiting for the lock. Test with two different `sell_window_end` values and assert the newer restore remains intact.
- A Running From Grid price rejection during the active hour must not restore; after the executing hour ends, the expiration-aware path must still restore. Cover both times.
- Updating a legacy Evening Sell checkpoint must remove `skip_prog_soc` but retain `completion_owns_prog_soc`; verify both record fields and SOC restore ownership.

---

### Task 1: Revalidate expired session identity under the restore lock

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_sell_restore.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Produces: `async_handle_sell_restore(..., expected_sell_window_end: datetime | None = None) -> bool`; when provided, the handler checks under `morning_charge_lock` that the active Evening Sell record has the expected end and that this end is due before consuming it. `False` means no restore was consumed.
- Consumes: the active session's captured `sell_window_end` from `EveningSellStrategy._stop_expired_active_sell`.

- [ ] **Step 1: Add a failing lock-race test** `test_expiry_restore_does_not_consume_session_advanced_while_waiting_for_lock` in `tests/test_sell_restore.py`. Queue the expiry restore behind the shared lock, advance the active record's end, release the lock, and assert no restore writes occur and the newer record remains.
- [ ] **Step 2: Run the focused test** and verify it fails because expiry restore currently has no expected-session identity check.
- [ ] **Step 3: Add and pass `expected_sell_window_end`** through `async_handle_sell_restore` to a locked check of session identity and expiry; return whether a restore was consumed. Make `_stop_active_sell` return `DecisionOutcome | None`, and only return a `sell_restore` outcome if the matching restore was consumed.
- [ ] **Step 4: Run the lock-race test and existing expiration/restore tests** in `tests/test_sell_restore.py` and `tests/test_decision_engine_evening_sell.py`.

### Task 2: Keep active-hour Running From Grid rejections from restoring early

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Consumes: `_restore_expired_sell_or_return(outcome)` and the existing Running From Grid no-action outcome.

- [ ] **Step 1: Add a failing test** `test_manual_mid_session_running_from_grid_rejection_preserves_active_sell_hour`; make the price gate reject at 17:30 with an 18:00 executing-hour end and assert no restore occurs.
- [ ] **Step 2: Run it and verify** it fails because `_handle_running_from_grid_gate_failure` currently calls `_stop_active_sell` unconditionally whenever an active record exists.
- [ ] **Step 3: Route rejection through the expiration-aware helper** so it returns the no-action outcome before hour end and a restore outcome after hour end.
- [ ] **Step 4: Run the new test plus existing Running From Grid gate and adjacent-hour expiration tests** in `tests/test_decision_engine_evening_sell.py`.

### Task 3: Drop inherited legacy SOC-skip state on Evening Sell checkpoint updates

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Test: `tests/test_sell_restore.py`

**Interfaces:**
- Consumes: existing `completion_owns_prog_soc` marker and stored Evening Sell checkpoint fields.
- Produces: updated Evening Sell checkpoint without `skip_prog_soc`; all other restore ownership data remains intact.

- [ ] **Step 1: Add a failing test** `test_updating_evening_restore_removes_legacy_skip_prog_soc` with a legacy record containing `skip_prog_soc=True`; assert the updated record omits that key and preserves `completion_owns_prog_soc` when set.
- [ ] **Step 2: Run it and verify** it fails because the update currently copies the legacy key unchanged.
- [ ] **Step 3: Remove only `skip_prog_soc`** from the updated Evening Sell payload before persisting it; leave Morning Sell and completion ownership untouched.
- [ ] **Step 4: Run the new test and existing SOC completion-ownership tests** in `tests/test_sell_restore.py`.

### Task 4: Verify and publish

- [ ] **Step 1: Run `./scripts/check.sh` in WSL**; confirm tests, Ruff, mypy, compile, and changed-line coverage pass.
- [ ] **Step 2: Commit and push to the existing PR #158 branch** under the user's explicit instruction; add a factual PR summary comment after checks complete.
- [ ] **Step 3: Inspect fresh Copilot and SonarCloud results.** Leave the three inline review threads unresolved unless separately authorized to reply and resolve them.

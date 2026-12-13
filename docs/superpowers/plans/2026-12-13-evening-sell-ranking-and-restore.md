# Evening Sell Ranking and Restore Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:executing-plans` or `superpowers:subagent-driven-development` to implement this plan task-by-task. Every task has a test gate before implementation.

**Goal:** Select zero, one, or two eligible Evening Sell hours in `[12:00, 22:00)`, apply the Running From Grid buy-back price gate, and restore inverter settings between disconnected sell sessions.

**Architecture:** `MarketWindowResolver` remains the source of the Primary and optional Secondary Market Window. A charge-completion plan records only whether Running From Grid is active; each sell decision recomputes future average buy price. The sell-restore payload and scheduler represent the next end of a contiguous sell session, so gaps and restarts restore the inverter safely.

**Tech Stack:** Python 3.14, Home Assistant, `DataUpdateCoordinator`, `pytest` with asyncio auto mode, Ruff, and mypy.

**Spec:** `docs/superpowers/specs/2026-12-13-evening-sell-ranking-and-restore-design.md`

## Global Constraints

- Search full hourly candidates in local time within `[12:00, 22:00)` and exclude any candidate overlapping the resolved Day Buy Window.
- Zero candidates means no sale, one candidate means Primary only, and two or more candidates mean the top two prices as Primary and Secondary.
- Do not use the default 17:00 Market Window as a sell authorization when no price candidate exists; it may remain a forecast-only reference for other actions.
- While Running From Grid is active, calculate the average buy price in `[current selected sell window.end, 22:00)` from current price data; do not persist this average.
- The additional Running From Grid gate is the strict comparison `sell_price > average_future_buy_price * 1.2`; equality, an empty range, or incomplete future prices blocks that sell session.
- Do not use `η²` or `min_arbitrage_price` for the additional Running From Grid multiplier.
- Preserve existing Evening Sell A/B allocation, price/arbitrage and surplus branches, reserve, and Safety SOC Floor outside the new gate.
- Keep an already-started one-hour sell session running through its hour after a resolver refresh; at its end, continue only if the refreshed ranking has an adjacent selected hour, otherwise restore.
- Manual Evening Sell may run at any time if the day's ranking is non-empty; it uses the existing selected-window context and still obeys the no-candidate and Running From Grid guards.
- Persist the Running From Grid marker, but never persist the calculated future buy-price average.

## Review Focus

1. **No eligible sell price / zero eligible hours:** the fallback 17:00 window must not schedule or execute a sale. Pin in `tests/test_market_windows.py`, `tests/test_scheduled_actions.py`, and `tests/test_decision_engine_evening_sell.py`.
2. **Day Buy overlap and range boundaries:** a full-hour candidate overlapping Day Buy is excluded; 12:00–13:00 and 21:00–22:00 are in range, 22:00–23:00 is not. Pin in `tests/test_price_windows.py` and `tests/test_market_windows.py`.
3. **Running From Grid with unavailable future buy prices:** an empty future range or one incomplete hour fails closed; the 21:00–22:00 candidate therefore cannot pass this gate when the tariff-window end is 22:00. Pin in `tests/test_decision_engine_evening_sell.py`.
4. **Primary/Secondary chronological order differs from price rank:** nonconsecutive sessions restore after the earlier session; adjacent sessions do not. Pin in `tests/test_scheduled_actions.py` and `tests/test_sell_restore.py`.
5. **Pending charge completion and restart:** an intermediate restore returns the saved pre-session Program SOC, while a completion at or before the restore checkpoint keeps ownership of its Normal SOC Target. Pin in `tests/test_sell_restore.py` and `tests/test_charge_completion.py`.

---

## File Map

| File | Responsibility in this change |
|---|---|
| `custom_components/energy_optimizer/calculations/price_windows.py` | Rank zero/one/two eligible full-hour price candidates and filter an excluded interval. |
| `custom_components/energy_optimizer/market_windows.py` | Apply the 12:00–22:00 range and Day Buy exclusion to today's and tomorrow's Evening Sell rankings. |
| `custom_components/energy_optimizer/service_handlers/charge_completion.py` | Persist and expose the active Running From Grid marker without storing a buy-price average. |
| `custom_components/energy_optimizer/decision_engine/morning_charge.py` and `afternoon_charge.py` | Mark only charge-completion plans created for Running From Grid. |
| `custom_components/energy_optimizer/decision_engine/evening_sell.py` | Block empty rankings and apply the conditional 1.2 future-buy-price gate. |
| `custom_components/energy_optimizer/decision_engine/sell_base.py` | Persist the sell-session baseline and the next restore checkpoint. |
| `custom_components/energy_optimizer/service_handlers/sell_restore.py` | Restore inverter settings and recover a pending checkpoint after restart. |
| `custom_components/energy_optimizer/scheduler/action_scheduler.py` | Schedule sell starts and all contiguous-session restore checkpoints; reflect them in the schedule snapshot. |
| `custom_components/energy_optimizer/entities/sensors/pricing.py` | Keep the sell-window sensor unavailable for zero candidates and primary-only for one. |
| `tests/test_price_windows.py`, `tests/test_market_windows.py`, `tests/test_pricing_sensors.py` | Ranker, resolver, and sensor behavior. |
| `tests/test_charge_completion.py`, `tests/test_morning_running_from_grid.py`, `tests/test_afternoon_running_from_grid.py` | Running From Grid marker persistence and lifecycle. |
| `tests/test_decision_engine_evening_sell.py` | No-selection guard and price gate. |
| `tests/test_scheduled_actions.py`, `tests/test_sell_restore.py` | Session checkpoints, rescheduling, restoration, and startup recovery. |
| `docs/Evening_Peak_Sell_Action.md`, `docs/EnergyOptimizer_Architecture.md` | User-facing Evening Sell behavior and scheduler/restore documentation. |

This is one integrated plan: selection feeds the sell decision, and the sell decision determines its restore checkpoint. These pieces should not be split into independently shipped plans.

## Task 1: Rank Evening Sell candidates in the allowed range

**Files:**
- Modify: `custom_components/energy_optimizer/calculations/price_windows.py`
- Modify: `custom_components/energy_optimizer/market_windows.py`
- Test: `tests/test_price_windows.py`
- Test: `tests/test_market_windows.py`
- Test: `tests/test_pricing_sensors.py`

**Interfaces:**
- `RankedSellWindowResult.second_best_start_local` and `.second_best_price` become optional; `.second_window_gap_pct` remains optional.
- Extend `build_ranked_sell_window_result(..., allow_single_candidate: bool = False, excluded_window: tuple[datetime, datetime] | None = None) -> RankedSellWindowResult | None`.
- Extend the resolver's private `_ranked_sell(...)` path to forward `allow_single_candidate` and `excluded_window`.
- Keep `allow_single_candidate=False` for Morning Sell. Set it to `True` only for Evening Sell rankings, including tomorrow's display ranking.
- Pass `(day_buy.start, day_buy.end)` for today's Evening Sell and `(day_buy_next.start, day_buy_next.end)` for tomorrow's Evening Sell.
- Keep the existing default Primary Market Window when there are zero candidates as a non-sell reference. Later tasks must guard every sell entry point with `primary.is_fallback`.

- [ ] **Step 1: Add failing price-ranker tests**

Add `test_build_ranked_sell_window_result_returns_primary_only_when_enabled`,
`test_build_ranked_sell_window_result_excludes_candidates_overlapping_window`,
and `test_build_ranked_sell_window_result_still_requires_two_by_default` in
`tests/test_price_windows.py`. Assert that one candidate returns its hour and
price with both Secondary fields `None` only when enabled; candidates
intersecting `excluded_window` never rank; and the default call still returns
`None` for one candidate so Morning Sell behavior is unchanged.

```python
assert result is not None
assert result.best_start_local.hour == 18
assert result.second_best_start_local is None
assert result.second_best_price is None
```

- [ ] **Step 2: Run the ranker tests and verify they fail**

Run: `./.venv-wsl/bin/python -m pytest tests/test_price_windows.py -k ranked_sell -q`

Expected: the one-candidate result is `None`, and the new exclusion argument is not accepted.

- [ ] **Step 3: Implement optional Secondary selection and excluded-window filtering**

Update the result type, candidate extractor, and ranking builder. Exclude a
candidate when its one-hour interval overlaps the supplied Day Buy interval.
When one candidate remains, build Primary only if `allow_single_candidate` is
true. Preserve price-descending, earlier-hour tie-breaking for two or more.

- [ ] **Step 4: Add failing resolver and sensor tests**

In `tests/test_market_windows.py`, add tests for the evening `[12, 22)` range,
Day Buy exclusion, Primary-only selection, zero-candidate fallback reference,
and tomorrow's Day Buy exclusion. In `tests/test_pricing_sensors.py`, assert a
one-window result publishes only the Primary value and a fallback/zero result
is unavailable.

- [ ] **Step 5: Update the resolver and run targeted tests**

Set `EVENING_SELL_RANGE_HOURS = (12, 22)`, pass the resolved Day Buy interval
to the evening rankings only, and leave the Morning Sell range unchanged.
Run: `./.venv-wsl/bin/python -m pytest tests/test_price_windows.py tests/test_market_windows.py tests/test_pricing_sensors.py -q`

Expected: all targeted tests pass; the 17:00 default remains only a fallback reference for zero candidates.

- [ ] **Step 6: Commit Task 1**

```bash
git add -- custom_components/energy_optimizer/calculations/price_windows.py custom_components/energy_optimizer/market_windows.py tests/test_price_windows.py tests/test_market_windows.py tests/test_pricing_sensors.py
git commit -m "rank eligible evening sell windows"
```

## Task 2: Persist the Running From Grid marker

**Files:**
- Modify: `custom_components/energy_optimizer/service_handlers/charge_completion.py`
- Modify: `custom_components/energy_optimizer/decision_engine/morning_charge.py`
- Modify: `custom_components/energy_optimizer/decision_engine/afternoon_charge.py`
- Test: `tests/test_charge_completion.py`
- Test: `tests/test_morning_running_from_grid.py`
- Test: `tests/test_afternoon_running_from_grid.py`

**Interfaces:**
- Extend `async_schedule_charge_completion(..., running_from_grid: bool = False) -> None`.
- Persist the Boolean `running_from_grid` in the charge-completion plan; do not add `demand_window_price`, `average_future_buy_price`, or buy-price samples.
- Add `is_running_from_grid_active(hass: HomeAssistant, entry: ConfigEntry, now: datetime) -> bool` in `service_handlers/charge_completion.py`. It returns true only for a marked plan whose `window_start <= now < complete_at`.
- Completion retries and startup re-arming preserve the marker from the stored plan.

- [ ] **Step 1: Add failing marker persistence tests**

Add `test_schedule_completion_persists_running_from_grid_marker` and
`test_completion_retry_preserves_running_from_grid_marker` in
`tests/test_charge_completion.py`. Assert the stored and in-memory plan has
`running_from_grid is True`, retry preserves it, and no future buy-price
average is stored.

```python
assert plan["running_from_grid"] is True
assert "average_future_buy_price" not in plan
assert "demand_window_price" not in plan
```

- [ ] **Step 2: Run marker tests and verify they fail**

Run: `./.venv-wsl/bin/python -m pytest tests/test_charge_completion.py -k running_from_grid -q`

Expected: the schedule function rejects the new argument or the persisted plan lacks the marker.

- [ ] **Step 3: Store and preserve the marker through charge-plan lifecycle**

Add the `running_from_grid` parameter and plan field. Pass the current hold
state from Morning Charge and Afternoon Charge, including the early plan stored
before Program SOC writes. Ensure ordinary charge plans pass false, rollback
restores the previous marker, retries retain the marker, and startup recovery
re-arms it.

- [ ] **Step 4: Test active-plan detection and charge callers**

Add active/unexpired and completed/expired cases for
`is_running_from_grid_active`. Extend the Morning and Afternoon Running From
Grid tests to assert the completion plan is marked; assert normal charge plans
are not marked.

- [ ] **Step 5: Run charge-plan tests and commit Task 2**

Run: `./.venv-wsl/bin/python -m pytest tests/test_charge_completion.py tests/test_morning_running_from_grid.py tests/test_afternoon_running_from_grid.py -q`

Expected: all plan lifecycle, charge, and hold tests pass.

```bash
git add -- custom_components/energy_optimizer/service_handlers/charge_completion.py custom_components/energy_optimizer/decision_engine/morning_charge.py custom_components/energy_optimizer/decision_engine/afternoon_charge.py tests/test_charge_completion.py tests/test_morning_running_from_grid.py tests/test_afternoon_running_from_grid.py
git commit -m "persist running from grid plan state"
```

## Task 3: Guard Evening Sell and apply the Running From Grid price check

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/evening_sell.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- `EveningSellStrategy` uses `is_running_from_grid_active(...)` from Task 2.
- Keep the selected Primary/Secondary Market Window as the price/horizon context for manual calls; do not add a clock-time restriction to the manual service.
- The additional gate reads `get_buy_price_payload(...)` and calls `average_buy_price_between(..., start_local=current_window.end, end_local=22:00 local)` for each selected sell-hour context.

- [ ] **Step 1: Add failing no-selection and Running From Grid gate tests**

In `tests/test_decision_engine_evening_sell.py`, add:
- `test_evening_sell_does_not_sell_from_default_reference_when_no_candidates` — even if the existing missing-price surplus branch could sell, no inverter writes occur for a fallback Primary.
- `test_running_from_grid_gate_uses_buy_prices_after_selected_hour` — for a 17:00–18:00 selected window, average only prices in `[18:00, 22:00)`.
- `test_running_from_grid_gate_requires_sell_price_above_120_percent` — equality and lower values return no sale; a higher value proceeds to existing checks.
- `test_running_from_grid_gate_fails_closed_for_missing_or_incomplete_hours`.
- `test_evening_sell_without_running_from_grid_keeps_existing_price_flow`.
- `test_manual_evening_sell_outside_selected_clock_time_uses_selected_window_context`.

- [ ] **Step 2: Run the new Evening Sell tests and verify they fail**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -k "no_candidates or running_from_grid or manual_evening_sell_outside" -q`

Expected: fallback references can reach the old surplus path, and no conditional 1.2 gate is applied.

- [ ] **Step 3: Add the early no-selection guard and conditional price gate**

Before `_evaluate_sell()` can use the missing-price surplus fallback, return a
logged no-action result when `windows.evening_sell.primary.is_fallback` is true.
When an active Running From Grid plan exists, calculate the current-window
future average and allow the sell branch only when
`self.price > average_future_buy_price * ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER`.
Use the existing constant (1.2), fail closed on `None`, and stop an already
active sell immediately through `_stop_active_sell()` if this hour's gate fails.
Do not alter other Evening Sell gates.

- [ ] **Step 4: Run targeted Evening Sell regression tests**

Run: `./.venv-wsl/bin/python -m pytest tests/test_decision_engine_evening_sell.py -q`

Expected: new gate tests pass and existing A/B, reserve, price, surplus, and SOC-floor tests remain green.

- [ ] **Step 5: Commit Task 3**

```bash
git add -- custom_components/energy_optimizer/decision_engine/evening_sell.py tests/test_decision_engine_evening_sell.py
git commit -m "gate evening sell during running from grid"
```

## Task 4: Restore at session boundaries and adapt to refreshed rankings

**Files:**
- Modify: `custom_components/energy_optimizer/decision_engine/sell_base.py`
- Modify: `custom_components/energy_optimizer/scheduler/action_scheduler.py`
- Modify: `custom_components/energy_optimizer/service_handlers/sell_restore.py`
- Modify: `custom_components/energy_optimizer/service_handlers/charge_completion.py`
- Test: `tests/test_scheduled_actions.py`
- Test: `tests/test_sell_restore.py`
- Test: `tests/test_charge_completion.py`
- Test: `tests/test_decision_engine_evening_sell.py`

**Interfaces:**
- Add `ActionScheduler._evening_restore_times() -> tuple[datetime, ...]`, returning the end of each contiguous block of selected sell windows, plus the existing one-second restore offset.
- Track all Evening Sell restore-listener cancel callbacks in `self._evening_restore_listeners: list[Callable[[], None]]`.
- Persist `sell_window_end` and `restore_at` as ISO datetimes with the active sell-restore payload, so a resolver refresh can finish the current hour and recalculate the next checkpoint without changing the saved inverter baseline.
- Add `async_update_sell_restore_checkpoint(hass: HomeAssistant, entry: ConfigEntry, *, restore_at: datetime) -> None` to update the runtime and stored checkpoint while preserving the original baseline.
- Add `program_completion_at(hass: HomeAssistant, entry: ConfigEntry, prog_soc_entity: str) -> datetime | None`; return the earliest pending completion that owns that program. `sell_base` uses it to set SOC-restore precedence relative to `restore_at`.
- `async_check_pending_sell_restore()` prefers `restore_at` and falls back to legacy `restore_hour` for previously stored plans.
- Manual invocations keep their existing selected-window restore context; do not add a separate clock-time restriction or manual restore policy in this change.

- [ ] **Step 1: Add failing checkpoint and restore tests**

In `tests/test_scheduled_actions.py`, add tests asserting restore times for one
window (`17:00` → `18:00`), adjacent windows (`17:00`, `18:00` → `19:00`), and
separated windows (`17:00`, `20:00` → `18:00`, `21:00`). Add a resolver-refresh
test proving an active session is not restored immediately, but its checkpoint
moves to the current session end when no adjacent next window remains.

In `tests/test_sell_restore.py`, add tests that an intermediate restore writes
the saved Program SOC before a pending charge completion, while a restore at or
after that completion does not overwrite the completion's Normal SOC Target.
In `tests/test_charge_completion.py`, test `program_completion_at` with one
matching plan, no matching Program SOC, and multiple completion plans; it must
return the earliest matching completion. Add startup recovery coverage for a
persisted first-gap checkpoint, both with the new `restore_at` field and with a
legacy `restore_hour`-only payload.

- [ ] **Step 2: Run restore tests and verify they fail**

Run: `./.venv-wsl/bin/python -m pytest tests/test_scheduled_actions.py tests/test_sell_restore.py tests/test_charge_completion.py -k "evening or sell_restore or checkpoint or program_completion_at" -q`

Expected: the scheduler exposes one final restore only, and the restore payload has no current-session boundary for refresh recovery.

- [ ] **Step 3: Schedule restore checkpoints per contiguous block**

Compute chronological windows independently from Primary/Secondary price rank.
Register a restore after each block: one second after the first window when a
gap follows, then one second after the last window. Cancel/rebuild all Evening
Sell listeners on a ranking update. If a sell payload is active, finish its
stored current hour; continue only when the refreshed ranking has a window
starting at that boundary, otherwise update `restore_at` to that boundary plus
one second. When there are zero candidates, schedule no new sell or restore
action unless an already-active session still needs its end-of-hour restore.

- [ ] **Step 4: Restore the correct baseline and keep startup recovery aligned**

Store the active selected window end in the sell-restore payload and update only
its next checkpoint during refresh; never overwrite the initial work-mode,
Program SOC, or regulator baseline. Set `skip_prog_soc` only when the relevant
charge completion is due at or before `restore_at`. For an intermediate gap
restore before completion, restore the SOC saved before the sell session; if
the completion is due at or before the checkpoint, preserve its completed SOC
result.

- [ ] **Step 5: Update scheduled-action diagnostics and run targeted tests**

Represent an intermediate-gap restore and the final restore as separate
derived actions. Do not publish a 17:00 Evening Sell or restore when the
ranking is only a fallback reference. Run:

```bash
./.venv-wsl/bin/python -m pytest tests/test_scheduled_actions.py tests/test_sell_restore.py tests/test_charge_completion.py tests/test_decision_engine_evening_sell.py -q
```

Expected: adjacency, gaps, manual override context, ranking refresh, startup recovery, and charge-completion SOC ownership all pass.

- [ ] **Step 6: Commit Task 4**

```bash
git add -- custom_components/energy_optimizer/decision_engine/sell_base.py custom_components/energy_optimizer/scheduler/action_scheduler.py custom_components/energy_optimizer/service_handlers/sell_restore.py custom_components/energy_optimizer/service_handlers/charge_completion.py tests/test_scheduled_actions.py tests/test_sell_restore.py tests/test_charge_completion.py tests/test_decision_engine_evening_sell.py
git commit -m "restore evening sell between disconnected windows"
```

## Task 5: Update user-facing docs and run the complete verification suite

**Files:**
- Modify: `docs/Evening_Peak_Sell_Action.md`
- Modify: `docs/EnergyOptimizer_Architecture.md`
- Test: full `tests/` suite

- [ ] **Step 1: Update the Evening Sell action documentation**

Document `[12:00, 22:00)`, Day Buy exclusion, zero/one/two candidate behavior,
the conditional Running From Grid average-buy-price gate, and restoration
between nonconsecutive sessions. Keep the existing arbitrage, surplus, reserve,
and SOC-floor descriptions unchanged outside the new gate.

- [ ] **Step 2: Update the scheduler and restore architecture table**

Describe restore checkpoints after each contiguous sell block, the active
session's behavior during ranking refresh, and persisted startup recovery.

- [ ] **Step 3: Run formatting, lint, types, compilation, and all tests**

Run from the repository root in WSL/Linux with the project environment:

```bash
source .venv-wsl/bin/activate
ruff format --check .
ruff check .
mypy
python -m compileall -q custom_components tests
python -m pytest -q --cov=custom_components --cov-branch --cov-report=xml
```

Expected: every command exits 0. Fix only failures introduced by this plan; do
not reformat or refactor unrelated files.

- [ ] **Step 4: Commit Task 5**

```bash
git add -- docs/Evening_Peak_Sell_Action.md docs/EnergyOptimizer_Architecture.md
git commit -m "document evening sell selection and restores"
```

## Plan Self-Review

- **Spec coverage:** Tasks 1–5 cover candidate range/exclusion, zero/one/two
  selection, no default sale, RFG marker and live price gate, manual calls,
  gap/adjacent restoration, refresh behavior, SOC ownership, diagnostics, and
  docs.
- **Task interfaces:** Task 1 produces optional Secondary data and a fallback
  reference that later tasks treat as non-sell. Task 2 produces the active RFG
  marker queried by Task 3. Task 3 preserves the existing sale gates. Task 4
  consumes those outputs and owns restore checkpoints.
- **Review Focus:** Each failure class is pinned in the owning test task above.
- **Proportion:** The plan is split by independently testable ranking, charge
  state, sale decision, restore lifecycle, and documentation deliverables.


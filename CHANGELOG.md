# Changelog

All notable changes to Energy Optimizer will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Morning Sell and Evening Sell can now plan their export within a Daily Export Budget (ADR 0006). A new optional entity, `daily_grid_export_sensor` (config flow and options flow, PV forecast and load step), reports the energy exported to the grid so far today in kWh and must reset at local midnight. With a usable reading, Morning Sell plans to export at most `max(0, today's PV forecast - exported today)` and Evening Sell at most `max(0, PV produced today + remaining PV forecast - exported today)`; a PV value that cannot be read, or is negative or not finite, counts as 0 kWh. The budget applies before the DC discharge and export power limits, and with a usable reading it replaces Evening Sell's former clamp to today's PV production. It limits what a sell plans from what the meter has already counted; the integration neither checks nor enforces what the inverter actually exports, so a day's export can still exceed that day's PV energy. Without the entity, while the configured entity does not exist, or while its state is unknown, unavailable, not a number, negative or not finite, the budget is not applied and a sell behaves as before (a warning is logged when the entity is configured). An exhausted budget ends the run as `no_action` with the reason `Daily Export Budget exhausted: ...` and writes nothing to the inverter. Decision details gain `daily_pv_generation_kwh`, `daily_grid_exported_today_kwh`, `daily_pv_remaining_budget_kwh`, `daily_export_cap_applied` and `daily_export_cap_reduced`. Existing config entries need no migration.
- Morning Charge and Afternoon Charge no longer buy energy for consumption when it does not pay after the round-trip loss (ADR 0005). A decision with an energy gap compares its Buy Window price with the Demand Window Price, the plain average of the hourly buy prices over the decision's forecast horizon (Afternoon Charge: up to 22:00). When `buy price / η² >= Demand Window Price` (`battery_efficiency` is one-way; a 0.60 buy price at 90 % is blocked up to a demand price of 0.74), the purchase is skipped and the decision becomes `running_from_grid`: every program up to the end of the Demand Window holds the current battery SOC, so the house draws from the grid and the battery keeps its energy, and one completion at the end of the Demand Window returns the programs to their previous values. This covers a flat weekend tariff without detecting weekends. Arbitrage energy is still bought and held the same way, reported as `charge`. The gate is not applied when a price is missing or a program of the hold cannot be read. Morning Charge writes Program 3 and Afternoon Charge writes Program 5 for the hold, so their SOC entities must be configured for it to apply. A sell during the hold leaves its program at the sell target instead of restoring it. The Optimization History action code for the new decision type is `g`, and decision details gain `buy_window_price`, `demand_window_price`, `delivered_price` and `demand_price_gate`.

### Removed

- The hidden `price_sensor` fallback for Export Block Control is gone (#107). The config flow stopped offering `price_sensor`, but a value saved by an older version still enabled the action and fed it a price. Export Block Control now runs only when `sell_price_sensor` is configured; the config entry migration (version 8) deletes the stored `price_sensor` and logs a warning when no `sell_price_sensor` is set.
- Removed `tomorrow_price_sensor`, `today_load_sensor`, `pv_forecast_sensor` and `battery_capacity_entity` from the config and options flows (#107). No runtime code read them, so their values had no effect; the same migration deletes the stored values.

### Changed

- Evening Sell now restores immediately at startup when a recomputed checkpoint is already overdue, instead of waiting for that time of day on the next day.
- Evening Sell picks its reserve horizon by price (#109). When the sell window price exceeds 1.2 × the Night Buy Window price, the reserve runs to the Morning Charge start, or to the first earlier hour where `buy price + min_arbitrage_price < sell price`; that hour is searched from the start of the low tariff, and the extra `≤ 1.2 × Night Buy Window price` limit on it is gone. Otherwise the reserve runs to tomorrow's PV sufficiency hour, or, without PV sufficiency, to tomorrow's Day Buy Window start when the sell window price exceeds 1.2 × that window's price; if not, nothing is sold. Before, a run without a qualifying buy hour always kept the reserve until tomorrow's PV sufficiency and sold nothing without it.
- Evening Sell reads the low-tariff state from `high_tariff_end_hour_sensor` (next low-tariff start) and `high_tariff_start_hour_sensor` (next low-tariff end) to tell whether the low tariff is active and where the arbitrage hour search may start. A state with a full date and time is used as it is, which covers weekend and holiday tariffs without a special case; a bare hour means its next occurrence. Without both entities the high tariff is assumed active until 22:00.

- Every Market Window (Night Buy, Day Buy, Morning Sell, Evening Sell, Consume, High-Tariff) is now read from one immutable snapshot returned by the Market Window Resolver instead of being parsed back from the integration's own window sensors (epic #69, ADR 0003). Decisions, the scheduler and the window sensors read the same snapshot; a window that cannot be resolved becomes a Default Market Window with the same hours as before, and its source (plan, prices, config entity, default) is recorded in decision details and the scheduled-actions diagnostics. Sensor states and attributes and decision outcomes are unchanged. The old `resolve_*` window helpers, `get_internal_window_price` and `get_internal_sensor_entity_id` are removed.

- Removed the last reads of the external window sensors (`evening_max_price_*`, `evening_second_max_price_*`, `morning_max_price_*`, `tomorrow_morning_max_price_sensor`, `daytime_min_price_*`) from the Market Window Resolver (#81). Market Windows are computed only from the price entities; the config flow already stopped offering these entities on 2026-05-23. A Morning Sell, Evening Sell or Consume window whose prices are unavailable now becomes a Default Market Window instead of reading those entities, and `legacy_entity` is no longer a recorded window source. The keys left in older config entries are ignored.

- The Day Buy Window is now selected inside the low-tariff range read from `high_tariff_end_hour_sensor` (range start) and `high_tariff_start_hour_sensor` (range end) instead of the fixed 09:00-17:00 range. The selection rule is unchanged: the cheapest two consecutive full hours, grown by adjacent hours priced within 2% of the window average, never leaving the range; price ties pick the earlier start. An unavailable or invalid tariff sensor falls back to the 13:00-15:00 defaults with a warning; a range shorter than two hours (or inverted) produces no Day Buy Window: the sensor is `unavailable`, Afternoon Charge is not scheduled, and a manual Afternoon Charge run is skipped with a `no_action` outcome instead of charging at fallback hours. Known limitation: the plan for tomorrow is computed the day before with today's tariff hours, so when the tariff hours change at the turn of a month the first day's window may fall outside the new range.
- `sensor.<device>_day_buy_window` and `sensor.<device>_night_buy_window` publish an `is_active` attribute (`on` while the current local time is inside the window, start inclusive and end exclusive, otherwise `off`), mirroring `consume_window`. While the night plan executes (it stays in the next slot until the 06:01 rotation) `night_buy_window` shows that executing plan, so `is_active` reflects the charging window; otherwise it keeps showing the most recently completed plan. The attribute is recomputed on coordinator refresh (every 5 minutes), not on a timer, and the `*_next_window` sensors do not publish it.

- Morning Charge and Afternoon Charge now apply a fixed 1 percentage point safety margin to the calculated charge target SOC: the target is rounded up to a full percent, +1 point is added, and the result is capped at the configured `max_soc` (issue #56).

- Breaking change: renamed config keys `tariff_start_hour_sensor` and `tariff_end_hour_sensor` to `high_tariff_start_hour_sensor` and `high_tariff_end_hour_sensor`.
- Updated config flow translations, scheduler diagnostics, tests, and action documentation to use the new high-tariff naming.

- Breaking change: added `max_discharge_power` (kW, required in the `battery_params` step, default `0` = no limit). It clamps the per-run sell surplus to `max(0, P_dc × efficiency − window_demand)` (morning sell) or `max(0, P_dc × efficiency × duration − window_demand)` (evening sell); when the cap is at or below zero the run becomes `no_action`. The former `max_sell_energy` (kWh) option is removed; stored v3 entries drop the old key during entry migration (v3 → v4) with no automatic kWh → kW conversion.

- Charge completion now resets the grid charge current: at the end of the resolved buy window, if `grid_charge_current_entity` is configured it writes `0` A to that entity **before** restoring the program SOC to its minimum target. The two restore writes share the same retry path — on an inverter failure the persisted plan is kept and retried after about 5 minutes. Accepted limitations: when the program SOC was already at target (`no_action`) nothing is written and a previously set charge current is not reset; if the action registered no completion plan at all, the last written charge current lingers until the next successful charge write.

- Breaking change: renamed config key `charge_current_entity` to `grid_charge_current_entity` (constant `CONF_CHARGE_CURRENT_ENTITY` → `CONF_GRID_CHARGE_CURRENT_ENTITY`). Existing entries are migrated automatically (config entry v4 → v5) with the value carried over under the new key. External references to the old key (e.g. automations or scripts reading `entry.data["charge_current_entity"]`) must be updated to the new name.

- Breaking change: renamed the balancing charge-current cap key `max_charge_current_entity` to `charge_current_entity` (constant `CONF_MAX_CHARGE_CURRENT_ENTITY` → `CONF_CHARGE_CURRENT_ENTITY`), reusing the historical grid key name that is no longer in use since the v4 → v5 migration. Existing entries are migrated automatically (config entry v5 → v6) with the value carried over under the new key. External references to the old key (e.g. automations or scripts reading `entry.data["max_charge_current_entity"]`) must be updated to the new name.

### Fixed

- Evening Sell now fails closed when the Running From Grid buy-price average is invalid or non-finite, restores immediately when a recomputed checkpoint is overdue, and preserves SOC ownership for successful charge targets during partial retries.

- Evening Sell now records the executing window separately from its next restore checkpoint, re-arms legacy pending restores after restart, preserves charge-completion SOC ownership at the actual restore time, and keeps tomorrow's Day Buy exclusion and scheduled-restore diagnostics aligned with the selected calendar day and active checkpoint.

- Evening Sell now writes and restores the Program SOC active for each selected hour, returns an outgoing program to baseline when adjacent hours cross a Program boundary, rebases SOC ownership after a completed charge, re-arms restore scheduling after manual sells, and restores an ended session when the next-hour decision declines. Inverter writes and sell-restore state changes are serialized with charge completion.

- Morning Sell and Evening Sell now skip export when the required battery energy would take the battery below the Safety SOC Floor: the run becomes `no_action` with reason "insufficient battery energy above minimum SOC" — no inverter work mode, Program SOC, or regulator write is issued and no sell-restore plan is created (issue #57).

- The config flow and options flow now reject minimum/maximum SOC pairs with no whole percentage between them (e.g. minimum 95.4, maximum 95.5): the inverter can only write whole-percent Program SOC values, so such a configuration could never be satisfied and the charge target cap could silently fall below the Safety SOC Floor. Entries created before this validation may still persist such a pair; the integration now logs an error during entry setup and directs the user to correct the pair in the integration options.

### For Users

- Existing Energy Optimizer entries using the old tariff hour sensor fields must be reconfigured in the UI because this rename is intentionally not migrated automatically.
- Existing entries stored with `max_sell_energy` have that key removed on entry load; re-enter a DC power limit (kW) in the `battery_params` step if you previously used the energy clamp. Entries configured with `max_sell_energy_entity` should re-enter the equivalent limit as `max_discharge_power` (kW).
- To use the Daily Export Budget, go to the PV forecast and load step of the options and select, in the `Daily Grid Export Today` field, a sensor that reports the energy exported to the grid so far today in kWh and resets at local midnight; leave the field empty to apply no budget. A lifetime total or a value in Wh is still a valid number and is used as it is, so the budget is normally 0 and sells end as `no_action` (a Wh meter can let the day's first Morning Sell through before it has counted a few Wh). Evening Sell also needs `pv_production_sensor` or `pv_forecast_remaining`: with a meter configured and neither of them, its budget is 0.

## [1.0.0] - 2024-12-21

### Major Internal Refactorization

This release represents a major internal architecture refactorization following Home Assistant and HACS best practices. **100% backward compatible** - all existing functionality works identically.

### Changed

#### Architecture Improvements
- **Modular Structure**: Separated monolithic `__init__.py` (784 lines) into focused modules
  - `__init__.py`: 784 → 90 lines (88% reduction) - now contains only essential integration setup
  - `services.py`: ~600 lines - all 4 service handlers extracted
  - `helpers.py`: 135 lines - utility functions (e.g., `get_active_program_entity`)
  - `coordinator.py`: 56 lines - scaffolding for future use
  
#### Code Organization
- Extracted service handlers to dedicated `services.py` module:
  - `handle_calculate_charge_soc` - Battery charging optimization based on price
  - `handle_calculate_sell_energy` - Battery reserve and surplus calculation
  - `handle_estimate_heat_pump` - Heat pump consumption estimation
  - `handle_optimize_schedule` - Battery schedule optimization (3 scenarios)
  
- Extracted helper functions to `helpers.py`:
  - `get_active_program_entity` - Program-aware entity selection with time window logic
  
- Cleaned up imports and removed unused dependencies in `__init__.py`

#### Testing
- Fixed test imports to use new module structure
- All 48 tests validated (environment-specific socket issues not affecting functionality)
- Added 13 unit tests for `get_active_program_entity` covering edge cases

### Technical Details

#### HACS Compliance
- Follows Home Assistant custom component best practices
- Proper module separation for maintainability
- Clear separation of concerns (services, helpers, calculations)

#### Service Handler Architecture
- All service handlers maintain identical functionality
- Proper error handling and logging
- Sensor integration for state updates
- Notification support

#### Backward Compatibility
- **Zero breaking changes** - All existing configurations work without modification
- Service calls unchanged
- Sensor entities unchanged
- Configuration flow unchanged

### Development

#### Git Workflow
- Created feature branch: `refactor/coordinator-architecture`
- Tagged pre-refactor state: `v0.0.15-pre-refactor`
- Committed changes in phases for easy rollback if needed

#### Files Modified
- `custom_components/energy_optimizer/__init__.py` - Reduced from 784 to 90 lines
- `custom_components/energy_optimizer/services.py` - Created with ~600 lines
- `custom_components/energy_optimizer/helpers.py` - Created with 135 lines
- `tests/test_programs.py` - Updated imports to use helpers module
- `tests/test_helpers.py` - Added 13 new test cases

### For Users

This update requires no action from users. All functionality remains identical. The changes improve:
- Code maintainability for future development
- Easier debugging and troubleshooting
- Better adherence to Home Assistant standards
- Foundation for future features

---

## [0.0.16] - 2024-12-XX

### Previous Release
- Battery optimization features
- Service handlers for charging and scheduling
- Heat pump integration
- PV forecast support

---

## Earlier Versions

See [GitHub Releases](https://github.com/plebann/EnergyOptimizer/releases) for earlier version history.

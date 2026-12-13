# Energy Optimizer for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)
[![GitHub release](https://img.shields.io/github/release/plebann/EnergyOptimizer.svg)](https://github.com/plebann/EnergyOptimizer/releases)

Energy Optimizer is a Home Assistant custom integration focused on price-aware battery optimization with programmable SOC targets.

## What It Does

- Overnight handling: runs nightly at 21:59, ahead of a possible 22:00 charge start, and selects a mode based on PV forecast, balancing cadence, and battery state.
- Morning grid charge: plans a morning top-up to cover high-tariff demand when needed.
- Afternoon grid charge: plans an afternoon top-up to cover evening demand and optional arbitrage.
- Morning and evening peak sell: export battery surplus during the sell windows and restore the inverter settings afterwards.
- Solar charge block and export block control: checked hourly between sunrise and sunset, both driven by the sell price sensor.
- Arbitrage gates use a minimum **margin** (`sell_price - buy_reference_price`), not a raw sell-price floor.
- Consistent decision logging with sensors and notifications.

## Behavior Notes

- Notifications: decision outcomes are logged and can trigger notifications.
- Data sources: services rely on current Home Assistant states; ensure numeric sensors return valid values.

## What’s Included

- Platforms: Sensor, Binary Sensor, Number, Switch.
- Services: overnight_schedule, morning_grid_charge, afternoon_grid_charge, morning_peak_sell, evening_peak_sell, solar_charge_block.
- Sensors: battery, configuration, tracking, forecast helpers, and pricing window sensors.
- Pricing sensors include buy-window references used by arbitrage decisions, including `morning_sell_buy_reference`.

### Consume Window Sensors

The integration publishes two derived consume-window sensors:

- **Current day**: `sensor.<device>_consume_window`
- **Tomorrow**: `sensor.<device>_consume_window_tomorrow`

Both sensors publish the cheapest 8-quarter-hour (2-hour) sell-price window between 08:00 and 16:00 for their respective local day. When more than two hours in that range have a sell price of exactly zero, the window instead spans from the first zero-priced hour to the end of the last one.

- **Format**: `HH:MM-HH:MM` (e.g., `12:00-14:00`)
- **Attributes**: `price` with the rounded average sell price for the selected window in PLN/kWh; the current-day sensor also publishes `is_active` (`on` while the current local time is inside the window)
- **Source**: Reads hourly `prices_today` and `prices_tomorrow` data for the configured sell-price entity from shared coordinator state and expands each hour into 4 quarter-hours during selection
- **No window**: The affected sensor has no value (state `unknown`) when there is insufficient data to form a full 8-slot window, and its attributes are omitted in that state
- **Tie-break**: When multiple windows share the same total cost, the earliest window is selected
- **Isolation**: Ignores buy-price-only changes and keeps current-day and tomorrow payload updates isolated from each other
- **Update**: Recalculates automatically whenever the sell-price entity payload changes through the normal coordinator refresh path

## Configuration (UI-Only)

- Mandatory: a buy price sensor or a sell price sensor (at least one), battery SOC sensor, battery power sensor, battery capacity/voltage/efficiency, max charge current, max export power, min/max SOC, the grid charge current entity, and at least one program SOC entity. Programs 2 and 4 also need their start-time entity when their SOC entity is configured.
- Optional: further program SOC entities (up to 6) and start times for programs 1, 3, 5 and 6, PV forecast sensors, a daily grid export sensor (energy exported today in kWh, resetting at local midnight; limits what Morning Sell and Evening Sell may export when it reports a usable value), daily or windowed load sensors, high-tariff start/end hour sensors, work mode, charge/discharge current, export power and grid charge switch entities, export surplus and off-grid switches, BEV charging sensors, heat pump toggle with its forecast service, and balancing interval and PV threshold.
- Options flow: change the same settings after setup.

### Service Architecture

Service handlers in `custom_components/energy_optimizer/service_handlers/` are thin entry points; the decision logic lives in `custom_components/energy_optimizer/decision_engine/`:
- `morning_charge.py` - Morning grid charge
- `afternoon_charge.py` - Afternoon grid charge (short planning path with arbitrage support)
- `evening_behavior.py` - Overnight handling
- `morning_sell.py`, `evening_sell.py` - Peak sell
- `solar_charge_block.py`, `export_block_control.py` - Sell-price driven inverter blocks

### Sensor Platform

Base sensor class with coordinator integration:
- Battery monitoring sensors (reserve, space, capacity)
- Energy balance sensors (required energy, surplus)
- Heat pump estimation sensor
- Optimization tracking sensors (last balancing, history)

### Optimization History Format

`sensor.<device>_optimization_history` retains compact decision records for up to
14 days. The sensor also enforces a 14 KiB attribute budget, removing the oldest
records when necessary. Full diagnostics for the most recent decision remain in
the Last Optimization sensor.

Each history record uses these compact keys:

| Key | Meaning |
| --- | --- |
| `t` | Decision timestamp in local ISO 8601 format |
| `s` | Scenario: `mc` morning charge, `ac` afternoon charge, `ms` morning sell, `es` evening sell, `ot` other |
| `a` | Action: `c` charge, `g` running from grid, `e` secure energy, `s` sell, `n` no action, `r` sell restore, `o` other |
| `r` | Compact decision reason. Sell horizon: `arb` arbitrage, `pv` PV sufficiency, `db` day-buy boundary, `nb` night-buy boundary, `sf` static fallback, `sun` sunset, `n` normal. Otherwise: `completed`, `balancing`, `no_surplus`, `no_sufficiency`, `other` |
| `v` | Applied values: `s` target SOC, `c` charge current, `e` export power |
| `m` | Metrics: `g` charge gap, `n` needed reserve, `x` sell surplus, `q` required energy, `p` sell price, `b` arbitrage buy price, `m` arbitrage margin |
| `w` | Final decision horizons, each as `[purpose, start_hour, start_kind, end_hour, end_kind, ends_tomorrow]` |

The current purpose codes are `cr` (charge reserve) and `sr` (sell reserve).
Boundary codes are `nb_e` (night buy end), `nb_s` (night buy start), `db_s` (day buy start), `nb_t_s` (tomorrow night buy start), `next_h` (next full hour),
`day_e` (end of the current day), `pv_s` (PV sufficiency), `arb_b` (arbitrage buy hour), `tariff_e` (tariff end),
`sw_e` (sell window end), and `sunset` (sunset).

Last Optimization includes sell-target diagnostics when a sell decision is made:
`rt` is the target SOC before the minimum-SOC safeguard.

### Decision replay logs

For reproducible decision diagnostics, the integration emits JSON lines through
the `custom_components.energy_optimizer.decision_replay` logger:

- `ENERGY_OPTIMIZER_CONFIG_SNAPSHOT v1` is emitted once for each configuration
  revision. It contains decision settings and semantic aliases for configured
  entities.
- `ENERGY_OPTIMIZER_DECISION_REPLAY v1` is emitted for each completed decision.
  It references the configuration snapshot and contains only dynamic inputs
  read by the decision, its time/trigger, source revision, and expected result.

Configure that logger in the host/container logging setup to route it to a
dedicated rotating file. The integration does not create or manage log files
itself.

## Prerequisites

### Recommended Integrations

While Energy Optimizer can work with any compatible entities, these integrations are recommended:

1. **[ha-rce-pse](https://github.com/Lewa-Reka/ha-rce-pse)** - RCE electricity pricing
   - Provides: Current price, average price, price windows
   - Install from HACS

2. **[ha-solarman](https://github.com/davidrapan/ha-solarman)** - Inverter/battery control
   - Provides: Battery SOC, power, voltage, control entities
   - Install from HACS

3. **[Solcast Solar](https://github.com/BJReplay/ha-solcast-solar)** (Optional)
   - Provides: PV production forecasts
   - Install from HACS

### Key Design Principles

- **Separation of Concerns**: Service handlers, helpers, and calculations in dedicated modules
- **HACS Compliance**: Follows Home Assistant Custom Component best practices
- **Maintainability**: Focused modules grouped by layer (calculations, decision engine, controllers, scheduler)
- **Testability**: Unit tests covering edge cases and calculations
- **Extensibility**: Easy to add new services and sensors

## Installation

- HACS: add the repository as a custom integration and install.
- Manual: copy custom_components/energy_optimizer into your Home Assistant config and restart.

## Support

- Issues and requests: GitHub Issues.
- Updates: GitHub Releases.

## License

- MIT License (see LICENSE).
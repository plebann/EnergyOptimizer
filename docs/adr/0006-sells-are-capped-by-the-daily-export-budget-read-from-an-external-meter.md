# Sells are capped by the Daily Export Budget, read from an external meter that fails open

A day's export to the grid must not exceed the energy the PV system produced that day (the owner's rule for arbitrage sales, recorded in `docs/zasady_sterowania_magazynem.md`). Morning Sell and Evening Sell planned their export from the battery energy above the demand reserve plus forecast PV, so nothing tied their combined export to the day's PV energy, and energy bought from the grid could be sold. We decided that every sell is capped by the Daily Export Budget: the day's PV energy less the energy already exported today. Morning Sell counts the day's PV forecast as the PV energy, because production so far says little in the morning; Evening Sell counts the PV produced so far plus the remaining PV forecast. The energy already exported comes from an optional external sensor (`daily_grid_export_sensor`, kWh since local midnight), because the integration only plans a sale and cannot measure what the inverter exported. The cap lives in the shared sell execution path, so scheduled runs and service calls follow one rule, and it is applied before the DC discharge and export power limits. A budget of zero ends the run as `no_action` before any inverter write. Every run reads the meter again; no budget is cached. The rules are specified in `specs/007-daily-grid-export-cap/spec.md`.

The cap fails open. Without the sensor, while the configured entity does not exist, or while its state is unknown, unavailable, not a number, negative or not finite, the cap is skipped and the sell behaves as before, and Evening Sell keeps its former clamp to today's PV production. With a valid reading the new cap replaces that clamp instead of stacking on it, because stacking would never let the remaining forecast count. A PV value that cannot be read counts as 0 kWh, which can only make the budget smaller.

## Considered Options

- Fail closed (skip the sell) when the meter is unusable: rejected by the owner — a missing or flaky meter must not stop selling. The price is that without a working meter nothing holds the day's export to the day's PV energy.
- Estimate the exported energy from the sell commands or the decision history: rejected — a command to the inverter is not a measurement of what reached the grid.
- Cap each strategy on its own: rejected — two copies of one rule drift apart; the shared execution path guards scheduled runs and manual service calls alike.
- Publish an export meter of our own: rejected — the integration has no measurement to build it from.
- Treat an unreadable PV value as unknown and skip the cap: rejected — it would fail open on exactly the input that makes the budget unreliable; counting it as zero errs on the side of selling less.

## Consequences

- A configured meter with no PV production and no remaining-forecast sensor gives Evening Sell a budget of 0 kWh, so it never sells; the exhausted-budget reason names the numbers that produced it.
- A meter that reports a valid number of the wrong kind (a lifetime total, or Wh) is used as it is: the budget normally drops to 0 and sells end as `no_action`, with a Wh meter letting through only what runs before it has counted a few Wh. That fails closed by accident, not by design.
- The budget bounds what a sell plans, not what reaches the grid, and it reserves nothing for export that does not come from a sell (for example PV surplus exported in other inverter work modes): a Morning Sell sized to the full-day forecast leaves no room for it. The day's export can therefore still exceed the day's PV energy.
- Energy a sell has planned but the meter has not counted yet is invisible to the next run, so a run reacts only to export that already happened; each decision keeps its own export within the budget it saw.
- The budget does not rank the two Evening Sell windows: when the Secondary Market Window runs before the Primary Market Window it can use up the budget first. Whole-percent SOC targets can overshoot a very small remaining budget by up to one SOC percent, as with every other sell limit.
- An exhausted budget in the second Evening Sell window ends that run as `no_action` and does not stop a sell the first window started, like the other no-action exits of the shared sell path.
- The cap reads the raw PV sensor values, not the efficiency-adjusted or compensated PV that plans the sell.
- The sensor is trusted to report kWh since local midnight; nothing checks the unit or detects a lifetime counter, and the option text says so.

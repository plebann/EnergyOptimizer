# EnergyOptimizer Glossary

The domain language of EnergyOptimizer, a Home Assistant integration that decides when a home battery buys, holds and sells energy from market prices, PV forecasts and the inverter's six programs. Each term is defined here and nowhere else.

## Market windows

**Market Window**:
A time window chosen from energy market or tariff information for EnergyOptimizer decisions. Market Window is the umbrella term for buy windows, sell windows, midday price windows, and high-tariff windows.
_Avoid_: Time slot, price window (alone)

**Buy Window**:
A Market Window selected because buying energy during that window is favorable.
_Avoid_: Charge window, cheap window

**Sell Window**:
A Market Window selected because exporting energy during that window is favorable.
_Avoid_: Export window, peak window

**Morning Sell Window**:
A Sell Window selected from the morning price peak. EnergyOptimizer uses it as the morning export opportunity and as a reference point for later PV charging decisions.
_Avoid_: Morning peak slot

**Consume Window**:
A Market Window selected because consuming energy during that window is favorable, so EnergyOptimizer may enable or prioritize consumption-oriented behavior.
_Avoid_: Midday Sell Window, Midday Avoidance Window

**High-Tariff Window**:
A Market Window describing the high-tariff period that EnergyOptimizer plans around.
_Avoid_: Peak hours, expensive hours

**Night Buy Window**:
A Buy Window within 22:00-06:00, seeded from the cheapest two consecutive hours in that range, then grown outward one
boundary hour at a time on either side while each boundary hour's price stays within 10% of the window's current
average price (recomputed after every accepted hour). Expansion stops permanently on a side once its next boundary
hour exceeds the 10% threshold or falls outside 22:00-06:00; a Night Buy Window may end up spanning the full 8-hour
range. Morning Charge starts at the Night Buy Window's start hour and charges for its full (variable) duration.
_Avoid_: Night tariff window, Night window

**Day Buy Window**:
A Buy Window inside the low-tariff range that runs from the High-Tariff Window's end hour to its start hour (the
`high_tariff_end_hour_sensor` and `high_tariff_start_hour_sensor` values at planning time; 13:00-15:00 when a sensor is
unavailable). It is seeded from the cheapest two consecutive full hours in that range, then grown by adjacent hours
priced within 2% of the window average without leaving the range; price ties pick the earlier start. A range shorter
than two hours yields no Day Buy Window, and without one Afternoon Charge is skipped rather than run at fallback hours.
Afternoon Charge starts at the Day Buy Window's start and Afternoon Charge Completion happens at its end.
_Avoid_: Day window, G12 window, Program 4 window

**Low-Tariff Period**:
A stretch of time during which the low tariff applies, described by the start and the end of the next Low-Tariff
Period. They are read from the High-Tariff entities: the period starts where the high tariff ends
(`high_tariff_end_hour_sensor`) and ends where it starts (`high_tariff_start_hour_sensor`). A state with a full date
and time is used as it is; a bare hour means its next occurrence. When the start comes before the end the high tariff
is active now; when the end comes before the start a Low-Tariff Period is running. Weekends and public holidays are
simply long Low-Tariff Periods. Without both entities the high tariff is assumed active until 22:00 today.
_Avoid_: High-Tariff Window (the hour-of-day boundary pair the other actions take from the same entities)

**Ranked Market Window**:
A Market Window selected from an ordered set of candidate windows.
_Avoid_: Ranked slot

**Primary Market Window**:
The first selected Ranked Market Window.
_Avoid_: Best window, window A

**Secondary Market Window**:
The next selected Ranked Market Window after the Primary Market Window.
_Avoid_: Second-best window, window B

**Sell Window Ranking**:
The pair of a Primary Market Window and its optional Secondary Market Window that a sell decision chooses between.
In code this pair is the `RankedMarketWindow` type; a Default Market Window ranking has no Secondary Market Window.
_Avoid_: Ranked pair, window tuple

**Market Window Source**:
A source of information used to resolve a Market Window.
_Avoid_: Window origin

**Resolved Market Window**:
A Market Window that EnergyOptimizer can use for a decision.
_Avoid_: Known window

**Unavailable Market Window**:
A Market Window that cannot be resolved because the needed information is missing or unavailable.
_Avoid_: Missing window

**Unreliable Market Window**:
A Market Window that should not be used because the available information is invalid, duplicated, or contradictory.
_Avoid_: Bad window, broken window

**Default Market Window**:
A Resolved Market Window built from EnergyOptimizer's configured default hours because no Market Window Source could
supply one. It is always marked as a fallback so a decision can tell it apart from a window resolved from data.
_Avoid_: Fallback hour, default hour

**Market Window Resolver**:
The single place EnergyOptimizer asks which Resolved Market Window of each kind applies at a given moment. Decisions,
the scheduler and the window sensors all read the same answer; nothing reads a Market Window back from a sensor.
_Avoid_: Window helper, internal sensor lookup

**Morning Sell Buy Reference**:
The Market Window spanning the hour after the Morning Sell Window up to the end of the High-Tariff Window, priced at
the average buy price over that span. It is the Arbitrage Buy Reference for Morning Sell, because energy sold in the
morning peak is bought back during that span, not in the Night Buy Window.
_Avoid_: Night Buy Window (for Morning Sell), restore-hour buy price


## Prices and arbitrage

**Arbitrage Margin**:
The difference between a Sell Window's price and the price of its paired Arbitrage Buy Reference. EnergyOptimizer only
treats extra grid charging or a high-price sell as profitable arbitrage when this margin exceeds the configured
minimum threshold (`min_arbitrage_price`). The margin acts strictly as an on/off gate — it does not scale the
arbitrage energy volume, which remains capacity-derived.
_Avoid_: Spread, profit threshold

**Arbitrage Buy Reference**:
The Market Window whose price is used as the buy side of an Arbitrage Margin calculation. Morning Charge and Evening
Sell use the Night Buy Window; Morning Sell uses the Morning Sell Buy Reference; Afternoon Charge uses the Day Buy
Window. If the Arbitrage Buy Reference price is unavailable, the Arbitrage
Margin cannot be computed and the gate fails closed (no arbitrage / no high-price sell).
_Avoid_: Arbitrage buy price, reference hour

**Buy-Back Price Limit**:
A Buy Window's price multiplied by 1.2. Evening Sell sells energy it will buy back only when the Sell Window's price
exceeds this limit: the Night Buy Window's limit decides whether the reserve may end at the Morning Charge start, and
tomorrow's Day Buy Window's limit decides whether a day without PV sufficiency may sell at all. A Buy Window without a
price has no limit and the check fails closed.
_Avoid_: Rebuy limit

**Demand Window**:
The span whose forecast demand a Morning Charge or Afternoon Charge decision covers: the decision's forecast horizon.
For Morning Charge it runs from the end of the Night Buy Window to the Day Buy Window's start, or to the next Night Buy
Window's start in the extended horizon; for Afternoon Charge it runs from the Day Buy Window's start to the next Night
Buy Window's start. A Demand Window is not a Market Window: it is derived from the decision, not selected from prices.
_Avoid_: Consume Window, forecast window

**Demand Window Price**:
The plain average of the buy prices over the hours of a Demand Window. A charge decision compares it with its Buy
Window's price: buying for consumption pays only when `buy price / η²` is below the Demand Window Price, where η is the
one-way `battery_efficiency`. If either price is unavailable the comparison is skipped and the charge runs. An hour
with an incomplete set of quarter-hour prices makes the price unavailable. No decision averages hours after 22:00.
_Avoid_: Average price, consumption price

## Battery and state of charge

**Safety SOC Floor**:
The configured minimum battery state of charge that an EnergyOptimizer decision must preserve. `min_soc` is the default floor; `min_soc_pv` applies only when the decision confirms sufficient PV energy for the relevant horizon. For sell decisions the floor is also a feasibility boundary: a calculated target that would sell below it is refused as no action rather than converted into a valid sell.
_Avoid_: Program SOC safety level

**Charge Base**:
The effective state of charge from which EnergyOptimizer calculates the temporary Morning Charge target. When the battery SOC reported at decision time is below the current Safety SOC Floor, the Charge Base is the Safety SOC Floor; otherwise it equals the reported SOC.
_Avoid_: Virtual SOC, Clamped SOC

**Charge Target Safety Margin**:
The fixed percentage point (currently 1 point) added to a calculated charge target SOC after rounding it up, before the result is capped at the configured `max_soc`. It applies to the Morning Charge temporary program target and the Afternoon Charge Program 4 target; sell/discharge targets are unaffected.
_Avoid_: margin (forecast demand multiplier), Arbitrage Margin

**Normal SOC Target**:
A program's SOC value from before Morning Charge changed it, such as `min_soc` or a value Evening Behavior set. It is recorded per program when the Morning Charge Program Set is written, and the first record for a window is kept if Morning Charge runs again in the same window.
_Avoid_: Restored Program 2 SOC, Program 2 Normal SOC Target

**Battery preservation**:
The Evening Behavior mode that keeps a calculated morning reserve in the battery, by setting Program 1's SOC target to that reserve, when the night's reserve or the next day's PV would not cover the house. Energy above the reserve stays available.
_Avoid_: Freeze mode, night hold, overnight freeze

**Program SOC Update**:
A decision outcome that records an actual write to a program's SOC control, rather than a no-action result.
_Avoid_: SOC change reported as no action


## Inverter controls

**Program**:
One of the inverter's six time-of-day schedule slots, numbered 1 to 6, each with its own start time, SOC target and charging source. EnergyOptimizer steers the inverter by writing these slots.
_Avoid_: Time slot, schedule slot, Prog

**Grid Charge Current**:
The current, in amperes, at which the inverter charges the battery from the grid. It is written by Morning Charge and Afternoon Charge and belongs to whichever of them wrote it last.
_Avoid_: Charge current (alone, ambiguous with the maximum charge current)

**Morning Charge Program Set**:
The inverter programs whose active interval, from its start time up to the next program's start time, overlaps the Night Buy Window measured from the later of the decision time and the window's start. Morning Charge writes its temporary target to every program in the set and to no other program, and never changes any program's start time.
_Avoid_: Program 2 (as the only Morning Charge program)

**Solar Charge Block**:
A control action that temporarily prevents PV energy from charging the battery when exporting that PV energy is more valuable than storing it. Solar Charge Block is not a Forced Battery Discharge.
_Avoid_: PV block, charge freeze

**Forced Battery Discharge**:
A deliberate control action that lowers battery state of charge by selling or otherwise using energy already stored in the battery.
_Avoid_: Emptying the battery

**Export Block Control**:
The daytime action that, when the sell price is zero or negative, stops the house exporting PV. With enough forecast surplus it blocks export and goes off-grid when the inverter allows; otherwise it blocks export while keeping grid access. It restores normal operation when the price is positive, the energy balance is incomplete, or a charging vehicle absorbs the surplus.
_Avoid_: Export block, curtailment

**Maximum Charge Current**:
The inverter setting that caps the current at which the battery charges from any source. Solar Charge Block sets it to zero to hold PV out of the battery, and Balancing and Daytime Min Price Restore return it to its default.
_Avoid_: Charge current (alone, ambiguous with Grid Charge Current), charge limit

**Work Mode**:
The inverter setting that decides whether the house exports, such as Selling First or Export First, or only covers its own load, as in Zero Export to Load. Sells switch it to an export mode and Sell restore returns it.
_Avoid_: Inverter mode, operating mode

**Export Power**:
The inverter setting that limits the power exported to the grid, in watts. Morning Sell and Evening Sell raise it for a sell and Sell restore returns it.
_Avoid_: Export limit, grid power

**Discharge Current**:
The inverter setting that limits the current at which the battery discharges, in amperes. Morning Sell and Evening Sell set it for a sell and Sell restore returns it.
_Avoid_: Discharge limit, maximum discharge

**Export Block Switch**:
The inverter switch that Export Block Control turns off to stop export and turns back on at sunset or when the block is no longer needed.
_Avoid_: Export surplus switch, export toggle

## Charging

**Morning Charge**:
The action that starts at the Night Buy Window's start and buys grid energy to cover the demand until the Day Buy Window, writing a temporary SOC target to the Morning Charge Program Set.
_Avoid_: Night charge, Program 2 charge

**Afternoon Charge**:
The action that starts at the Day Buy Window's start and buys grid energy through Program 4 to cover the demand until the next Night Buy Window, plus optional arbitrage energy.
_Avoid_: Midday charge, daytime charge

**Charge Decision Type**:
The business classification of a Morning Charge or Afternoon Charge decision: `charge` for an effective energy gap
above the common 0.001 kWh epsilon, `running_from_grid` for such a gap whose purchase the Demand Window Price blocks
(see Running From Grid), `secure_energy` for a no-grid-charge decision that raises the program SOC above the
current SOC on an independent reserve signal (see Secure Energy), or `no_action` otherwise. Avoid technical write-oriented
labels such as `charge_scheduled`, `program_soc_updated`, and `program_settings_updated` for these decisions.
_Avoid_: Action type, charge outcome

**Secure Energy**:
A decision that sets the relevant inverter program SOC above the current battery SOC to preserve a calculated energy
reserve through its decision horizon, without scheduling grid charging. It requires an independent reserve signal at
an effective gap at or below the common 0.001 kWh epsilon. Morning Charge: the needed reserve exceeds the epsilon and
the target SOC is above the current SOC (the Charge Target Safety Margin may lift that target). Afternoon Charge: the
unrounded forecast peak SOC in the Day Buy Window, before rounding and the margin, exceeds the current SOC by more than
the epsilon in kWh, and the final written target, after the margin and the `max_soc` cap, is above the current SOC. A
target produced only by technical SOC rounding or a safety margin, with neither signal, is not
Secure Energy. At the end of the window it restores only the program SOC; it never changes the grid-charge current.
_Avoid_: Reserve charge, protective charge

**Running From Grid**:
A decision that replaces a charge for consumption when `buy price / η²` is not below the Demand Window Price. It writes
the current battery SOC to every program whose active interval overlaps the span from the decision time to the end of
the Demand Window, so the battery keeps its energy, the house draws from the grid and PV may still charge the battery.
At the end of the Demand Window each program returns to its Normal SOC Target. It applies only when the decision has an
energy gap; it does not gate arbitrage charging: arbitrage energy is still bought and held the same way, reported as
`charge`. When a program of that span cannot be read the charge runs as before. No hold lasts past 22:00, where Evening Behavior owns Programs 6, 1 and 2; Afternoon Charge holds Programs 4 and 5. A sell
during the hold leaves its program at the sell target instead of restoring it. See
`docs/adr/0005-charge-for-consumption-is-gated-by-the-round-trip-price.md`.
_Avoid_: Secure Energy (which raises the program SOC above the current SOC), discharge block

**Morning Charge Completion**:
The instant at the end of the resolved Night Buy Window when the temporary Morning Charge target no longer applies. Every program in the Morning Charge Program Set that does not already hold its Normal SOC Target is returned to it.
_Avoid_: Target SOC reached

**Afternoon Charge Completion**:
The instant at the end of the resolved Day Buy Window when Program 4 is set to the lower of the current battery SOC and `min_soc_pv`.
_Avoid_: Program 4 solar reset

**Charge completion plan**:
The stored record of a charge that is still waiting for its completion. A plan that holds programs names them with the Normal SOC Target each returns to, which tells later actions those programs are not theirs to restore; a plan without held programs only says when the charge ends.
_Avoid_: Restore plan, completion state

**Morning Charge Schedule Log**:
A concise record of a Morning Charge schedule change containing the Morning Charge Program Set, its target SOC and the resolved Night Buy Window start and end.
_Avoid_: Forecast and energy diagnostic log


## Selling

**Morning Sell**:
The action that sells battery energy above the demand reserve in the Morning Sell Window, through Program 3. It sells when the morning price beats the price of buying the energy back, when PV is sufficient, or when forecast PV surplus exceeds the battery's free space.
_Avoid_: Peak sale, morning peak sell

**Evening Sell**:
The action that sells battery energy in the one or two evening Sell Windows of the Sell Window Ranking, through Program 5, while keeping the reserve up to the Evening Sell Reserve Horizon.
_Avoid_: Evening peak sale, evening export

**Evening Sell Reserve Horizon**:
The hour up to which Evening Sell keeps energy in the battery; everything above that reserve is sold. Above the Night
Buy Window's Buy-Back Price Limit it is the Morning Charge start, shortened to the first hour whose buy price leaves
at least `min_arbitrage_price` of margin; that hour is searched from the Low-Tariff Period start (or from the end of
the Sell Window while a Low-Tariff Period is running). Otherwise it is tomorrow's PV sufficiency hour, or tomorrow's
Day Buy Window start when the price exceeds that window's Buy-Back Price Limit.
_Avoid_: Reserve hour, restore hour

**Daily Export Budget**:
The energy a sell may still export today without the day's grid export exceeding the day's PV energy: the PV energy of the day less the energy already exported today. Morning Sell counts the day's PV forecast as the PV energy; Evening Sell counts the PV produced so far plus the remaining PV forecast. Limiting a sell to it is called the cap. Without a usable reading of the energy exported today the budget is not applied. See `docs/adr/0006-sells-are-capped-by-the-daily-export-budget-read-from-an-external-meter.md`.
_Avoid_: Daily export limit

**Sell restore**:
The step one hour after a sell that returns the work mode, export power, discharge current and Program SOC to their normal values. A program held by a pending charge completion is left to that completion.
_Avoid_: Sell end, post-sell reset


## Evening and daytime housekeeping

**Evening Behavior**:
The action at 22:00 that decides how the battery is held overnight: Balancing, Battery preservation or a return to the normal SOC targets of Programs 6, 1 and 2.
_Avoid_: Evening action, 22:00 behavior

**Balancing**:
A full charge of the battery to the configured maximum SOC overnight, run at an interval of days when the next day's PV is too low to complete it. It is decided by Evening Behavior, sets Programs 6, 1 and 2 to that target and raises the maximum charge current.
_Avoid_: Full charge, calibration charge

**Program 4 solar reset**:
The action at Program 4's start, when that start is before the Day Buy Window and PV is forecast to charge the battery meanwhile, that lowers Program 4's SOC target to the lower of the current SOC and `min_soc_pv`.
_Avoid_: Program 4 restore, PV reset

**Daytime Min Price Restore**:
The action at the Consume Window's start that restores the maximum charge current and Zero Export to Load work mode after Solar Charge Block, so PV can charge the battery again.
_Avoid_: Midday restore, Min price restore

# Evening Sell Ranking and Restore Design

**Status:** Draft for approval
**Date:** 2026-12-13

## Intent

Select Evening Sell opportunities only from eligible hours between 12:00 and
22:00, avoid the Day Buy Window, and stop forced selling between selected hours
that are not consecutive. When Running From Grid is active, require an
additional price check against the buy prices that follow the current sell
hour. This prevents a default or stale sell hour from starting a sale and
ensures the inverter returns to its saved operating settings during gaps.

## Goals

- Search full hourly sell windows in local time within `[12:00, 22:00)` and
  exclude windows that overlap the resolved Day Buy Window.
- Select zero, one, or two hours:
  - zero candidates: no Evening Sell that day;
  - one candidate: use it as the Primary Market Window with no Secondary;
  - two or more candidates: select the two highest-priced eligible hours as
    Primary and Secondary, preserving current tie-breaking and A/B allocation.
- During active Running From Grid, recalculate the average buy price from the
  end of the current sell hour through the tariff-window end. Permit that
  session only when `sell_price > average_future_buy_price * 1.2`.
- If a later selected hour does not start immediately after the current sell
  hour, restore inverter settings at the end of the current session. Continue
  selling across consecutive selected hours without an intermediate restore.
- A manual Evening Sell call may run at any time if the day's ranking has at
  least one selected window. It retains the existing manual window context and
  still obeys the no-candidate and Running From Grid guards. The RFG buy-price
  range is based on that selected window's end, not the wall-clock call time.
- If a ranking refresh changes an already-running sale, let the current
  one-hour session finish; use the refreshed selection at its end to decide
  whether to continue immediately or restore.

## Non-goals

- Do not change Morning Sell's ranking range or Evening Sell's existing
  arbitrage, surplus, reserve, Safety SOC Floor, export-limit, or A/B allocation
  rules outside the additional Running From Grid gate.
- Do not persist the calculated future buy-price average. It is recalculated
  from the buy-price payload for each selected sell hour.
- Do not use battery efficiency (`η²`) or `min_arbitrage_price` as the new
  Running From Grid sell multiplier. The fixed multiplier is `1.2`.
- Do not add a user-configurable search range or multiplier.

## Constraints and Current Behavior

- `MarketWindowResolver` is the shared source for market windows used by
  decisions, sensors, and the scheduler. Candidate filtering belongs there so
  those consumers see the same selection.
- `build_ranked_sell_window_result()` currently requires at least two valid
  hourly candidates. With fewer candidates, the resolver falls back to the
  default 17:00 window, which can still be scheduled and can reach the
  surplus-sale path.
- The Evening Sell scheduler currently installs one restore after the later of
  the two selected hours. That leaves selling settings active through a gap.
- `sell_restore` records the inverter mode, program SOC, and sell regulator to
  restore. A charge-completion plan can also own Program 5 until its completion.
- `AfternoonCharge` currently uses a 22:00 Demand Window end. “End of tariff
  window” is therefore treated as 22:00 for this design; the future-price range
  is `[current_sell_window.end, 22:00)`.
- `Morning Sell` and `Afternoon Charge` also read the Evening Sell primary
  window as a price/hour reference. An empty sell selection must not break
  those non-sell calculations.

## Approaches

1. **Recalculate the future buy-price average at each selected sell hour and
   persist only the Running From Grid marker — chosen.** This uses prices for
   the hours after the current sale, applies the user's fixed `1.2` correction,
   and does not reuse a charge-time average that may now include past hours.
   Persisting the marker in the active charge-completion plan lets the sell
   decision identify Running From Grid after a restart without storing the
   price itself.
2. **Persist the charge-time Demand Window Price and reuse it during sales —
   rejected.** The user explicitly requires a fresh calculation starting after
   each sale hour.
3. **Infer Running From Grid from the latest decision log or inverter values —
   rejected.** A log entry can be stale, and inverter settings alone do not
   reliably distinguish a Running From Grid hold from other temporary program
   targets.

## Behavioral Design

### Candidate generation and ranking

- Read today's sell-price data from the existing configured source.
- A candidate is one valid full-hour window fully inside `[12:00, 22:00)` and
  with no overlap with the resolved Day Buy Window.
- Rank the eligible candidates by sell price, highest first; preserve the
  existing earlier-hour tie-break.
- Make the empty result explicit. It must not be converted into a selected
  Default Market Window at 17:00.
- If there is one candidate, return it as Primary with no Secondary. With two
  or more, return the top two.
- The Evening Sell sensor and schedule snapshot must reflect zero/one/two
  selected windows; do not publish or schedule 17:00 as a sell selection when
  there are no candidates.
- If another decision needs the current default Evening Sell hour solely as a
  forecast reference, it may retain that reference explicitly, but it must not
  grant permission or a scheduled time to sell.

### Per-hour sell decision

For each selected Evening Sell hour:

1. Check whether a persisted, unexpired charge-completion plan marks the
   current state as Running From Grid. Both Morning Charge and Afternoon
   Charge can produce that state; only the marker is persisted, not a price.
2. If Running From Grid is inactive, use the existing Evening Sell decision
   flow unchanged.
3. If Running From Grid is active, calculate the average buy price over full
   hours in `[current_sell_window.end, 22:00)`, using the current buy-price
   payload. Use the existing hourly-price validation: one price at `:00` or
   all four quarter-hour samples per hour; an incomplete hour makes the average
   unavailable.
4. Permit the session only when the current sell price is strictly greater
   than `1.2 * average_future_buy_price`. Equality fails. If the range is empty
   or the average is unavailable, fail closed and do not start a sale.
5. If the gate fails while a previous consecutive session is still active,
   stop that session immediately through the shared sell-restore path.
6. If the new gate passes, continue through the existing Evening Sell price,
   surplus/arbitrage, reserve, and Safety SOC Floor rules. The new gate is
   additional; it does not replace those rules.
7. Scheduled runs start at selected window times. A manual run is not restricted
   to a selected window's clock time; when a ranking exists, it uses the
   existing manual window's price and horizon context, not the wall-clock hour
   of the call, and still passes the same decision guards.
8. Select the Program SOC entity active at the selected sell window's start.
   Write that entity and persist its pre-sale value so the matching target is
   restored. If a completed charge owns the pending SOC record and another sell
   starts, capture the newly selected program's current value and clear the
   stale completion-ownership marker.

### Sessions and restoration

- Sort the selected Primary and Secondary hours chronologically for scheduling
  while preserving their price rank for A/B allocation.
- If the next selected hour starts exactly when the current hour ends, do not
  restore between them. Apply the existing A/B allocation and evaluate the
  next hour's gates at its start.
- If adjacent selected hours use different active Program SOC entities, restore
  the outgoing program to its saved baseline before applying the new program's
  sell target. Keep Work Mode and Export Power in sell mode; this is program
  cleanup, not a full session restore. The pending restore record then tracks
  the new program and its own pre-sale baseline.
- If the next selected hour is later, restore immediately after the earlier
  session ends, before the gap. Restore again after the last session.
- For one selected hour, restore after that hour.
- At the next-hour decision, if the previous executing hour has ended and any
  sell guard declines to sell, restore immediately rather than retaining the
  previous sell target through the declined hour. A manual no-action call before
  the executing hour ends does not interrupt that hour.
- A resolver refresh never interrupts an already-started one-hour sell
  session. At that session's end, use the refreshed ranking: continue only if
  it contains a selected window starting immediately at that boundary;
  otherwise restore. Do not retain a stale restore time that would leave the
  inverter in sell mode through a newly unselected gap.
- Restore the saved work mode, the Program SOC captured before that session,
  and the previous sell regulator/export limit. If a charge-completion plan is
  still pending, an intermediate gap restore returns the value saved before
  the sell session; the charge completion remains responsible for its own
  Normal SOC Target at completion. A sell restore at or after completion must
  not overwrite the charge completion's SOC result.
- Persist the next required `restore_hour`, not merely the last selected
  window's end, so startup recovery restores an interrupted session during a
  gap. A later selected session captures a fresh baseline after the earlier
  restore.

## Failure and Edge Cases

- Zero eligible candidates means no sale, including a manual invocation; no
  17:00 sell fallback.
- One eligible candidate means one sell session and one final restore.
- Missing or incomplete future buy prices while Running From Grid is active
  means the extra price gate fails closed.
- If the only selected hour is 21:00–22:00, its future-price range is empty
  under the 22:00 tariff-end assumption, so the additional Running From Grid
  gate does not permit a sale.
- If the RFG gate rejects a later hour in a consecutive pair while the first
  session is still active, restore immediately rather than leaving the first
  session's settings active.
- If a refresh removes the current selected hour after its sale has started,
  finish that hour, then restore unless the refreshed ranking has an adjacent
  next session.
- If no candidate is selected, other strategies may still use an explicit
  fallback price/hour for forecast calculations, but that fallback is never a
  sell authorization.

## Verification

Add or update tests to cover:

- Filtering to `[12:00, 22:00)` and excluding Day Buy overlap.
- Zero, one, and multiple eligible candidates, including the absence of the
  17:00 sell fallback.
- The Evening Sell sensor, scheduler, and manual strategy path for each
  candidate count.
- Manual invocation outside a selected hour when a ranking exists, and manual
  invocation with zero candidates.
- The RFG-only price gate: average range starts at the end of the current
  sell hour; the strict `sell_price > average * 1.2` boundary; missing or
  incomplete prices; and unchanged behavior when RFG is inactive.
- A persisted Running From Grid marker with no persisted future-price average,
  including recovery after restart.
- Consecutive versus nonconsecutive sessions, gate failure in a second
  consecutive hour, each restore target, and restart during a gap.
- Adjacent selected hours that cross a Program SOC start time restore the
  outgoing program at the boundary and restore the active program at block end.
- Program SOC restoration before a pending charge completion and protection
  against overwriting the charge completion's target at or after its due time.

## Remaining Builder Calls

- Choose the smallest explicit model for an empty Evening Sell selection while
  retaining a separate forecast-only fallback where existing Morning Sell or
  Afternoon Charge calculations require it.
- Attach the Running From Grid marker to the charge-completion plan lifecycle
  without adding the computed future-price average to persistent storage.
- Keep scheduler diagnostics and sensor availability consistent with the
  selected zero/one/two windows.

## Human Decisions Captured

- Manual Evening Sell may start at any time when at least one selected window
  exists; it is not restricted to the scheduled hour.
- A resolver refresh does not cancel an active one-hour session. Finish it,
  then continue only if the refreshed ranking selects the immediately
  consecutive next hour; otherwise restore.

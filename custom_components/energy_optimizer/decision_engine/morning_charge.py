"""Morning grid charge decision logic."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..calculations.battery import (
    calculate_battery_reserve,
    soc_to_kwh,
)
from ..calculations.energy import (
    calculate_needed_reserve,
    calculate_needed_reserve_sufficiency,
)
from ..calculations.price_windows import average_buy_price_between
from ..const import (
    CONF_ENABLE_HEAT_PUMP,
    CONF_GRID_CHARGE_CURRENT_ENTITY,
    CONF_MIN_ARBITRAGE_PRICE,
    CONF_MIN_SOC,
    CONF_PROG1_SOC_ENTITY,
    CONF_PROG1_TIME_START_ENTITY,
    CONF_PROG2_SOC_ENTITY,
    CONF_PROG2_TIME_START_ENTITY,
    CONF_PROG3_SOC_ENTITY,
    CONF_PROG3_TIME_START_ENTITY,
    CONF_PROG4_SOC_ENTITY,
    CONF_PROG4_TIME_START_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    CONF_PROG5_TIME_START_ENTITY,
    CONF_PROG6_SOC_ENTITY,
    CONF_PROG6_TIME_START_ENTITY,
    CONF_PV_FORECAST_REMAINING,
    CONF_PV_FORECAST_TOMORROW,
    EVENING_BEHAVIOR_PREPARE_HOUR,
    EVENING_BEHAVIOR_PREPARE_MINUTE,
    NIGHT_BUY_WINDOW_START_HOUR,
)
from ..controllers.inverter import (
    set_charge_current,
    set_program_soc,
)
from ..decision_engine.common import (
    GAP_EPSILON_KWH,
    BatteryConfig,
    ChargeAction,
    EnergyBalance,
    ForecastData,
    SufficiencyResult,
    _compute_arbitrage_from_cap,
    build_forecast_hour_window,
    build_morning_charge_outcome,
    build_no_action_outcome,
    calculate_target_soc_from_needed_reserve,
    compute_sufficiency,
    get_required_prog2_soc_state,
    mark_running_from_grid,
    mark_secure_energy,
    resolve_arbitrage_margin_gate,
    resolve_demand_price_gate,
    resolve_entry,
)
from ..helpers import (
    get_buy_price_payload,
    get_float_state_info,
    is_balancing_ongoing,
    set_balancing_ongoing,
)
from ..market_windows import MarketWindows
from ..service_handlers.charge_completion import (
    async_clear_charge_completion,
    async_load_charge_completion_plan,
    async_schedule_charge_completion,
    async_take_charge_current,
    get_charge_completion_plan,
    morning_charge_lock,
    plan_restore_targets,
)
from ..utils.decision_dump import active_decision_audit
from ..utils.logging import DecisionOutcome, log_decision_unified
from ..utils.programs import programs_overlapping_window
from ..utils.time_window import build_hour_window
from .charge_base import BaseChargeStrategy

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_PRICE_EQUALITY_TOLERANCE = 0.001

_PROGRAM_CONFIG: dict[int, tuple[str, str]] = {
    1: (CONF_PROG1_SOC_ENTITY, CONF_PROG1_TIME_START_ENTITY),
    2: (CONF_PROG2_SOC_ENTITY, CONF_PROG2_TIME_START_ENTITY),
    3: (CONF_PROG3_SOC_ENTITY, CONF_PROG3_TIME_START_ENTITY),
    4: (CONF_PROG4_SOC_ENTITY, CONF_PROG4_TIME_START_ENTITY),
    5: (CONF_PROG5_SOC_ENTITY, CONF_PROG5_TIME_START_ENTITY),
    6: (CONF_PROG6_SOC_ENTITY, CONF_PROG6_TIME_START_ENTITY),
}
# Programs Morning Charge may write; every one must be fully configured.
_MORNING_PROGRAMS = (6, 1, 2)


@dataclass(frozen=True)
class _ProgramTarget:
    """A program Morning Charge may write and the SOC it holds now."""

    number: int
    soc_entity: str
    value: float


class MorningChargeStrategy(BaseChargeStrategy):
    """Morning charge strategy using BaseChargeStrategy template flow."""

    _program_set: tuple[_ProgramTarget, ...] = ()
    _written_programs: tuple[_ProgramTarget, ...] = ()
    _validated_program_set: tuple[_ProgramTarget, ...] | None = None
    _baselines_persisted: bool = False
    _recorded_before: dict[str, float] = {}
    _recorded_plan: dict[str, Any] | None = None
    _recorded_running_from_grid: bool = False
    _persisted_targets: dict[str, float] = {}
    _running_from_grid: bool = False
    _charge_current_on: bool = False
    _demand_window_end: datetime | None = None
    _demand_gate_details: dict[str, float | str | None] = {}

    @property
    def scenario_name(self) -> str:
        """Scenario display name."""
        return "Morning Grid Charge"

    def _get_prog_soc_state(self) -> tuple[str, float] | None:
        """Resolve morning Program 2 SOC state."""
        return get_required_prog2_soc_state(self.hass, self.config)

    def _resolve_forecast_params(self) -> tuple[int, int, dict[str, object]]:
        """Resolve morning forecast time window and kwargs."""
        night = self.windows.night_buy
        day_buy = self.windows.day_buy_for(night.plan_date) or self.windows.day_buy
        end_datetime = None if night.is_fallback else night.end
        forecast_kwargs: dict[str, object] = {
            "compensate": False,
            "use_morning_pv_fallback": True,
        }
        if end_datetime is not None:
            forecast_kwargs["start_at"] = end_datetime
        self._price_comparison = _resolve_morning_price_comparison(self.windows)
        self._extended_horizon = self._price_comparison["relation"] == "night_lower"
        self._extended_horizon_fallback = False
        next_night_start = None
        if self._extended_horizon and end_datetime is not None:
            next_night_start = self.windows.night_buy_after.start

        if next_night_start is not None:
            self._next_night_start = next_night_start
            return (
                night.end_hour,
                next_night_start.hour,
                {
                    **forecast_kwargs,
                    "end_at": next_night_start,
                },
            )
        return (
            night.end_hour,
            day_buy.start_hour_or(self.windows.high_tariff_end.hour),
            forecast_kwargs,
        )

    async def _check_early_exit(self) -> bool:
        """Stop run when balancing is in progress."""
        if not is_balancing_ongoing(self.hass, self.entry.entry_id):
            return False

        set_balancing_ongoing(self.hass, self.entry.entry_id, ongoing=False)
        outcome = _build_balancing_ongoing_outcome()
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )
        return True

    def _post_forecast_setup(self) -> None:
        """Compute sufficiency and morning arbitrage after shared forecast gathering."""
        if self._extended_horizon and not self._extended_horizon_fallback:
            pv_forecast = self.forecasts.morning_pv_forecast
            if pv_forecast is None or pv_forecast.status != "valid_hourly":
                self._extended_horizon_fallback = True
            elif (
                self.forecasts.start_at is not None
                and self.forecasts.end_at is not None
                and (self.forecasts.end_at - self.forecasts.start_at).total_seconds()
                >= 24 * 3600
            ):
                # The current PV parser is day-scoped. Do not reuse the first
                # calendar day's hourly values for a second calendar day.
                self._extended_horizon_fallback = True
            elif self.config.get(CONF_ENABLE_HEAT_PUMP):
                expected_hours = set(
                    build_forecast_hour_window(
                        self.forecasts.start_hour,
                        self.forecasts.end_hour,
                        start_at=self.forecasts.start_at,
                        end_at=self.forecasts.end_at,
                    )
                )
                if set(self.forecasts.heat_pump_hourly) != expected_hours:
                    self._extended_horizon_fallback = True
        self._sufficiency = compute_sufficiency(self.forecasts)
        if self._sufficiency.required_kwh <= 0.0:
            _LOGGER.info("Required morning energy is zero or negative")
            self._sufficiency = SufficiencyResult(
                required_kwh=0.0,
                required_sufficiency_kwh=self._sufficiency.required_sufficiency_kwh,
                pv_sufficiency_kwh=self._sufficiency.pv_sufficiency_kwh,
                sufficiency_hour=self._sufficiency.sufficiency_hour,
                sufficiency_reached=self._sufficiency.sufficiency_reached,
            )
        self._arbitrage_kwh, self._arbitrage_details = _calculate_morning_arbitrage_kwh(
            self.hass,
            self.config,
            windows=self.windows,
            forecasts=self.forecasts,
            bc=self.bc,
            current_soc=self.current_soc,
            required_kwh=self._sufficiency.required_kwh,
        )

    def _resolve_charge_time_hours(self) -> float:
        """Use the resolved night buy window duration for charge-current sizing."""
        night = self.windows.night_buy
        if night.is_fallback:
            return 2.0
        if night.contains(self.windows.now):
            return max(
                (
                    dt_util.as_utc(night.end) - dt_util.as_utc(self.windows.now)
                ).total_seconds()
                / 3600,
                0.0,
            )
        return night.duration_hours

    def _resolve_target_floor(self) -> float:
        """Floor at min_soc_pv once morning sufficiency is reached, else min_soc."""
        if self._sufficiency.sufficiency_reached:
            return self.bc.min_soc_pv
        return self.bc.min_soc

    def _resolve_completion_window(self) -> tuple[datetime, datetime]:
        """Return the span whose programs this run writes and later restores.

        The Night Buy Window, extended to the end of the Demand Window while
        Running From Grid.
        """
        night = self.windows.night_buy
        if self._running_from_grid and self._demand_window_end is not None:
            return night.start, self._demand_window_end
        return night.start, night.end

    def _demand_window_blocks_purchase(self) -> bool:
        """Apply the Demand Window Price gate to this run's Night Buy Window."""
        night = self.windows.night_buy
        end = self.forecasts.end_at
        if end is None:
            end = night.end.replace(hour=self.forecasts.end_hour % 24)
            if end <= night.end:
                end += timedelta(days=1)
        # Evening Behavior owns Programs 6, 1 and 2 from 22:00: an extended
        # horizon is not priced past it, and its hold ends just before Evening
        # Behavior runs, so the completion cannot overwrite what that writes.
        evening = night.end.replace(
            hour=NIGHT_BUY_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
        )
        if evening <= night.end:
            evening += timedelta(days=1)
        end = min(end, evening)
        self._demand_window_end = min(
            end,
            evening.replace(
                hour=EVENING_BEHAVIOR_PREPARE_HOUR,
                minute=EVENING_BEHAVIOR_PREPARE_MINUTE,
            ),
        )
        prices = get_buy_price_payload(
            self.hass, self.config, entry_id=self.entry.entry_id
        )
        demand_price = (
            average_buy_price_between(prices, start_local=night.end, end_local=end)
            if prices
            else None
        )
        blocked, self._demand_gate_details = resolve_demand_price_gate(
            night.price, demand_price, self.bc.efficiency
        )
        return blocked

    def _hold_is_writable(self) -> bool:
        """Return whether every program up to the Demand Window end can be held.

        A program that cannot be written would let the battery drain there, and
        a program without a readable start would hide inside its neighbour's
        interval, so either one rejects the hold.
        """
        starts: list[tuple[int, time]] = []
        writable: set[int] = set()
        for number, (soc_key, time_key) in _PROGRAM_CONFIG.items():
            read = self._read_program(number, soc_key, time_key)
            if isinstance(read, str):
                return True  # the run reports this failure itself
            if read is None:
                return False
            start, target = read
            starts.append((number, start))
            if target is not None:
                writable.add(number)
        window_start, window_end = self._resolve_completion_window()
        return all(
            number in writable
            for number in programs_overlapping_window(
                starts,
                window_start=window_start,
                window_end=window_end,
                now=self.windows.now,
            )
        )

    def _current_program_start_time(self, entity_id: str) -> time | None:
        """Read the configured Program 2 start-time control."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        parsed = dt_util.parse_time(str(state.state))
        if parsed is not None:
            return parsed.replace(microsecond=0)
        parsed_dt = dt_util.parse_datetime(str(state.state))
        return (
            parsed_dt.time().replace(microsecond=0) if parsed_dt is not None else None
        )

    def _program_numbers(self) -> list[int]:
        """Return the numbers of the programs in the Morning Charge Program Set."""
        return [program.number for program in self._program_set]

    def _read_program(
        self, number: int, soc_key: str, time_key: str
    ) -> str | tuple[time, _ProgramTarget | None] | None:
        """Read one program: a failure reason, its start (and target), or None to skip.

        Writable programs need both controls; any other program only needs a
        readable start time to bound its neighbours' intervals.
        """
        required = number in _MORNING_PROGRAMS
        writable = required or self._running_from_grid
        soc_entity = self.config.get(soc_key)
        time_entity = self.config.get(time_key)
        if not time_entity or (required and not soc_entity):
            if required:
                return f"Program {number} SOC or start-time control not configured"
            return None
        start = self._current_program_start_time(str(time_entity))
        if start is None:
            if required:
                return f"Program {number} start-time control unavailable or invalid"
            return None
        if not writable or not soc_entity:
            return start, None
        value, _, error = get_float_state_info(self.hass, str(soc_entity))
        if error is not None or value is None:
            if not required:
                return start, None
            return f"Program {number} SOC control unavailable or invalid"
        return start, _ProgramTarget(number, str(soc_entity), value)

    async def _resolve_program_set(self) -> tuple[_ProgramTarget, ...] | None:
        """Return the programs overlapping the Night Buy Window, in time order."""
        starts: list[tuple[int, time]] = []
        targets: dict[int, _ProgramTarget] = {}
        for number, (soc_key, time_key) in _PROGRAM_CONFIG.items():
            read = self._read_program(number, soc_key, time_key)
            if isinstance(read, str):
                await self._log_write_failure(read)
                return None
            if read is None:
                continue
            start, target = read
            starts.append((number, start))
            if target is not None:
                targets[number] = target

        window_start, window_end = self._resolve_completion_window()
        overlapping = programs_overlapping_window(
            starts,
            window_start=window_start,
            window_end=window_end,
            now=self.windows.now,
        )
        return tuple(targets[number] for number in overlapping if number in targets)

    async def _prepare_charge_action(
        self,
        action: ChargeAction,
    ) -> list[dict[str, float | str]] | None:
        """Validate the Program Set before any shared control is written."""
        del action
        self._validated_program_set = await self._resolve_program_set()
        if self._validated_program_set is None:
            return None
        return []

    async def _write_temporary_program_soc(
        self,
        target_soc: float,
    ) -> list[dict[str, float | str]] | None:
        """Write the target SOC to every Program Set member not already at it."""
        self._program_set = ()
        self._written_programs = ()
        program_set = self._validated_program_set
        if program_set is None:
            program_set = await self._resolve_program_set()
        if program_set is None:
            return None
        self._program_set = program_set

        to_write = [
            program for program in program_set if abs(target_soc - program.value) > 0.01
        ]
        if to_write:
            await self._persist_baselines(to_write)
        changed: list[dict[str, float | str]] = []
        for program in program_set:
            if abs(target_soc - program.value) <= 0.01:
                continue
            try:
                await set_program_soc(
                    self.hass,
                    program.soc_entity,
                    target_soc,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError as err:
                await self._rollback_temporary_program_soc()
                await self._log_write_failure(str(err))
                return None
            self._written_programs += (program,)
            changed.append({"entity_id": program.soc_entity, "value": target_soc})
        return changed

    async def _rollback_temporary_program_soc(self) -> None:
        """Restore the programs already written when a later write fails.

        The early restore plan is dropped only once every program is back.
        """
        rolled_back = True
        for program in reversed(self._written_programs):
            try:
                await set_program_soc(
                    self.hass,
                    program.soc_entity,
                    program.value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError:
                rolled_back = False
                _LOGGER.exception(
                    "Morning charge failed to roll back %s",
                    program.soc_entity,
                )
        self._written_programs = ()
        if rolled_back and self._baselines_persisted:
            await self._discard_baselines()

    async def _load_recorded_targets(self) -> dict[str, float]:
        """Return the restore targets already recorded by a pending plan."""
        plan = await async_load_charge_completion_plan(self.hass, self.entry, "morning")
        if plan is None:
            return {}
        if "programs" not in plan:
            # A plan from before per-program targets implies Program 2 -> min_soc.
            entity = self.config.get(CONF_PROG2_SOC_ENTITY)
            if not entity:
                return {}
            return {str(entity): float(self.config.get(CONF_MIN_SOC, 15))}
        return plan_restore_targets(plan)

    def _baseline(self, program: _ProgramTarget) -> float:
        """Return the SOC a program goes back to after this run.

        A program still held by Afternoon Charge reads its temporary target
        now; the value Afternoon Charge recorded for it is the normal one.
        """
        plan = get_charge_completion_plan(self.hass, self.entry, "afternoon")
        held = plan_restore_targets(plan) if plan else {}
        return held.get(program.soc_entity, program.value)

    async def _persist_baselines(self, to_write: list[_ProgramTarget]) -> None:
        """Store each program's current SOC as its restore target before writing."""
        self._recorded_before = await self._load_recorded_targets()
        previous_plan = await async_load_charge_completion_plan(
            self.hass, self.entry, "morning"
        )
        self._recorded_plan = previous_plan
        self._recorded_running_from_grid = bool(
            previous_plan and previous_plan.get("running_from_grid")
        )
        targets = dict(self._recorded_before)
        for program in to_write:
            targets.setdefault(program.soc_entity, self._baseline(program))
        window_start, window_end = self._resolve_completion_window()
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="morning",
            complete_at=window_end,
            window_start=window_start,
            window_end=window_end,
            window_source=self.windows.night_buy.source.value,
            restore_targets=targets,
            running_from_grid=self._running_from_grid,
        )
        self._persisted_targets = targets
        self._baselines_persisted = True

    async def _discard_baselines(self) -> None:
        """Return the stored plan to what it was before this run."""
        self._baselines_persisted = False
        previous_plan = self._recorded_plan
        if previous_plan is None and not self._recorded_before:
            await async_clear_charge_completion(self.hass, self.entry, "morning")
            return
        window_start = (
            dt_util.parse_datetime(str(previous_plan.get("window_start")))
            if previous_plan
            else None
        )
        window_end = (
            dt_util.parse_datetime(str(previous_plan.get("window_end")))
            if previous_plan
            else None
        )
        complete_at = (
            dt_util.parse_datetime(str(previous_plan.get("complete_at")))
            if previous_plan
            else None
        )
        if window_start is None or window_end is None or complete_at is None:
            window_start, window_end = self._resolve_completion_window()
            complete_at = window_end
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="morning",
            complete_at=complete_at,
            window_start=dt_util.as_local(window_start),
            window_end=dt_util.as_local(window_end),
            window_source=(
                previous_plan.get("window_source")
                if previous_plan
                else self.windows.night_buy.source.value
            ),
            restore_targets=(
                plan_restore_targets(previous_plan)
                if previous_plan and "programs" in previous_plan
                else self._recorded_before or None
            ),
            charge_current_released=bool(
                previous_plan and previous_plan.get("charge_current_released")
            ),
            running_from_grid=self._recorded_running_from_grid,
        )

    async def _log_write_failure(self, reason: str) -> None:
        """Emit an explicit morning charge write failure."""
        self._charge_failure_reported = True
        window_start, window_end = self._resolve_completion_window()
        outcome = DecisionOutcome(
            scenario=self.scenario_name,
            action_type="charge_failed",
            summary="Morning charge inverter write failed",
            reason=reason,
            details={
                "program_soc": self.prog_soc_value,
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "window_source": str(self.windows.night_buy.source),
            },
        )
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )

    async def _schedule_completion(self, target_soc: float) -> None:
        """Schedule restoration of every program holding a temporary target.

        Each program returns to the value it held before Morning Charge changed
        it. A program already recorded, even for an older window whose
        restore has not succeeded yet, keeps its first record, so a repeated run
        never turns a temporary value into a restore target.
        A program that already held the target with no record falls back to
        `min_soc`. With no program to restore, a completion is still scheduled
        to zero a charge current this run turned on.
        """
        window_start, window_end = self._resolve_completion_window()
        recorded = await self._load_recorded_targets()
        written = {program.soc_entity for program in self._written_programs}
        restore_targets = dict(recorded)
        for program in self._program_set:
            if program.soc_entity in restore_targets:
                continue
            if program.soc_entity in written or self._running_from_grid:
                # A held program already at the target keeps that value.
                restore_targets[program.soc_entity] = self._baseline(program)
            else:
                restore_targets[program.soc_entity] = self.bc.min_soc
        restore_targets = {
            entity_id: soc
            for entity_id, soc in restore_targets.items()
            if entity_id in recorded or abs(soc - target_soc) > 0.01
        }
        if not restore_targets and not self._charge_current_on:
            return
        if self._baselines_persisted and restore_targets == self._persisted_targets:
            return
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="morning",
            complete_at=window_end,
            window_start=window_start,
            window_end=window_end,
            window_source=self.windows.night_buy.source.value,
            restore_targets=restore_targets,
            running_from_grid=self._running_from_grid,
        )

    async def _apply_charge_action(
        self,
        action: ChargeAction,
    ) -> list[dict[str, float | str]] | None:
        """Apply transactional Program 2 writes and shared charge current."""
        entities_changed = await self._write_temporary_program_soc(action.target_soc)
        if entities_changed is None:
            return None
        grid_charge_current_entity = self.config.get(CONF_GRID_CHARGE_CURRENT_ENTITY)
        if grid_charge_current_entity:
            try:
                await set_charge_current(
                    self.hass,
                    str(grid_charge_current_entity),
                    action.charge_current,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError as err:
                await self._rollback_temporary_program_soc()
                await self._log_write_failure(str(err))
                return None
            await async_take_charge_current(self.hass, self.entry, "morning")
            self._charge_current_on = action.charge_current > 0
            entities_changed.append(
                {
                    "entity_id": str(grid_charge_current_entity),
                    "value": action.charge_current,
                }
            )
        return entities_changed

    async def _after_charge_action(
        self,
        action: ChargeAction,
        *,
        program_soc_changed: bool,
    ) -> None:
        """Schedule completion for every temporary morning target."""
        del program_soc_changed
        await self._schedule_completion(action.target_soc)

    def _history_window_kinds(self) -> tuple[str, str]:
        """Return source codes for the morning charge forecast horizon."""
        return "nb_e", "db_s"

    def _evaluate_charge(self) -> tuple[float, EnergyBalance]:
        """Evaluate morning gaps and store derived metrics for outcomes."""
        (
            balance,
            self._needed_reserve_sufficiency_kwh,
            self._gap_sufficiency_kwh,
            self._needed_reserve_all_kwh,
            self._base_gap_kwh,
        ) = _calculate_morning_balance(
            self.bc,
            current_soc=self.current_soc,
            forecasts=self.forecasts,
            sufficiency=self._sufficiency,
            pv_compensation_factor=self.pv_compensation_factor,
        )
        consumption_gap_kwh = max(balance.gap_kwh, 0.0)
        self._demand_gate_details = {}
        if (
            consumption_gap_kwh > GAP_EPSILON_KWH or self._extended_horizon_fallback
        ) and self._demand_window_blocks_purchase():
            self._running_from_grid = True
            if self._hold_is_writable():
                # Only arbitrage energy is still worth buying; the programs
                # hold the target up to the end of the Demand Window either way.
                consumption_gap_kwh = 0.0
                self._extended_horizon_fallback = False
            else:
                self._running_from_grid = False
                self._demand_gate_details["demand_price_gate"] = "hold_unavailable"
        self._total_gap_kwh = consumption_gap_kwh + self._arbitrage_kwh
        if self._extended_horizon_fallback:
            self._total_gap_kwh = max(self._total_gap_kwh, 1.0)
        return self._total_gap_kwh, balance

    def _calculate_charge_action(
        self,
        *,
        total_gap: float,
        balance: EnergyBalance,
    ) -> ChargeAction:
        """Use the maximum safe night target when the extended plan is uncertain."""
        if not self._extended_horizon_fallback:
            return super()._calculate_charge_action(
                total_gap=total_gap, balance=balance
            )

        del total_gap, balance
        gap_kwh = max(
            soc_to_kwh(
                self.bc.max_soc - self.current_soc,
                self.bc.capacity_ah,
                self.bc.voltage,
            ),
            0.0,
        )
        return ChargeAction(
            gap_to_charge_kwh=gap_kwh,
            soc_delta=max(self.bc.max_soc - self.current_soc, 0.0),
            target_soc=self.bc.max_soc,
            charge_current=float(self.bc.max_charge_current),
        )

    def _build_charge_outcome(
        self,
        action: ChargeAction,
        balance: EnergyBalance,
    ) -> DecisionOutcome:
        """Build morning charge outcome payload."""
        outcome = build_morning_charge_outcome(
            scenario=self.scenario_name,
            action=action,
            balance=balance,
            forecasts=self.forecasts,
            sufficiency=self._sufficiency,
            needed_reserve_sufficiency_kwh=self._needed_reserve_sufficiency_kwh,
            gap_sufficiency_kwh=self._gap_sufficiency_kwh,
            current_soc=self.current_soc,
            efficiency=self.bc.efficiency,
            pv_compensation_factor=self.pv_compensation_factor,
            arbitrage_kwh=self._arbitrage_kwh,
            arbitrage_details=self._arbitrage_details,
        )
        outcome.details["gap_required_kwh"] = round(self._base_gap_kwh, 2)
        window_start, window_end = self._resolve_completion_window()
        outcome.details.update(
            {
                "program_soc": action.target_soc,
                "programs": self._program_numbers(),
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "window_source": str(self.windows.night_buy.source),
                **_morning_price_details(self),
                **self._demand_gate_details,
            }
        )
        return outcome

    def _classify_no_grid(self, outcome: DecisionOutcome, target_soc: float) -> None:
        """Report Secure Energy when the reserve signal lifts the program SOC."""
        if (
            self._needed_reserve_all_kwh > GAP_EPSILON_KWH
            and target_soc > self.current_soc
        ):
            mark_secure_energy(
                outcome,
                current_soc=self.current_soc,
                target_soc=target_soc,
                gap_kwh=self._total_gap_kwh,
                program_numbers=self._program_numbers(),
            )

    def _classify_sub_epsilon_gap(
        self,
        outcome: DecisionOutcome,
        action: ChargeAction,
    ) -> None:
        """Do not report a gap within epsilon as a grid charge."""
        if self._total_gap_kwh > GAP_EPSILON_KWH:
            return
        outcome.action_type = "no_action"
        self._classify_no_grid(outcome, action.target_soc)

    async def _handle_no_action(self, balance: EnergyBalance) -> None:
        """Handle morning no-action path."""
        if self._running_from_grid:
            # Hold the energy the battery has now; never below the floor.
            target_soc = min(
                float(math.ceil(max(self.current_soc, self._resolve_target_floor()))),
                self.bc.max_soc,
            )
        else:
            target_soc = calculate_target_soc_from_needed_reserve(
                needed_reserve_kwh=self._needed_reserve_all_kwh,
                min_soc=self.bc.min_soc,
                max_soc=self.bc.max_soc,
                capacity_ah=self.bc.capacity_ah,
                voltage=self.bc.voltage,
            )

        outcome = build_no_action_outcome(
            scenario=self.scenario_name,
            reason=(
                f"Gap {self._total_gap_kwh:.1f} kWh, reserve {balance.reserve_kwh:.1f} kWh, "
                f"required {balance.required_kwh:.1f} kWh, PV {self.forecasts.pv_forecast_kwh:.1f} kWh, "
                f"gap sufficiency {self._gap_sufficiency_kwh:.1f} kWh"
            ),
            current_soc=self.current_soc,
            reserve_kwh=balance.reserve_kwh,
            required_kwh=balance.required_kwh,
            pv_forecast_kwh=self.forecasts.pv_forecast_kwh,
            sufficiency_hour=self._sufficiency.sufficiency_hour,
            sufficiency_reached=self._sufficiency.sufficiency_reached,
            details_extra={
                "needed_reserve_kwh": round(balance.needed_reserve_kwh, 2),
                "needed_reserve_sufficiency_kwh": round(
                    self._needed_reserve_sufficiency_kwh,
                    2,
                ),
                "needed_reserve_all_kwh": round(
                    self._needed_reserve_all_kwh,
                    2,
                ),
                "required_sufficiency_kwh": round(
                    self._sufficiency.required_sufficiency_kwh,
                    2,
                ),
                "usage_kwh": round(self.forecasts.usage_kwh, 2),
                "pv_sufficiency_kwh": round(self._sufficiency.pv_sufficiency_kwh, 2),
                "pv_compensation_factor": (
                    round(self.pv_compensation_factor, 4)
                    if self.pv_compensation_factor is not None
                    else None
                ),
                "heat_pump_kwh": round(self.forecasts.heat_pump_kwh, 2),
                "losses_kwh": round(self.forecasts.losses_kwh, 2),
                "gap_kwh": round(self._total_gap_kwh, 2),
                "gap_required_kwh": round(self._base_gap_kwh, 2),
                "gap_sufficiency_kwh": round(self._gap_sufficiency_kwh, 2),
                "gap_before_clamp_kwh": round(balance.gap_kwh, 2),
                "gap_clamped_kwh": round(max(balance.gap_kwh, 0.0), 2),
                "window_start_hour": self.forecasts.start_hour,
                "window_end_hour": self.forecasts.end_hour,
                "window_end_day_offset": int(
                    self.forecasts.end_hour < self.forecasts.start_hour
                ),
                "window_duration_hours": self.forecasts.hours,
                "window_hours": build_hour_window(
                    self.forecasts.start_hour,
                    self.forecasts.end_hour,
                ),
                **(
                    self.forecasts.morning_pv_forecast.audit_details()
                    if self.forecasts.morning_pv_forecast is not None
                    else {}
                ),
                **(self._arbitrage_details or {}),
            },
        )
        outcome.history_windows = self._history_windows()
        window_start, window_end = self._resolve_completion_window()
        outcome.details.update(
            {
                "program_soc": target_soc,
                "programs": self._program_numbers(),
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
                "window_source": str(self.windows.night_buy.source),
                **self._demand_gate_details,
            }
        )
        if self._running_from_grid:
            # Also stop a grid charge an earlier run today may have started.
            entities_changed = await self._apply_charge_action(
                ChargeAction(
                    gap_to_charge_kwh=0.0,
                    soc_delta=0.0,
                    target_soc=target_soc,
                    charge_current=0,
                )
            )
        else:
            entities_changed = await self._write_temporary_program_soc(target_soc)
        if entities_changed is None:
            return
        outcome.details["programs"] = self._program_numbers()
        if entities_changed:
            outcome.summary = f"Set Program 2 SOC to {target_soc:.0f}%"
            outcome.entities_changed = entities_changed
        if self._running_from_grid:
            mark_running_from_grid(
                outcome,
                current_soc=self.current_soc,
                target_soc=target_soc,
                program_numbers=self._program_numbers(),
            )
        else:
            self._classify_no_grid(outcome, target_soc)
        await self._schedule_completion(target_soc)
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )


async def async_run_morning_charge(
    hass: HomeAssistant,
    *,
    entry_id: str | None = None,
    margin: float | None = None,
    trigger: str = "manual:morning_charge",
) -> None:
    """Run morning grid charge routine."""
    entry = resolve_entry(hass, entry_id)
    if entry is None:
        return
    strategy = MorningChargeStrategy(hass, entry_id=entry_id, margin=margin)
    async with (
        morning_charge_lock(hass, entry),
        active_decision_audit(hass, entry, trigger=trigger),
    ):
        await strategy.run()


def _calculate_morning_arbitrage_kwh(
    hass: HomeAssistant,
    config: dict[str, Any],
    *,
    windows: MarketWindows,
    forecasts: ForecastData,
    bc: BatteryConfig,
    current_soc: float,
    required_kwh: float,
) -> tuple[float, dict[str, float | str]]:
    """Resolve morning price + remaining cap, then delegate to _compute_arbitrage_from_cap.

    Cap = remaining_kwh from CONF_PV_FORECAST_REMAINING (raw, no correction).
    get_forecast_adjusted_kwh is intentionally NOT used: at 04:00 production_kwh==0
    causes _calculate_forecast_adjustment to return 'invalid_production'.
    """
    details: dict[str, float | str] = {"arbitrage_reason": "not_applicable"}

    min_arbitrage_price = float(config.get(CONF_MIN_ARBITRAGE_PRICE, 0.0) or 0.0)
    plan_is_for_tomorrow = windows.night_buy.plan_date > windows.now.date()
    remaining_entity = config.get(
        CONF_PV_FORECAST_TOMORROW
        if plan_is_for_tomorrow
        else CONF_PV_FORECAST_REMAINING
    )

    sell_window = (
        windows.morning_sell_tomorrow if plan_is_for_tomorrow else windows.morning_sell
    ).primary
    sell_price = sell_window.price
    if sell_price is None:
        details["arbitrage_reason"] = "missing_morning_sell_price"
        return 0.0, details

    margin_ok, margin_details = resolve_arbitrage_margin_gate(
        sell_price,
        min_arbitrage_price,
        windows.night_buy,
    )
    details.update(margin_details)
    if not margin_ok:
        return 0.0, details

    remaining_state = hass.states.get(remaining_entity) if remaining_entity else None
    if remaining_state is None:
        details["arbitrage_reason"] = "missing_remaining_forecast"
        return 0.0, details
    try:
        cap_kwh = float(remaining_state.state)
    except (ValueError, TypeError):
        details["arbitrage_reason"] = "invalid_remaining_forecast"
        return 0.0, details

    arbitrage_kwh, metrics = _compute_arbitrage_from_cap(
        bc=bc,
        forecasts=forecasts,
        sell_start_hour=sell_window.hour,
        current_soc=current_soc,
        required_kwh=required_kwh,
        cap_kwh=cap_kwh,
    )
    details.update({"remaining_forecast_kwh": round(cap_kwh, 2), **metrics})

    if arbitrage_kwh <= 0:
        details["arbitrage_reason"] = "arb_limit_zero"
        return 0.0, details

    details["arbitrage_reason"] = "enabled"
    return arbitrage_kwh, details


def _calculate_morning_balance(
    bc: BatteryConfig,
    *,
    current_soc: float,
    forecasts: ForecastData,
    sufficiency: SufficiencyResult,
    pv_compensation_factor: float | None,
) -> tuple[EnergyBalance, float, float, float, float]:
    """Calculate morning reserve/gap values."""
    reserve_kwh = calculate_battery_reserve(
        current_soc,
        bc.min_soc_pv if sufficiency.sufficiency_reached else bc.min_soc,
        bc.capacity_ah,
        bc.voltage,
        efficiency=bc.efficiency,
    )
    needed_reserve_kwh = calculate_needed_reserve(
        sufficiency.required_kwh,
        forecasts.pv_forecast_kwh,
    )
    needed_reserve_sufficiency_kwh = calculate_needed_reserve_sufficiency(
        sufficiency.required_sufficiency_kwh,
        sufficiency.pv_sufficiency_kwh,
    )
    needed_reserve_all_kwh = max(needed_reserve_kwh, needed_reserve_sufficiency_kwh)

    gap_kwh = needed_reserve_kwh - reserve_kwh
    gap_sufficiency_kwh = needed_reserve_sufficiency_kwh - reserve_kwh
    gap_all_kwh = max(gap_kwh, gap_sufficiency_kwh)

    return (
        EnergyBalance(
            reserve_kwh=reserve_kwh,
            required_kwh=sufficiency.required_kwh,
            needed_reserve_kwh=needed_reserve_kwh,
            gap_kwh=gap_all_kwh,
            pv_compensation_factor=pv_compensation_factor,
        ),
        needed_reserve_sufficiency_kwh,
        gap_sufficiency_kwh,
        needed_reserve_all_kwh,
        gap_kwh,
    )


def _build_balancing_ongoing_outcome() -> DecisionOutcome:
    """Build outcome for balancing ongoing skip."""
    summary = "Battery balancing ongoing"
    return DecisionOutcome(
        scenario="Morning Grid Charge",
        action_type="no_action",
        summary=summary,
        reason="Battery balancing in progress",
        details={
            "result": summary,
            "balancing": "ongoing",
            "balancing_ongoing": True,
        },
    )


def _resolve_morning_price_comparison(
    windows: MarketWindows,
) -> dict[str, float | str | None]:
    """Compare the planned night window with the next chronological day window."""
    night = windows.night_buy
    night_price = night.price
    if night.is_fallback:
        return {
            "night_price": night_price,
            "day_price": None,
            "relation": "unavailable",
        }

    day_price = (windows.day_buy_for(night.plan_date) or windows.day_buy).price
    if night_price is None or day_price is None:
        relation = "unavailable"
    elif night_price + _PRICE_EQUALITY_TOLERANCE < day_price:
        relation = "night_lower"
    elif day_price + _PRICE_EQUALITY_TOLERANCE < night_price:
        relation = "night_higher"
    else:
        relation = "equal_within_tolerance"
    return {
        "night_price": night_price,
        "day_price": day_price,
        "relation": relation,
    }


def _morning_price_details(strategy: MorningChargeStrategy) -> dict[str, object]:
    """Return price comparison diagnostics for Morning Charge outcomes."""
    comparison = getattr(strategy, "_price_comparison", {})
    details: dict[str, object] = {
        "night_buy_price": comparison.get("night_price"),
        "day_buy_price": comparison.get("day_price"),
        "price_relation": comparison.get("relation", "unavailable"),
        "horizon_mode": (
            "extended_fallback_max_soc"
            if getattr(strategy, "_extended_horizon_fallback", False)
            else (
                "extended_to_next_night"
                if getattr(strategy, "_extended_horizon", False)
                else "current"
            )
        ),
        "extended_horizon_fallback": getattr(
            strategy, "_extended_horizon_fallback", False
        ),
    }
    next_night_start = getattr(strategy, "_next_night_start", None)
    if next_night_start is not None:
        details["next_night_start"] = next_night_start.isoformat()
    forecasts = getattr(strategy, "forecasts", None)
    if forecasts is not None:
        if forecasts.start_at is not None:
            details["horizon_start"] = forecasts.start_at.isoformat()
        if forecasts.end_at is not None:
            details["horizon_end"] = forecasts.end_at.isoformat()
    return details

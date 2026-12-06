"""Afternoon grid charge decision logic."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from math import ceil
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..calculations.battery import (
    calculate_charge_target_soc,
    calculate_hourly_charge_capacity,
    soc_to_kwh,
)
from ..calculations.energy import hourly_demand
from ..calculations.price_windows import average_buy_price_between
from ..const import (
    CONF_GRID_CHARGE_CURRENT_ENTITY,
    CONF_MIN_ARBITRAGE_PRICE,
    CONF_PROG4_TIME_START_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    NIGHT_BUY_WINDOW_START_HOUR,
)
from ..controllers.inverter import (
    set_charge_current,
    set_program_soc,
    set_program_start_time,
)
from ..decision_engine.common import (
    GAP_EPSILON_KWH,
    BatteryConfig,
    ChargeAction,
    EnergyBalance,
    ForecastData,
    get_entry_data,
    get_required_prog4_soc_state,
    mark_running_from_grid,
    mark_secure_energy,
    resolve_arbitrage_margin_gate,
    resolve_demand_price_gate,
    resolve_entry,
)
from ..helpers import get_buy_price_payload, get_float_state_info
from ..market_windows import MarketWindows
from ..service_handlers.charge_completion import (
    afternoon_charge_lock,
    async_clear_charge_completion,
    async_load_charge_completion_plan,
    async_schedule_charge_completion,
    async_take_charge_current,
    get_charge_completion_plan,
    plan_restore_targets,
)
from ..utils.decision_dump import active_decision_audit
from ..utils.logging import DecisionOutcome, log_decision_unified
from ..utils.time_window import build_hour_window
from .charge_base import BaseChargeStrategy

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_EPSILON_KWH = GAP_EPSILON_KWH
_SEARCH_ITERATIONS = 48


@dataclass(frozen=True, slots=True)
class _SimulationResult:
    """Physical hourly SOC simulation result."""

    forecast_consumption_kwh: float
    forecast_pv_surplus_kwh: float
    projected_load_grid_import_kwh: float
    projected_end_soc: float
    physical_free_space_end_kwh: float
    protection_grid_charge_kwh: float
    arbitrage_grid_charge_kwh: float
    pv_stored_kwh: float
    grid_charge_stored_kwh: float
    forecast_export_kwh: float
    virtual_sale_kwh: float
    unserved_virtual_sale_kwh: float
    charge_window_peak_soc: float
    planned_charge_current_a: float
    pv_stored_by_hour: list[float]
    hourly_trace: list[dict[str, float | int]]


@dataclass(frozen=True, slots=True)
class _AfternoonPlan:
    """Final afternoon protection and arbitrage plan."""

    protection_grid_charge_kwh: float
    arbitrage_grid_charge_kwh: float
    uncovered_reserve_deficit_kwh: float
    simulation: _SimulationResult
    arbitrage_details: dict[str, float | str]

    @property
    def planned_grid_charge_kwh(self) -> float:
        """Return total planned AC grid input."""
        return self.protection_grid_charge_kwh + self.arbitrage_grid_charge_kwh


class AfternoonChargeStrategy(BaseChargeStrategy):
    """Afternoon charge strategy using an hourly physical SOC simulation."""

    _purchase_blocked: bool = False
    _demand_gate_details: dict[str, float | str | None] = {}
    _prog5_before: tuple[str, float] | None = None
    _hold_plan_persisted: bool = False
    _previous_plan: dict[str, Any] | None = None

    @property
    def scenario_name(self) -> str:
        """Scenario display name."""
        return "Afternoon Grid Charge"

    def _get_prog_soc_state(self) -> tuple[str, float] | None:
        """Resolve afternoon Program 4 SOC state."""
        return get_required_prog4_soc_state(self.hass, self.config)

    def _resolve_forecast_params(self) -> tuple[int, int, dict[str, object]]:
        """Resolve the full day-buy start through the protection horizon."""
        day_buy = self.windows.day_buy
        self._day_buy_start_hour = day_buy.hour
        self._day_buy_end_hour = day_buy.end_hour
        upcoming_night = self.windows.night_buy
        if upcoming_night.is_fallback:
            self._forecast_end_kind = "night_start_fallback"
            return (
                self._day_buy_start_hour,
                NIGHT_BUY_WINDOW_START_HOUR,
                {"apply_efficiency": False},
            )
        tomorrow_night_start = upcoming_night.hour

        self._forecast_end_kind = "nb_t_s"
        return (
            self._day_buy_start_hour,
            tomorrow_night_start,
            {"apply_efficiency": False},
        )

    def _resolve_completion_window(self) -> tuple[datetime, datetime]:
        """Resolve the concrete day buy window used by this run."""
        day_buy = self.windows.day_buy
        return day_buy.start, day_buy.end

    def _current_program_start_time(self, entity_id: str) -> time | None:
        """Read the configured Program 4 start time."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        parsed = dt_util.parse_time(str(state.state))
        if parsed is not None:
            return parsed.replace(second=0, microsecond=0)
        parsed_dt = dt_util.parse_datetime(str(state.state))
        return parsed_dt.time().replace(second=0, microsecond=0) if parsed_dt else None

    async def _log_write_failure(self, reason: str) -> None:
        """Log a failed afternoon control write."""
        self._charge_failure_reported = True
        details: dict[str, Any] = {}
        if hasattr(self, "_day_buy_start_hour"):
            window_start, window_end = self._resolve_completion_window()
            details = {
                "window_start": window_start.isoformat(),
                "window_end": window_end.isoformat(),
            }
        outcome = DecisionOutcome(
            scenario=self.scenario_name,
            action_type="charge_failed",
            summary="Afternoon charge inverter write failed",
            reason=reason,
            details=details,
        )
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )

    async def _prepare_program_start_time(self) -> list[dict[str, float | str]] | None:
        """Set Program 4 start before any other afternoon control write."""
        entity_id = self.config.get(CONF_PROG4_TIME_START_ENTITY)
        if not entity_id:
            await self._log_write_failure("Program 4 start-time control is unavailable")
            return None
        entity_id = str(entity_id)
        previous = self._current_program_start_time(entity_id)
        if previous is None:
            await self._log_write_failure(
                "Program 4 start-time control is unavailable or invalid"
            )
            return None
        window_start, _ = self._resolve_completion_window()
        target = window_start.time().replace(second=0, microsecond=0)
        if previous == target:
            return []
        try:
            await set_program_start_time(
                self.hass,
                entity_id,
                target,
                entry=self.entry,
                logger=_LOGGER,
                context=self.integration_context,
            )
        except (HomeAssistantError, ValueError) as err:
            await self._log_write_failure(str(err))
            return None
        return [{"entity_id": entity_id, "value": target.isoformat()}]

    async def _prepare_charge_action(
        self,
        action: ChargeAction,
    ) -> list[dict[str, float | str]] | None:
        """Set Program 4 start before shared positive-charge controls."""
        del action
        return await self._prepare_program_start_time()

    async def _check_early_exit(self) -> bool:
        """Skip without a Day Buy Window; reject incomplete control configuration."""
        if self.windows.day_buy.is_fallback:
            summary = "Afternoon charge skipped: no Day Buy Window"
            await log_decision_unified(
                self.hass,
                self.entry,
                DecisionOutcome(
                    scenario=self.scenario_name,
                    action_type="no_action",
                    summary=summary,
                    reason="No Day Buy Window is planned for today",
                    details={"result": summary},
                ),
                context=self.integration_context,
                logger=_LOGGER,
            )
            return True
        if not self.config.get(CONF_GRID_CHARGE_CURRENT_ENTITY):
            await self._log_write_failure(
                "Grid charge current control is required for Afternoon Charge"
            )
            return True
        if not self.config.get(CONF_PROG4_TIME_START_ENTITY):
            await self._log_write_failure("Program 4 start-time control is required")
            return True
        return False

    def _demand_window_end(self) -> datetime:
        """Return 22:00 on the Day Buy Window's day, where Evening Behavior takes over."""
        day_buy = self.windows.day_buy
        return datetime.combine(
            day_buy.start.date(),
            time(NIGHT_BUY_WINDOW_START_HOUR),
            tzinfo=day_buy.start.tzinfo,
        )

    def _demand_window_blocks_purchase(self) -> bool:
        """Apply the Demand Window Price gate to the Day Buy Window."""
        day_buy = self.windows.day_buy
        prices = get_buy_price_payload(
            self.hass, self.config, entry_id=self.entry.entry_id
        )
        demand_price = (
            average_buy_price_between(
                prices, start_local=day_buy.start, end_local=self._demand_window_end()
            )
            if prices
            else None
        )
        blocked, self._demand_gate_details = resolve_demand_price_gate(
            day_buy.price, demand_price, self.bc.efficiency
        )
        return blocked

    async def _schedule_hold_completion(self) -> None:
        """Return Programs 4 and 5 to their Normal SOC Target at 22:00.

        A program already recorded by a pending plan keeps its first record.
        A pending plan without records comes from an earlier charge today, so
        Program 4 holds that charge's temporary target: its normal value is
        then the one that charge's completion would have written. A program
        still held by Morning Charge keeps the value Morning Charge recorded.
        """
        if self._hold_plan_persisted:
            return
        plan = await async_load_charge_completion_plan(
            self.hass, self.entry, "afternoon"
        )
        self._previous_plan = plan
        restore_targets = plan_restore_targets(plan) if plan else {}
        morning_plan = get_charge_completion_plan(self.hass, self.entry, "morning")
        morning_targets = plan_restore_targets(morning_plan) if morning_plan else {}
        prog4_normal = (
            min(self.current_soc, self.bc.min_soc_pv)
            if plan and not restore_targets
            else self.prog_soc_value
        )
        restore_targets.setdefault(
            self.prog_soc_entity,
            morning_targets.get(self.prog_soc_entity, prog4_normal),
        )
        if self._prog5_before is not None:
            prog5_entity, prog5_soc = self._prog5_before
            restore_targets.setdefault(
                prog5_entity, morning_targets.get(prog5_entity, prog5_soc)
            )
        window_start, _ = self._resolve_completion_window()
        window_end = self._demand_window_end()
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="afternoon",
            complete_at=window_end,
            window_start=window_start,
            window_end=window_end,
            window_source=self.windows.day_buy.source.value,
            restore_targets=restore_targets,
        )
        self._hold_plan_persisted = True

    async def _apply_charge_action(
        self,
        action: ChargeAction,
    ) -> list[dict[str, float | str]] | None:
        """Write Program 4, and Program 5 too while the purchase is blocked.

        The hold's restore plan is stored before the first write, so an
        interrupted run still returns the programs at the Demand Window end.
        """
        if self._purchase_blocked:
            await self._schedule_hold_completion()
        entities_changed = await super()._apply_charge_action(action)
        if entities_changed is None:
            if self._hold_plan_persisted and not self._program_soc_rollback_failed:
                # The charge current write failed and Program 4 is back:
                # nothing of the hold is left.
                await self._reinstate_previous_plan()
            return None
        await async_take_charge_current(self.hass, self.entry, "afternoon")
        if self._prog5_before is None:
            return entities_changed
        prog5_entity, prog5_soc = self._prog5_before
        if abs(action.target_soc - prog5_soc) <= 0.01:
            return entities_changed
        try:
            await set_program_soc(
                self.hass,
                prog5_entity,
                action.target_soc,
                entry=self.entry,
                logger=_LOGGER,
                context=self.integration_context,
            )
        except HomeAssistantError as err:
            # Without Program 5 the hold is incomplete: undo it and report.
            self._last_charge_write_error = str(err)
            rolled_back = await self._rollback_hold_writes(entities_changed)
            if rolled_back:
                # Nothing of the hold is left; a failed rollback keeps its plan.
                await self._reinstate_previous_plan()
            return None
        entities_changed.append(
            {"entity_id": prog5_entity, "value": action.target_soc}
        )
        return entities_changed

    async def _reinstate_previous_plan(self) -> None:
        """Return the completion plan to what it was before the hold."""
        plan = self._previous_plan
        complete_at = dt_util.parse_datetime(str(plan["complete_at"])) if plan else None
        window_start = dt_util.parse_datetime(str(plan["window_start"])) if plan else None
        window_end = dt_util.parse_datetime(str(plan["window_end"])) if plan else None
        if (
            plan is None
            or complete_at is None
            or window_start is None
            or window_end is None
        ):
            await async_clear_charge_completion(self.hass, self.entry, "afternoon")
            return
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="afternoon",
            complete_at=complete_at,
            window_start=window_start,
            window_end=window_end,
            window_source=plan.get("window_source"),
            restore_targets=plan_restore_targets(plan) or None,
            charge_current_released=bool(plan.get("charge_current_released")),
        )

    async def _rollback_hold_writes(
        self, entities_changed: list[dict[str, float | str]]
    ) -> bool:
        """Stop grid charging and return Program 4; report whether both worked.

        Each write is attempted on its own, the charge current first.
        """
        written = {str(change["entity_id"]) for change in entities_changed}
        grid_charge_current_entity = self.config.get(CONF_GRID_CHARGE_CURRENT_ENTITY)
        rolled_back = True
        if str(grid_charge_current_entity) in written:
            try:
                await set_charge_current(
                    self.hass,
                    str(grid_charge_current_entity),
                    0.0,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError:
                rolled_back = False
                _LOGGER.exception(
                    "Afternoon charge failed to reset the charge current"
                )
        if self.prog_soc_entity in written:
            try:
                await set_program_soc(
                    self.hass,
                    self.prog_soc_entity,
                    self.prog_soc_value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError:
                rolled_back = False
                _LOGGER.exception(
                    "Afternoon charge failed to roll back Program 4"
                )
        return rolled_back

    async def _schedule_completion(self) -> None:
        """Schedule Program 4 completion at the day buy window end."""
        if self._purchase_blocked:
            await self._schedule_hold_completion()
            return
        # Programs held by an earlier, blocked run today are released with
        # this charge instead of being forgotten.
        plan = get_charge_completion_plan(self.hass, self.entry, "afternoon")
        held = plan_restore_targets(plan) if plan else {}
        window_start, window_end = self._resolve_completion_window()
        await async_schedule_charge_completion(
            self.hass,
            self.entry,
            charge_type="afternoon",
            complete_at=window_end,
            window_start=window_start,
            window_end=window_end,
            window_source=self.windows.day_buy.source.value,
            restore_targets=held or None,
        )

    async def _after_charge_action(
        self,
        action: ChargeAction,
        *,
        program_soc_changed: bool,
    ) -> None:
        """Schedule completion for an active charge or temporary SOC update."""
        charge_current = getattr(action, "charge_current", 0)
        if self._purchase_blocked or program_soc_changed or (
            isinstance(charge_current, (int, float)) and charge_current > 0
        ):
            await self._schedule_completion()

    def _history_window_kinds(self) -> tuple[str, str]:
        """Return source codes for the afternoon charge forecast horizon."""
        return "db_s", self._forecast_end_kind

    def _post_forecast_setup(self) -> None:
        """Prepare the afternoon physical plan and assist sensor."""
        entry_data = get_entry_data(self.hass, self.entry.entry_id)
        self._grid_assist_sensor = (
            entry_data.get("afternoon_grid_assist_sensor")
            if entry_data is not None
            else None
        )
        self._sell_start_hour = self.windows.evening_sell.primary.hour
        self._plan = _build_afternoon_plan(
            self.config,
            windows=self.windows,
            forecasts=self.forecasts,
            bc=self.bc,
            current_soc=self.current_soc,
            day_buy_start_hour=self._day_buy_start_hour,
            day_buy_end_hour=self._day_buy_end_hour,
            sell_start_hour=self._sell_start_hour,
        )
        self._demand_gate_details = {}
        if (
            self._plan.protection_grid_charge_kwh > _EPSILON_KWH
            and self._demand_window_blocks_purchase()
        ):
            prog5_entity = self.config.get(CONF_PROG5_SOC_ENTITY)
            prog5_soc, _, error = get_float_state_info(
                self.hass, str(prog5_entity) if prog5_entity else None
            )
            if error is not None or prog5_soc is None:
                # Program 5 cannot be held, so the battery would drain anyway.
                self._demand_gate_details["demand_price_gate"] = "hold_unavailable"
                return
            self._prog5_before = (str(prog5_entity), prog5_soc)
            # Only arbitrage energy is still worth buying.
            self._purchase_blocked = True
            self._plan = _build_afternoon_plan(
                self.config,
                windows=self.windows,
                forecasts=self.forecasts,
                bc=self.bc,
                current_soc=self.current_soc,
                day_buy_start_hour=self._day_buy_start_hour,
                day_buy_end_hour=self._day_buy_end_hour,
                sell_start_hour=self._sell_start_hour,
                allow_protection=False,
            )

    def _set_grid_assist(self, enabled: bool) -> None:
        """Toggle afternoon grid-assist flag sensor when available."""
        if self._grid_assist_sensor is not None:
            self._grid_assist_sensor.set_assist(enabled)

    def _evaluate_charge(self) -> tuple[float, EnergyBalance]:
        """Return the planned grid input and compatibility balance."""
        protection_kwh = self._plan.protection_grid_charge_kwh
        self._set_grid_assist(protection_kwh > _EPSILON_KWH)
        simulation = self._plan.simulation
        balance = EnergyBalance(
            reserve_kwh=max(
                soc_to_kwh(
                    self.current_soc - self.bc.min_soc,
                    self.bc.capacity_ah,
                    self.bc.voltage,
                ),
                0.0,
            ),
            required_kwh=simulation.forecast_consumption_kwh,
            needed_reserve_kwh=protection_kwh,
            gap_kwh=self._plan.planned_grid_charge_kwh,
            pv_compensation_factor=self.pv_compensation_factor,
        )
        return self._plan.planned_grid_charge_kwh, balance

    def _calculate_charge_action(
        self,
        *,
        total_gap: float,
        balance: EnergyBalance,
    ) -> ChargeAction:
        """Use the simulator's exact source-side grid plan."""
        del total_gap, balance
        simulation = self._plan.simulation
        total_capacity_kwh = soc_to_kwh(
            100.0,
            self.bc.capacity_ah,
            self.bc.voltage,
        )
        grid_soc_delta = (
            simulation.grid_charge_stored_kwh / total_capacity_kwh * 100.0
            if total_capacity_kwh > 0
            else 0.0
        )
        target_soc = calculate_charge_target_soc(
            simulation.charge_window_peak_soc,
            max_soc=self.bc.max_soc,
        )
        if self._purchase_blocked:
            # Hold the energy the battery has now; never below the floor.
            target_soc = min(
                max(target_soc, float(ceil(max(self.current_soc, self.bc.min_soc)))),
                self.bc.max_soc,
            )
        return ChargeAction(
            gap_to_charge_kwh=self._plan.planned_grid_charge_kwh,
            soc_delta=grid_soc_delta,
            target_soc=target_soc,
            charge_current=simulation.planned_charge_current_a,
        )

    def _build_charge_outcome(
        self,
        action: ChargeAction,
        balance: EnergyBalance,
    ) -> DecisionOutcome:
        """Build the afternoon result without legacy aggregate metrics."""
        del balance
        simulation = self._plan.simulation
        summary = (
            f"Battery scheduled to charge to {action.target_soc:.0f}%"
            if self._plan.planned_grid_charge_kwh > _EPSILON_KWH
            else "No afternoon grid charge needed"
        )
        reason = (
            f"Protection {self._plan.protection_grid_charge_kwh:.1f} kWh, "
            f"arbitrage {self._plan.arbitrage_grid_charge_kwh:.1f} kWh, "
            f"projected grid import "
            f"{simulation.projected_load_grid_import_kwh:.1f} kWh"
        )
        window_start, window_end = self._resolve_completion_window()
        details: dict[str, Any] = {
            "result": summary,
            "current_soc": round(self.current_soc, 1),
            "target_soc": round(action.target_soc, 1),
            "program_soc": round(action.target_soc, 1),
            "charge_current_a": round(action.charge_current, 1),
            "forecast_consumption_kwh": round(
                simulation.forecast_consumption_kwh, 2
            ),
            "forecast_pv_surplus_kwh": round(
                simulation.forecast_pv_surplus_kwh, 2
            ),
            "planned_grid_charge_kwh": round(
                self._plan.planned_grid_charge_kwh, 2
            ),
            "projected_load_grid_import_kwh": round(
                simulation.projected_load_grid_import_kwh, 2
            ),
            "projected_end_soc": round(simulation.projected_end_soc, 1),
            "physical_free_space_end_kwh": round(
                simulation.physical_free_space_end_kwh, 2
            ),
            "protection_grid_charge_kwh": round(
                self._plan.protection_grid_charge_kwh, 2
            ),
            "arbitrage_grid_charge_kwh": round(
                self._plan.arbitrage_grid_charge_kwh, 2
            ),
            "pv_stored_kwh": round(simulation.pv_stored_kwh, 2),
            "grid_charge_stored_kwh": round(
                simulation.grid_charge_stored_kwh, 2
            ),
            "forecast_export_kwh": round(simulation.forecast_export_kwh, 2),
            "uncovered_reserve_deficit_kwh": round(
                self._plan.uncovered_reserve_deficit_kwh, 2
            ),
            "window_start_hour": self.forecasts.start_hour,
            "window_end_hour": self.forecasts.end_hour,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            **self._plan.arbitrage_details,
            **self._demand_gate_details,
        }
        return DecisionOutcome(
            scenario=self.scenario_name,
            action_type=(
                "charge"
                if self._plan.planned_grid_charge_kwh > _EPSILON_KWH
                else "no_action"
            ),
            summary=summary,
            reason=reason,
            details=details,
            diagnostic_details={
                "virtual_arbitrage_sale_kwh": round(
                    simulation.virtual_sale_kwh, 2
                ),
                "hourly_trace": simulation.hourly_trace,
            },
        )

    async def _handle_no_action(self, balance: EnergyBalance) -> None:
        """Apply the zero plan and publish the physical forecast result."""
        action = self._calculate_charge_action(total_gap=0.0, balance=balance)
        start_time_changed = await self._prepare_program_start_time()
        if start_time_changed is None:
            return
        entities_changed = await self._apply_charge_action(action)
        if entities_changed is None:
            outcome = self._build_charge_outcome(action, balance)
            outcome.action_type = "charge_failed"
            outcome.summary = "Afternoon charge inverter write failed"
            outcome.reason = (
                self._last_charge_write_error or "Afternoon charge inverter write failed"
            )
            outcome.entities_changed = start_time_changed
            await log_decision_unified(
                self.hass,
                self.entry,
                outcome,
                context=self.integration_context,
                logger=_LOGGER,
            )
            return
        entities_changed = start_time_changed + entities_changed
        program_soc_changed = any(
            change["entity_id"] == self.prog_soc_entity
            for change in entities_changed
        )
        if program_soc_changed or self._purchase_blocked:
            await self._schedule_completion()

        outcome = self._build_charge_outcome(action, balance)
        outcome.history_windows = self._history_windows()
        outcome.entities_changed = entities_changed
        if self._purchase_blocked:
            mark_running_from_grid(
                outcome,
                current_soc=self.current_soc,
                target_soc=action.target_soc,
                program_numbers=[4, 5],
            )
            await log_decision_unified(
                self.hass,
                self.entry,
                outcome,
                context=self.integration_context,
                logger=_LOGGER,
            )
            return
        peak_rise_kwh = soc_to_kwh(
            self._plan.simulation.charge_window_peak_soc - self.current_soc,
            self.bc.capacity_ah,
            self.bc.voltage,
        )
        if peak_rise_kwh > _EPSILON_KWH and action.target_soc > self.current_soc:
            mark_secure_energy(
                outcome,
                current_soc=self.current_soc,
                target_soc=action.target_soc,
                gap_kwh=self._plan.planned_grid_charge_kwh,
                program_number=4,
            )
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )


async def async_run_afternoon_charge(
    hass: HomeAssistant,
    *,
    entry_id: str | None = None,
    margin: float | None = None,
    trigger: str = "manual:afternoon_charge",
) -> None:
    """Run afternoon grid charge routine."""
    entry = resolve_entry(hass, entry_id)
    if entry is None:
        return
    strategy = AfternoonChargeStrategy(hass, entry_id=entry_id, margin=margin)
    async with afternoon_charge_lock(hass, entry), active_decision_audit(
        hass, entry, trigger=trigger
    ):
        await strategy.run()


def _simulate_afternoon(
    *,
    forecasts: ForecastData,
    bc: BatteryConfig,
    current_soc: float,
    day_buy_start_hour: int,
    day_buy_end_hour: int,
    sell_start_hour: int,
    protection_rate_kwh: float,
    arbitrage_rate_kwh: float,
    virtual_sale_kwh: float,
    hold_battery: bool = False,
) -> _SimulationResult:
    """Simulate hourly physical battery, load, PV and planned grid flows.

    With `hold_battery` the battery supplies the load up to 22:00 only from
    energy above the held level (its starting energy, raised by grid charging):
    the house runs from the grid, as it does while Running From Grid, but PV
    stored above the held level is still used. After 22:00 the hold is over.
    """
    capacity_kwh = soc_to_kwh(100.0, bc.capacity_ah, bc.voltage)
    min_energy_kwh = capacity_kwh * bc.min_soc / 100.0
    max_energy_kwh = capacity_kwh * bc.max_soc / 100.0
    energy_kwh = min(max(capacity_kwh * current_soc / 100.0, 0.0), capacity_kwh)
    efficiency = bc.efficiency / 100.0
    if capacity_kwh <= 0 or efficiency <= 0:
        efficiency = 0.0
    planned_charge_current_a = (
        min(
            ceil(
                (protection_rate_kwh + arbitrage_rate_kwh)
                * efficiency
                * 1000.0
                / bc.voltage
            ),
            int(bc.max_charge_current),
        )
        if bc.voltage > 0
        and protection_rate_kwh + arbitrage_rate_kwh > _EPSILON_KWH
        else 0
    )

    horizon_hours = build_hour_window(forecasts.start_hour, forecasts.end_hour)
    charge_hours = set(build_hour_window(day_buy_start_hour, day_buy_end_hour))
    held_hours = (
        set(build_hour_window(forecasts.start_hour, NIGHT_BUY_WINDOW_START_HOUR))
        if hold_battery
        else set()
    )
    hold_floor_kwh = energy_kwh
    sell_applied = False
    consumption_total = 0.0
    pv_surplus_total = 0.0
    load_grid_import_total = 0.0
    protection_grid_total = 0.0
    arbitrage_grid_total = 0.0
    pv_stored_total = 0.0
    grid_stored_total = 0.0
    export_total = 0.0
    virtual_sale_delivered = 0.0
    charge_window_peak_soc = (
        energy_kwh / capacity_kwh * 100.0 if capacity_kwh > 0 else current_soc
    )
    pv_stored_by_hour: list[float] = []
    trace: list[dict[str, float | int]] = []

    for hour in horizon_hours:
        start_energy_kwh = energy_kwh
        sale_delivered_kwh = 0.0
        if hour == sell_start_hour and not sell_applied and virtual_sale_kwh > 0:
            available_sale_kwh = max(energy_kwh - min_energy_kwh, 0.0) * efficiency
            sale_delivered_kwh = min(virtual_sale_kwh, available_sale_kwh)
            energy_kwh -= sale_delivered_kwh / efficiency
            virtual_sale_delivered += sale_delivered_kwh
            sell_applied = True

        grid_capacity_stored_kwh = 0.0
        protection_source_kwh = 0.0
        protection_stored_kwh = 0.0
        if hour in charge_hours and efficiency > 0:
            current_hour_soc = energy_kwh / capacity_kwh * 100.0
            grid_capacity_stored_kwh = calculate_hourly_charge_capacity(
                current_hour_soc,
                bc.max_soc,
                bc.capacity_ah,
                bc.voltage,
                max_current_a=planned_charge_current_a,
            )
            protection_requested_stored = protection_rate_kwh * efficiency
            protection_stored_kwh = min(
                protection_requested_stored,
                grid_capacity_stored_kwh,
                max(max_energy_kwh - energy_kwh, 0.0),
            )
            protection_source_kwh = protection_stored_kwh / efficiency
            energy_kwh += protection_stored_kwh
            protection_grid_total += protection_source_kwh
            grid_stored_total += protection_stored_kwh
            grid_capacity_stored_kwh -= protection_stored_kwh
            charge_window_peak_soc = max(
                charge_window_peak_soc,
                energy_kwh / capacity_kwh * 100.0,
            )

        demand_kwh = hourly_demand(
            hour,
            hourly_usage=forecasts.hourly_usage,
            heat_pump_hourly=forecasts.heat_pump_hourly,
            losses_hourly=forecasts.losses_hourly,
            margin=forecasts.margin,
        )
        pv_kwh = max(forecasts.pv_forecast_hourly.get(hour, 0.0), 0.0)
        consumption_total += demand_kwh
        pv_direct_kwh = min(pv_kwh, demand_kwh)
        deficit_kwh = max(demand_kwh - pv_direct_kwh, 0.0)
        pv_surplus_kwh = max(pv_kwh - pv_direct_kwh, 0.0)
        pv_surplus_total += pv_surplus_kwh

        battery_to_load_kwh = 0.0
        load_grid_import_kwh = deficit_kwh
        if deficit_kwh > 0 and efficiency > 0:
            load_floor_kwh = (
                max(min_energy_kwh, hold_floor_kwh)
                if hour in held_hours
                else min_energy_kwh
            )
            available_load_kwh = max(energy_kwh - load_floor_kwh, 0.0) * efficiency
            battery_to_load_kwh = min(deficit_kwh, available_load_kwh)
            energy_kwh -= battery_to_load_kwh / efficiency
            load_grid_import_kwh -= battery_to_load_kwh
        load_grid_import_total += load_grid_import_kwh

        pv_stored_kwh = 0.0
        pv_input_stored_kwh = 0.0
        if pv_surplus_kwh > 0 and efficiency > 0:
            pv_input_stored_kwh = min(
                pv_surplus_kwh,
                max(max_energy_kwh - energy_kwh, 0.0) / efficiency,
            )
            pv_stored_kwh = pv_input_stored_kwh * efficiency
            energy_kwh += pv_stored_kwh
            pv_stored_total += pv_stored_kwh
        pv_stored_by_hour.append(pv_stored_kwh)
        exported_kwh = pv_surplus_kwh - pv_input_stored_kwh
        export_total += exported_kwh

        arbitrage_source_kwh = 0.0
        arbitrage_stored_kwh = 0.0
        if hour in charge_hours and efficiency > 0:
            arbitrage_requested_stored = arbitrage_rate_kwh * efficiency
            arbitrage_stored_kwh = min(
                arbitrage_requested_stored,
                grid_capacity_stored_kwh,
                max(max_energy_kwh - energy_kwh, 0.0),
            )
            arbitrage_source_kwh = arbitrage_stored_kwh / efficiency
            energy_kwh += arbitrage_stored_kwh
            hold_floor_kwh = max(hold_floor_kwh, energy_kwh)
            arbitrage_grid_total += arbitrage_source_kwh
            grid_stored_total += arbitrage_stored_kwh
            charge_window_peak_soc = max(
                charge_window_peak_soc,
                energy_kwh / capacity_kwh * 100.0,
            )

        trace.append(
            {
                "hour": hour,
                "day_offset": int(
                    forecasts.end_hour < forecasts.start_hour
                    and hour < forecasts.start_hour
                ),
                "start_soc": round(start_energy_kwh / capacity_kwh * 100.0, 2),
                "pv_kwh": round(pv_kwh, 3),
                "demand_kwh": round(demand_kwh, 3),
                "protection_grid_charge_kwh": round(protection_source_kwh, 3),
                "arbitrage_grid_charge_kwh": round(arbitrage_source_kwh, 3),
                "battery_to_load_kwh": round(battery_to_load_kwh, 3),
                "load_grid_import_kwh": round(load_grid_import_kwh, 3),
                "pv_stored_kwh": round(pv_stored_kwh, 3),
                "forecast_export_kwh": round(exported_kwh, 3),
                "virtual_sale_kwh": round(sale_delivered_kwh, 3),
                "end_soc": round(energy_kwh / capacity_kwh * 100.0, 2),
            }
        )

    projected_end_soc = (
        energy_kwh / capacity_kwh * 100.0 if capacity_kwh > 0 else current_soc
    )
    return _SimulationResult(
        forecast_consumption_kwh=consumption_total,
        forecast_pv_surplus_kwh=pv_surplus_total,
        projected_load_grid_import_kwh=load_grid_import_total,
        projected_end_soc=projected_end_soc,
        physical_free_space_end_kwh=max(max_energy_kwh - energy_kwh, 0.0),
        protection_grid_charge_kwh=protection_grid_total,
        arbitrage_grid_charge_kwh=arbitrage_grid_total,
        pv_stored_kwh=pv_stored_total,
        grid_charge_stored_kwh=grid_stored_total,
        forecast_export_kwh=export_total,
        virtual_sale_kwh=virtual_sale_delivered,
        unserved_virtual_sale_kwh=max(
            virtual_sale_kwh - virtual_sale_delivered,
            0.0,
        ),
        charge_window_peak_soc=charge_window_peak_soc,
        planned_charge_current_a=float(planned_charge_current_a),
        pv_stored_by_hour=pv_stored_by_hour,
        hourly_trace=trace,
    )


def _requested_grid_was_accepted(
    simulation: _SimulationResult,
    *,
    protection_rate_kwh: float,
    arbitrage_rate_kwh: float,
    charge_hour_count: int,
) -> bool:
    """Return whether every uniformly planned grid kWh was stored."""
    return (
        abs(
            simulation.protection_grid_charge_kwh
            - protection_rate_kwh * charge_hour_count
        )
        <= _EPSILON_KWH
        and abs(
            simulation.arbitrage_grid_charge_kwh
            - arbitrage_rate_kwh * charge_hour_count
        )
        <= _EPSILON_KWH
    )


def _max_uniform_rate(
    *,
    simulate: Callable[[float], _SimulationResult],
    upper_rate_kwh: float,
    current_rate_step_kwh: float,
    accepted: Callable[[_SimulationResult, float], bool],
) -> float:
    """Find the largest acceptable rate across discrete charge-current bands."""
    if current_rate_step_kwh <= 0:
        return 0.0

    best_rate_kwh = 0.0
    band_count = ceil(upper_rate_kwh / current_rate_step_kwh)
    for current_a in range(1, band_count + 1):
        lower_rate_kwh = (current_a - 1) * current_rate_step_kwh
        high_rate_kwh = min(
            current_a * current_rate_step_kwh,
            upper_rate_kwh,
        )
        accepted_rate_kwh: float | None = None
        if accepted(simulate(high_rate_kwh), high_rate_kwh):
            accepted_rate_kwh = high_rate_kwh
        else:
            low_rate_kwh = lower_rate_kwh
            for _ in range(_SEARCH_ITERATIONS):
                midpoint = (low_rate_kwh + high_rate_kwh) / 2.0
                if accepted(simulate(midpoint), midpoint):
                    accepted_rate_kwh = midpoint
                    low_rate_kwh = midpoint
                else:
                    high_rate_kwh = midpoint
        if accepted_rate_kwh is not None:
            best_rate_kwh = max(best_rate_kwh, accepted_rate_kwh)
    return best_rate_kwh


def _build_afternoon_plan(
    config: dict[str, Any],
    *,
    windows: MarketWindows,
    forecasts: ForecastData,
    bc: BatteryConfig,
    current_soc: float,
    day_buy_start_hour: int,
    day_buy_end_hour: int,
    sell_start_hour: int,
    allow_protection: bool = True,
) -> _AfternoonPlan:
    """Plan protection first, then PV capacity, then physical arbitrage."""
    charge_hours = build_hour_window(day_buy_start_hour, day_buy_end_hour)
    charge_hour_count = len(charge_hours)
    efficiency = bc.efficiency / 100.0
    max_source_rate_kwh = (
        bc.max_charge_current * bc.voltage / 1000.0 / efficiency
        if efficiency > 0
        else 0.0
    )
    current_rate_step_kwh = (
        bc.voltage / 1000.0 / efficiency if efficiency > 0 else 0.0
    )

    def simulate_protection(rate_kwh: float) -> _SimulationResult:
        return _simulate_afternoon(
            forecasts=forecasts,
            bc=bc,
            current_soc=current_soc,
            day_buy_start_hour=day_buy_start_hour,
            day_buy_end_hour=day_buy_end_hour,
            sell_start_hour=sell_start_hour,
            protection_rate_kwh=rate_kwh,
            arbitrage_rate_kwh=0.0,
            virtual_sale_kwh=0.0,
            hold_battery=not allow_protection,
        )

    no_grid_simulation = simulate_protection(0.0)
    capacity_kwh = soc_to_kwh(100.0, bc.capacity_ah, bc.voltage)
    initial_energy_kwh = min(
        max(capacity_kwh * current_soc / 100.0, 0.0),
        capacity_kwh,
    )
    initial_floor_deficit_kwh = max(
        capacity_kwh * bc.min_soc / 100.0 - initial_energy_kwh,
        0.0,
    )

    def protection_is_satisfied(result: _SimulationResult) -> bool:
        """Return whether load demand and an initially breached floor are covered."""
        return (
            result.projected_load_grid_import_kwh <= _EPSILON_KWH
            and result.protection_grid_charge_kwh * efficiency
            >= initial_floor_deficit_kwh - _EPSILON_KWH
        )

    if not allow_protection or protection_is_satisfied(no_grid_simulation):
        # Nothing to buy for consumption: the Demand Window Price blocks it,
        # or the battery and PV already cover the load.
        protection_rate_kwh = 0.0
        protection_feasible = True
        protection_simulation = no_grid_simulation
    elif charge_hour_count == 0 or max_source_rate_kwh <= 0:
        protection_rate_kwh = 0.0
        protection_feasible = False
        protection_simulation = no_grid_simulation
    else:
        max_protection_rate = _max_uniform_rate(
            simulate=simulate_protection,
            upper_rate_kwh=max_source_rate_kwh,
            current_rate_step_kwh=current_rate_step_kwh,
            accepted=lambda result, rate: _requested_grid_was_accepted(
                result,
                protection_rate_kwh=rate,
                arbitrage_rate_kwh=0.0,
                charge_hour_count=charge_hour_count,
            ),
        )
        max_protection_simulation = simulate_protection(max_protection_rate)
        protection_feasible = (
            protection_is_satisfied(max_protection_simulation)
        )
        if protection_feasible:
            low = 0.0
            high = max_protection_rate
            for _ in range(_SEARCH_ITERATIONS):
                midpoint = (low + high) / 2.0
                result = simulate_protection(midpoint)
                if protection_is_satisfied(result):
                    high = midpoint
                else:
                    low = midpoint
            protection_rate_kwh = high
            protection_simulation = simulate_protection(protection_rate_kwh)
        else:
            protection_rate_kwh = max_protection_rate
            protection_simulation = max_protection_simulation

    uncovered_reserve_deficit_kwh = (
        protection_simulation.projected_load_grid_import_kwh
        + max(
            initial_floor_deficit_kwh
            - protection_simulation.protection_grid_charge_kwh * efficiency,
            0.0,
        )
    )
    arbitrage_details: dict[str, float | str] = {
        "arbitrage_reason": "not_applicable"
    }
    arbitrage_rate_kwh = 0.0
    final_simulation = protection_simulation

    if not protection_feasible:
        arbitrage_details["arbitrage_reason"] = "protection_infeasible"
    else:
        sell_price = windows.evening_sell.primary.price
        if sell_price is None:
            arbitrage_details["arbitrage_reason"] = "missing_sell_price"
        else:
            margin_ok, margin_details = resolve_arbitrage_margin_gate(
                sell_price,
                float(config.get(CONF_MIN_ARBITRAGE_PRICE, 0.0) or 0.0),
                windows.day_buy,
            )
            arbitrage_details.update(margin_details)
            horizon_hours = build_hour_window(
                forecasts.start_hour,
                forecasts.end_hour,
            )
            sell_index = (
                horizon_hours.index(sell_start_hour)
                if sell_start_hour in horizon_hours
                else -1
            )
            last_charge_index = charge_hour_count - 1
            if margin_ok and (
                sell_index < 0 or sell_index <= last_charge_index
            ):
                arbitrage_details["arbitrage_reason"] = (
                    "sell_window_outside_horizon"
                )
            elif margin_ok and charge_hour_count == 0:
                arbitrage_details["arbitrage_reason"] = "missing_charge_window"
            elif margin_ok and charge_hour_count > 0:

                def simulate_arbitrage(rate_kwh: float) -> _SimulationResult:
                    virtual_sale_kwh = (
                        rate_kwh * charge_hour_count * efficiency * efficiency
                    )
                    return _simulate_afternoon(
                        forecasts=forecasts,
                        bc=bc,
                        current_soc=current_soc,
                        day_buy_start_hour=day_buy_start_hour,
                        day_buy_end_hour=day_buy_end_hour,
                        sell_start_hour=sell_start_hour,
                        protection_rate_kwh=protection_rate_kwh,
                        arbitrage_rate_kwh=rate_kwh,
                        virtual_sale_kwh=virtual_sale_kwh,
                        hold_battery=not allow_protection,
                    )

                def arbitrage_is_feasible(
                    result: _SimulationResult,
                    rate_kwh: float,
                ) -> bool:
                    requested_sale_kwh = (
                        rate_kwh
                        * charge_hour_count
                        * efficiency
                        * efficiency
                    )
                    return (
                        _requested_grid_was_accepted(
                            result,
                            protection_rate_kwh=protection_rate_kwh,
                            arbitrage_rate_kwh=rate_kwh,
                            charge_hour_count=charge_hour_count,
                        )
                        and all(
                            candidate_stored_kwh
                            >= protected_stored_kwh - _EPSILON_KWH
                            for candidate_stored_kwh, protected_stored_kwh in zip(
                                result.pv_stored_by_hour,
                                protection_simulation.pv_stored_by_hour,
                                strict=True,
                            )
                        )
                        and result.projected_load_grid_import_kwh
                        <= protection_simulation.projected_load_grid_import_kwh
                        + _EPSILON_KWH
                        and result.unserved_virtual_sale_kwh <= _EPSILON_KWH
                        and abs(result.virtual_sale_kwh - requested_sale_kwh)
                        <= _EPSILON_KWH
                    )

                arbitrage_rate_kwh = _max_uniform_rate(
                    simulate=simulate_arbitrage,
                    upper_rate_kwh=max_source_rate_kwh,
                    current_rate_step_kwh=current_rate_step_kwh,
                    accepted=arbitrage_is_feasible,
                )
                final_simulation = simulate_arbitrage(arbitrage_rate_kwh)
                if (
                    final_simulation.arbitrage_grid_charge_kwh
                    <= _EPSILON_KWH
                ):
                    arbitrage_rate_kwh = 0.0
                    final_simulation = protection_simulation
                    arbitrage_details["arbitrage_reason"] = (
                        "no_physical_capacity"
                    )
                else:
                    arbitrage_details["arbitrage_reason"] = "enabled"

    return _AfternoonPlan(
        protection_grid_charge_kwh=final_simulation.protection_grid_charge_kwh,
        arbitrage_grid_charge_kwh=final_simulation.arbitrage_grid_charge_kwh,
        uncovered_reserve_deficit_kwh=uncovered_reserve_deficit_kwh,
        simulation=final_simulation,
        arbitrage_details=arbitrage_details,
    )

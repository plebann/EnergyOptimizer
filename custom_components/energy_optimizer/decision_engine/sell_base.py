"""Shared base strategy for sell decision engine flows."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, floor, isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_DAILY_GRID_EXPORT_SENSOR,
    CONF_EXPORT_POWER_ENTITY,
    CONF_MAX_DISCHARGE_POWER,
    CONF_MAX_EXPORT_POWER,
    CONF_MIN_ARBITRAGE_PRICE,
    CONF_PV_PRODUCTION_SENSOR,
    CONF_WORK_MODE_ENTITY,
    DEFAULT_MAX_EXPORT_POWER,
    DOMAIN,
    STORAGE_KEY_SELL_RESTORE,
    STORAGE_VERSION_SELL_RESTORE,
    WORK_MODE_EXPORT_FIRST,
)
from ..controllers.inverter import (
    set_discharge_current,
    set_export_power,
    set_program_soc,
    set_work_mode,
)
from ..helpers import get_float_state_info
from ..market_windows import MarketWindowResolver, ResolvedMarketWindow
from ..service_handlers.charge_completion import (
    morning_charge_lock,
    program_held_by_charge_completion,
)
from ..utils.decision_dump import record_input, record_step
from ..utils.logging import DecisionOutcome, log_decision_unified
from ..utils.time_window import build_hour_window
from .common import (
    BatteryConfig,
    MarketWindowReader,
    get_battery_config,
    get_required_current_soc_state,
    resolve_arbitrage_margin_gate,
    resolve_entry,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def usable_kwh_reading(value: float | None, error: object | None) -> float | None:
    """Return a readable, finite, non-negative kWh value."""
    if error is not None or value is None or not isfinite(value) or value < 0.0:
        return None
    return value


@dataclass(frozen=True, slots=True)
class SellRequest:
    """Deferred sell request with planned AC export and sell-window AC demand."""

    surplus_kwh: float
    required_kwh: float
    build_outcome_fn: Callable[[float, float, float], DecisionOutcome]
    build_no_action_fn: Callable[[float], DecisionOutcome]
    skip_restore: bool = False
    sell_window_consumption_kwh: float = 0.0
    sell_window_duration_hours: float = 1.0
    daily_pv_generation_kwh: float | None = None
    # None skips the Daily Export Budget cap.


@dataclass(frozen=True, slots=True)
class SellRegulator:
    """Inverter regulator selected for one sell execution."""

    kind: str
    entity_id: str | None
    value: float
    previous_value: float | None


class BaseSellStrategy(MarketWindowReader, ABC):
    """Template-method base for sell decision strategies."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str | None,
        margin: float | None,
        resolver: MarketWindowResolver | None = None,
    ) -> None:
        """Initialize strategy with runtime inputs."""
        self.hass = hass
        self._entry_id = entry_id
        self._raw_margin = margin
        self._injected_resolver = resolver

        self.entry: ConfigEntry
        self.config: dict[str, Any]
        self.battery_config: BatteryConfig
        self.current_soc: float
        self.prog_soc_entity: str
        self.original_prog_soc: float
        self.restore_hour: int
        self._sell_window_end: datetime | None = None
        self._restore_at: datetime | None = None
        self.price: float
        self.threshold_price: float
        self.margin: float
        self.integration_context: Context
        self._now_hour: int
        self._arbitrage_margin_ok: bool
        self._arbitrage_gate_details: dict[str, float | str]

    @property
    @abstractmethod
    def scenario_name(self) -> str:
        """Scenario display name used in outcomes and logs."""

    @property
    @abstractmethod
    def sell_type(self) -> str:
        """Sell type identifier persisted for restore path."""

    @property
    def clamp_surplus_to_pv(self) -> bool:
        """Whether to clamp surplus by today's PV production."""
        return False

    @property
    @abstractmethod
    def arbitrage_buy_reference(self) -> ResolvedMarketWindow:
        """Return the Arbitrage Buy Reference window of this run's snapshot."""

    def _get_target_soc_floor(self, *, surplus_kwh: float) -> float:
        """Return minimal target SOC clamp for current strategy context."""
        return self.battery_config.min_soc

    @abstractmethod
    def _get_prog_soc_state(self) -> tuple[str, float] | None:
        """Return configured program SOC entity and current value."""

    @abstractmethod
    def _get_price(self) -> float | None:
        """Return current price metric used by strategy."""

    @abstractmethod
    def _resolve_sell_hour(self) -> int:
        """Return configured sell hour used to compute restore hour."""

    async def _on_price_unavailable(self) -> bool:
        """Handle unavailable price sensor. Return True to continue execution, False to abort.

        Subclasses may override to implement fallback behaviour when the price
        sensor is temporarily or permanently unavailable.  The default
        behaviour is to abort the run silently (current historical behaviour).
        """
        return False

    async def _check_early_exit(self) -> DecisionOutcome | None:
        """Optional early-exit hook executed before evaluation."""
        return None

    def _resolve_arbitrage_margin_gate(self) -> tuple[bool, dict[str, float | str]]:
        """Resolve the shared Arbitrage Margin gate for high-price sell paths."""
        return resolve_arbitrage_margin_gate(
            self.price,
            self.threshold_price,
            self.arbitrage_buy_reference,
        )

    def _arbitrage_gate_details_for_outcome(self) -> dict[str, float | str]:
        """Return Arbitrage Margin details suitable for outcome payloads."""
        if getattr(self, "_price_unavailable", False):
            return {}
        return dict(self._arbitrage_gate_details)

    def _executing_sell_window_end(self) -> datetime | None:
        """Return the end of the window this invocation actually selected."""
        if self.sell_type != "evening":
            return None
        current_window = getattr(self, "_current_window", None)
        return current_window.end if current_window is not None else None

    def _apply_arbitrage_gate_details(
        self, outcome: DecisionOutcome
    ) -> DecisionOutcome:
        """Augment an outcome with shared Arbitrage Margin diagnostics."""
        if details := self._arbitrage_gate_details_for_outcome():
            outcome.details.update(details)
        return outcome

    @staticmethod
    def _apply_history_window(
        outcome: DecisionOutcome,
        *,
        start_hour: int,
        end_hour: int,
        end_kind: str,
        purpose: str = "sr",
    ) -> DecisionOutcome:
        """Attach the final compact energy horizon to a sell outcome."""
        hour_window = build_hour_window(start_hour, end_hour)
        end_day_offset = int(end_hour < start_hour)
        outcome.details.update(
            {
                "window_start_hour": start_hour,
                "window_end_hour": end_hour,
                "window_end_day_offset": end_day_offset,
                "window_duration_hours": len(hour_window),
                "window_hours": hour_window,
            }
        )
        outcome.history_windows = [
            [
                purpose,
                start_hour,
                "next_h",
                end_hour % 24,
                end_kind,
                bool(end_day_offset),
            ]
        ]
        return outcome

    def _get_battery_config(self) -> BatteryConfig:
        """Return strategy battery configuration."""
        return get_battery_config(self.config)

    def _build_missing_soc_outcome(self) -> DecisionOutcome | None:
        """Build an optional outcome when the required SOC input is unavailable."""
        return None

    def _discharge_efficiency(self) -> float:
        """Return battery discharge efficiency normalized to a 0..1 fraction."""
        configured_efficiency = self.battery_config.efficiency
        return (
            configured_efficiency
            if 0.0 < configured_efficiency <= 1.0
            else configured_efficiency / 100.0
        )

    def _resolve_sell_regulator(
        self,
        surplus_kwh: float,
        *,
        duration_hours: float = 1.0,
        demand_kwh: float = 0.0,
    ) -> SellRegulator:
        """Return the regulator used to control this sell execution."""
        entity_id = self.config.get(CONF_EXPORT_POWER_ENTITY)
        previous_value: float | None = None
        if entity_id:
            previous_value, _, _ = get_float_state_info(self.hass, str(entity_id))
        max_export_power = float(
            self.config.get(CONF_MAX_EXPORT_POWER, DEFAULT_MAX_EXPORT_POWER)
            or DEFAULT_MAX_EXPORT_POWER
        )
        max_export_power = max(max_export_power, 0.0)
        export_power_w = min(
            ceil((surplus_kwh / duration_hours) * 100.0) * 10.0,
            max_export_power,
        )
        return SellRegulator(
            kind="export_power",
            entity_id=str(entity_id) if entity_id else None,
            value=export_power_w,
            previous_value=previous_value,
        )

    @abstractmethod
    async def _evaluate_sell(self) -> DecisionOutcome | SellRequest:
        """Evaluate branch logic and return outcome or execution request."""

    async def _log_outcome(self, outcome: DecisionOutcome) -> None:
        """Log outcome in a single unified place."""
        await log_decision_unified(
            self.hass,
            self.entry,
            outcome,
            context=self.integration_context,
            logger=_LOGGER,
        )

    def _on_sell_decision_declined(
        self,
    ) -> Awaitable[DecisionOutcome | None] | None:
        """Allow a strategy to restore expired state after any declined sell path."""
        return None

    async def _handle_declined_sell(self) -> None:
        """Log any safety restore required after a sell decision declines."""
        pending_outcome = self._on_sell_decision_declined()
        outcome = await pending_outcome if pending_outcome is not None else None
        if outcome is not None:
            await self._log_outcome(outcome)

    async def _get_existing_restore_payload(self) -> dict[str, Any] | None:
        """Return existing restore payload from memory or persisted storage."""
        entry_data = self.hass.data[DOMAIN][self.entry.entry_id]
        existing_restore = entry_data.get("sell_restore")
        if isinstance(existing_restore, dict):
            return existing_restore

        store: Store[dict[str, Any]] = Store(
            self.hass,
            STORAGE_VERSION_SELL_RESTORE,
            f"{STORAGE_KEY_SELL_RESTORE}.{self.entry.entry_id}",
        )
        stored_restore = await store.async_load()
        if isinstance(stored_restore, dict):
            entry_data["sell_restore"] = stored_restore
            return stored_restore

        return None

    async def run(self) -> None:
        """Execute common sell workflow and delegate decision logic to subclass."""
        if not await self._setup_sell_run():
            await self._handle_declined_sell()
            return

        if not await self._prepare_sell_evaluation():
            await self._handle_declined_sell()
            return

        early_outcome = await self._check_early_exit()
        if early_outcome is not None:
            await self._log_outcome(early_outcome)
            if early_outcome.action_type != "sell_restore":
                await self._handle_declined_sell()
            return

        evaluation = await self._evaluate_sell()
        if isinstance(evaluation, SellRequest):
            await self._execute_sell(evaluation, skip_restore=evaluation.skip_restore)
            return

        await self._log_outcome(evaluation)
        if evaluation.action_type != "sell_restore":
            await self._handle_declined_sell()

    async def _setup_sell_run(self) -> bool:
        """Resolve entry and required SOC state before evaluating a sell."""
        self.windows = self._resolver.windows()
        self.integration_context = Context()

        entry = resolve_entry(self.hass, self._entry_id)
        if entry is None:
            return False
        self.entry = entry
        self.config = dict(entry.data)

        current_soc_state = get_required_current_soc_state(self.hass, self.config)
        if current_soc_state is None:
            if outcome := self._build_missing_soc_outcome():
                await self._log_outcome(outcome)
            return False
        soc_entity, self.current_soc = current_soc_state
        soc_state = self.hass.states.get(soc_entity)
        record_input(
            "battery_soc_snapshot",
            source=soc_entity,
            value={
                "soc": self.current_soc,
                "last_updated": (
                    soc_state.last_updated.isoformat()
                    if soc_state is not None
                    else None
                ),
            },
        )

        prog_soc_state = self._get_prog_soc_state()
        if prog_soc_state is None:
            return False
        self.prog_soc_entity, self.original_prog_soc = prog_soc_state

        self._setup_restore_checkpoint()
        return True

    def _setup_restore_checkpoint(self) -> None:
        """Set restore metadata for the window this invocation actually executes."""
        sell_hour = self._resolve_sell_hour()
        self.restore_hour = (sell_hour + 1) % 24
        sell_window_end = self._executing_sell_window_end()
        restore_at = (
            sell_window_end + timedelta(seconds=1)
            if sell_window_end is not None
            else None
        )
        if sell_window_end is not None and self.sell_type == "evening":
            next_window = next(
                (
                    window
                    for window in (
                        self.windows.evening_sell.primary,
                        self.windows.evening_sell.secondary,
                    )
                    if window is not None
                    and dt_util.as_utc(window.start) == dt_util.as_utc(sell_window_end)
                ),
                None,
            )
            if next_window is not None:
                restore_at = next_window.end + timedelta(seconds=1)
        self._sell_window_end = sell_window_end
        self._restore_at = restore_at

    async def _prepare_sell_evaluation(self) -> bool:
        """Resolve price, battery configuration, and shared gates for evaluation."""
        price = self._get_price()
        if price is None:
            if not await self._on_price_unavailable():
                return False
        else:
            self.price = price

        self.threshold_price = float(
            self.config.get(CONF_MIN_ARBITRAGE_PRICE, 0.0) or 0.0
        )
        self.margin = self._raw_margin if self._raw_margin is not None else 1.1
        self.battery_config = self._get_battery_config()
        self._now_hour = dt_util.as_local(dt_util.utcnow()).hour
        self._arbitrage_margin_ok = False
        self._arbitrage_gate_details = {}
        if not getattr(self, "_price_unavailable", False):
            self._arbitrage_margin_ok, self._arbitrage_gate_details = (
                self._resolve_arbitrage_margin_gate()
            )
        return True

    def _apply_daily_export_cap(
        self, surplus_kwh: float, daily_pv_generation_kwh: float
    ) -> tuple[float, float | None, float | None]:
        """Cap surplus by remaining PV allowance; expect a sanitized PV budget."""
        meter_entity = self.config.get(CONF_DAILY_GRID_EXPORT_SENSOR)
        if not meter_entity:
            exported_today = None
            raw_exported_today = None
            meter_error = None
        else:
            exported_today, raw_exported_today, meter_error = get_float_state_info(
                self.hass, str(meter_entity)
            )
        valid_exported_today = usable_kwh_reading(exported_today, meter_error)
        remaining_budget = (
            max(0.0, daily_pv_generation_kwh - valid_exported_today)
            if valid_exported_today is not None
            else None
        )
        valid_meter = remaining_budget is not None
        if remaining_budget is None:
            if meter_entity:
                _LOGGER.warning(
                    "Daily grid export sensor %s has unusable value %r; skipping daily PV cap",
                    meter_entity,
                    raw_exported_today,
                )
            capped_surplus = surplus_kwh
        else:
            capped_surplus = min(surplus_kwh, remaining_budget)
        record_step(
            "sell_daily_export_cap",
            kind="gate",
            inputs={
                "daily_pv_generation_kwh": daily_pv_generation_kwh,
                "daily_export_entity": meter_entity,
                "exported_today_raw": raw_exported_today,
            },
            result={
                "exported_today_kwh": exported_today if valid_meter else None,
                "remaining_budget_kwh": remaining_budget,
                "cap_reduced_request": capped_surplus < surplus_kwh,
                "cap_applied": valid_meter,
            },
        )
        return (
            capped_surplus,
            remaining_budget,
            valid_exported_today,
        )

    async def _execute_sell(
        self, request: SellRequest, *, skip_restore: bool = False
    ) -> None:
        """Run the sell write transaction under the shared per-entry lock."""
        async with morning_charge_lock(self.hass, self.entry):
            succeeded = await self._execute_sell_locked(
                request, skip_restore=skip_restore
            )
        if not succeeded:
            await self._handle_declined_sell()
            return
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        callback = (
            entry_data.get("sell_restore_schedule_callback")
            if isinstance(entry_data, dict)
            else None
        )
        if callable(callback):
            callback()

    async def _execute_sell_locked(  # NOSONAR(S3776) shared sell tail, splitting it is out of scope for the format change
        self, request: SellRequest, *, skip_restore: bool = False
    ) -> bool:
        """Execute the shared sell tail while holding the per-entry lock."""
        original_surplus_kwh = request.surplus_kwh
        surplus_kwh = original_surplus_kwh
        remaining_daily_budget: float | None = None
        pv_budget = 0.0
        exported_today: float | None = None
        daily_export_diagnostics: dict[str, float | bool | None] = {}
        if request.daily_pv_generation_kwh is not None:
            pv_budget = request.daily_pv_generation_kwh
            if not isfinite(pv_budget) or pv_budget < 0.0:
                pv_budget = 0.0
            surplus_kwh, remaining_daily_budget, exported_today = (
                self._apply_daily_export_cap(surplus_kwh, pv_budget)
            )
            daily_export_diagnostics = {
                "daily_pv_generation_kwh": round(pv_budget, 3),
                "daily_grid_exported_today_kwh": (
                    round(exported_today, 3) if exported_today is not None else None
                ),
                "daily_pv_remaining_budget_kwh": (
                    round(remaining_daily_budget, 3)
                    if remaining_daily_budget is not None
                    else None
                ),
                "daily_export_cap_applied": remaining_daily_budget is not None,
                "daily_export_cap_reduced": remaining_daily_budget is not None
                and surplus_kwh < original_surplus_kwh,
            }

        if self.clamp_surplus_to_pv and remaining_daily_budget is None:
            pv_production_entity = self.config.get(CONF_PV_PRODUCTION_SENSOR)
            if pv_production_entity:
                pv_value, _pv_raw, pv_error = get_float_state_info(
                    self.hass,
                    str(pv_production_entity),
                )
                usable_pv_value = usable_kwh_reading(pv_value, pv_error)
                if usable_pv_value is not None:
                    if surplus_kwh > usable_pv_value:
                        _LOGGER.info(
                            "Clamping surplus from %.2f kWh to today's PV production %.2f kWh",
                            surplus_kwh,
                            usable_pv_value,
                        )
                    surplus_kwh = min(surplus_kwh, usable_pv_value)

        if (
            remaining_daily_budget is not None
            and exported_today is not None
            and surplus_kwh <= 0.0
        ):
            outcome = request.build_no_action_fn(0.0)
            outcome.reason = (
                f"Daily Export Budget exhausted: {pv_budget:.3f} kWh of PV "
                f"energy today, {exported_today:.3f} kWh already exported"
            )
            outcome.details.update(daily_export_diagnostics)
            outcome.details["executable_export_ac_kwh"] = 0.0
            await self._log_outcome(outcome)
            return False

        duration_hours = request.sell_window_duration_hours
        if duration_hours <= 0.0:
            _LOGGER.error(
                "%s sell has invalid window duration %.3f hours",
                self.sell_type,
                duration_hours,
            )
            outcome = request.build_no_action_fn(surplus_kwh)
            outcome.details.update(daily_export_diagnostics)
            await self._log_outcome(outcome)
            return False

        efficiency = self._discharge_efficiency()
        if efficiency <= 0.0:
            _LOGGER.error(
                "%s sell has invalid discharge efficiency %.3f",
                self.sell_type,
                efficiency,
            )
            outcome = request.build_no_action_fn(surplus_kwh)
            outcome.details.update(daily_export_diagnostics)
            await self._log_outcome(outcome)
            return False

        max_discharge_kw = self.config.get(CONF_MAX_DISCHARGE_POWER)
        if max_discharge_kw is not None:
            max_discharge_kw = float(max_discharge_kw or 0.0)
            if max_discharge_kw > 0:
                window_demand_kwh = max(0.0, request.sell_window_consumption_kwh)
                dc_energy_kwh = max(0.0, max_discharge_kw * efficiency * duration_hours)
                max_sell_kwh = max(0.0, dc_energy_kwh - window_demand_kwh)
                if max_sell_kwh <= 0.0:
                    _LOGGER.info(
                        "%s sell skipped: DC limit %.2f kW leaves no sellable energy "
                        "(window demand %.3f kWh, DC energy %.3f kWh)",
                        self.sell_type,
                        max_discharge_kw,
                        request.sell_window_consumption_kwh,
                        dc_energy_kwh,
                    )
                    outcome = request.build_no_action_fn(surplus_kwh)
                    outcome.details.update(daily_export_diagnostics)
                    await self._log_outcome(outcome)
                    return False
                if surplus_kwh > max_sell_kwh:
                    _LOGGER.info(
                        "%s sell clamped from %.2f kWh to %.2f kWh by DC discharge "
                        "power limit %.2f kW",
                        self.sell_type,
                        surplus_kwh,
                        max_sell_kwh,
                        max_discharge_kw,
                    )
                surplus_kwh = min(surplus_kwh, max_sell_kwh)

        max_export_power = float(
            self.config.get(CONF_MAX_EXPORT_POWER, DEFAULT_MAX_EXPORT_POWER)
            or DEFAULT_MAX_EXPORT_POWER
        )
        export_limit_kwh = max(max_export_power, 0.0) * duration_hours / 1000.0
        executable_export_kwh = min(surplus_kwh, export_limit_kwh)

        sell_window_demand_kwh = request.sell_window_consumption_kwh
        required_battery_energy_kwh = (
            executable_export_kwh + sell_window_demand_kwh
        ) / efficiency
        battery_capacity_kwh = (
            self.battery_config.capacity_ah * self.battery_config.voltage / 1000.0
        )
        if battery_capacity_kwh <= 0.0:
            _LOGGER.error("%s sell has invalid battery capacity", self.sell_type)
            outcome = request.build_no_action_fn(executable_export_kwh)
            outcome.details.update(daily_export_diagnostics)
            await self._log_outcome(outcome)
            return False

        target_soc_floor = self._get_target_soc_floor(surplus_kwh=executable_export_kwh)
        raw_target_soc = self.current_soc - (
            required_battery_energy_kwh / battery_capacity_kwh * 100.0
        )
        floored_raw_target_soc = float(floor(raw_target_soc))
        target_soc = max(floored_raw_target_soc, target_soc_floor)

        target_diagnostics = {
            **daily_export_diagnostics,
            "rt": round(raw_target_soc, 1),
            "floored_raw_target_soc": floored_raw_target_soc,
            "planned_export_ac_kwh": round(surplus_kwh, 3),
            "export_limit_ac_kwh": round(export_limit_kwh, 3),
            "executable_export_ac_kwh": round(executable_export_kwh, 3),
            "sell_window_consumption_ac_kwh": round(sell_window_demand_kwh, 3),
            "required_battery_energy_dc_kwh": round(required_battery_energy_kwh, 3),
            "discharge_efficiency": round(efficiency, 3),
            "safety_soc_floor": round(target_soc_floor, 1),
            "sell_window_duration_hours": round(duration_hours, 3),
            "export_power_basis": "executable_export_ac_kwh / duration_hours",
        }
        record_step(
            "sell_target_soc",
            kind="calculation",
            inputs={
                "current_soc": self.current_soc,
                "planned_export_ac_kwh": surplus_kwh,
                "executable_export_ac_kwh": executable_export_kwh,
                "sell_window_consumption_ac_kwh": sell_window_demand_kwh,
                "discharge_efficiency": efficiency,
                "capacity_ah": self.battery_config.capacity_ah,
                "voltage_v": self.battery_config.voltage,
                "target_soc_floor": target_soc_floor,
            },
            result={
                "raw_target_soc": raw_target_soc,
                "floored_raw_target_soc": floored_raw_target_soc,
                "target_soc": target_soc,
                "required_battery_energy_dc_kwh": required_battery_energy_kwh,
            },
        )
        if floored_raw_target_soc < target_soc_floor:
            outcome = request.build_no_action_fn(executable_export_kwh)
            outcome.reason = "insufficient battery energy above minimum SOC"
            outcome.details.update(target_diagnostics)
            await self._log_outcome(outcome)
            return False
        if target_soc >= self.current_soc:
            outcome = request.build_no_action_fn(executable_export_kwh)
            outcome.details.update(target_diagnostics)
            await self._log_outcome(outcome)
            return False

        if self.sell_type == "evening":
            selected_prog_soc_state = self._get_prog_soc_state()
            if selected_prog_soc_state is None:
                outcome = request.build_no_action_fn(executable_export_kwh)
                outcome.summary = (
                    "Evening Sell skipped because Program SOC is unavailable"
                )
                outcome.reason = (
                    "Selected Program SOC cannot be read before the sell write"
                )
                outcome.details.update(target_diagnostics)
                await self._log_outcome(outcome)
                return False
            self.prog_soc_entity, self.original_prog_soc = selected_prog_soc_state

        regulator = self._resolve_sell_regulator(
            executable_export_kwh,
            duration_hours=duration_hours,
            demand_kwh=sell_window_demand_kwh,
        )
        work_mode_entity = self.config.get(CONF_WORK_MODE_ENTITY)
        original_work_mode: str | None = None
        program_soc_restores: list[dict[str, object]] = []
        if work_mode_entity:
            wm_state = self.hass.states.get(str(work_mode_entity))
            if wm_state is not None:
                original_work_mode = wm_state.state

        try:
            await set_work_mode(
                self.hass,
                str(work_mode_entity) if work_mode_entity else None,
                WORK_MODE_EXPORT_FIRST,
                entry=self.entry,
                logger=_LOGGER,
                context=self.integration_context,
            )
            if not skip_restore:
                existing_restore = await self._get_existing_restore_payload()
                store: Store[dict[str, Any]]
                if (
                    existing_restore is None
                    or existing_restore.get("sell_type") != self.sell_type
                ):
                    restore_data: dict[str, Any] = {
                        "work_mode": original_work_mode,
                        "prog_soc_entity": self.prog_soc_entity,
                        "prog_soc_value": self.original_prog_soc,
                        "restore_hour": self.restore_hour,
                        "sell_type": self.sell_type,
                        "timestamp": dt_util.utcnow().isoformat(),
                    }
                    sell_window_end = getattr(self, "_sell_window_end", None)
                    restore_at = getattr(self, "_restore_at", None)
                    if sell_window_end is not None and restore_at is not None:
                        restore_data["sell_window_end"] = sell_window_end.isoformat()
                        restore_data["restore_at"] = restore_at.isoformat()
                    if (
                        self.sell_type != "evening"
                        and program_held_by_charge_completion(
                            self.hass, self.entry, self.prog_soc_entity
                        )
                    ):
                        # Running From Grid returns this program to its Normal
                        # SOC Target; restoring the held value would undo that.
                        restore_data["skip_prog_soc"] = True
                    if regulator.entity_id and regulator.previous_value is not None:
                        restore_data["regulator"] = {
                            "kind": regulator.kind,
                            "entity_id": regulator.entity_id,
                            "value": regulator.previous_value,
                        }
                    self.hass.data[DOMAIN][self.entry.entry_id]["sell_restore"] = (
                        restore_data
                    )
                    store = Store(
                        self.hass,
                        STORAGE_VERSION_SELL_RESTORE,
                        f"{STORAGE_KEY_SELL_RESTORE}.{self.entry.entry_id}",
                    )
                    await store.async_save(restore_data)
                else:
                    _LOGGER.debug(
                        "Preserving existing %s sell restore baseline; skip overwrite",
                        self.sell_type,
                    )
                    sell_window_end = getattr(self, "_sell_window_end", None)
                    restore_at = getattr(self, "_restore_at", None)
                    if (
                        self.sell_type == "evening"
                        and sell_window_end is not None
                        and restore_at is not None
                    ):
                        updated_restore = dict(existing_restore)
                        updated_restore.pop("skip_prog_soc", None)
                        if updated_restore.get("completion_owns_prog_soc"):
                            updated_restore["prog_soc_entity"] = self.prog_soc_entity
                            updated_restore["prog_soc_value"] = self.original_prog_soc
                            updated_restore.pop("completion_owns_prog_soc", None)
                        else:
                            previous_prog_soc_entity = updated_restore.get(
                                "prog_soc_entity"
                            )
                            previous_prog_soc_value = updated_restore.get(
                                "prog_soc_value"
                            )
                            if (
                                previous_prog_soc_entity
                                and str(previous_prog_soc_entity)
                                != self.prog_soc_entity
                            ):
                                if previous_prog_soc_value is not None:
                                    previous_prog_soc_value = float(
                                        previous_prog_soc_value
                                    )
                                    await set_program_soc(
                                        self.hass,
                                        str(previous_prog_soc_entity),
                                        previous_prog_soc_value,
                                        entry=self.entry,
                                        logger=_LOGGER,
                                        context=self.integration_context,
                                    )
                                    program_soc_restores.append(
                                        {
                                            "entity_id": str(previous_prog_soc_entity),
                                            "value": previous_prog_soc_value,
                                        }
                                    )
                                updated_restore["prog_soc_entity"] = (
                                    self.prog_soc_entity
                                )
                                updated_restore["prog_soc_value"] = (
                                    self.original_prog_soc
                                )
                        updated_restore["sell_window_end"] = sell_window_end.isoformat()
                        updated_restore["restore_at"] = restore_at.isoformat()
                        updated_restore["restore_hour"] = dt_util.as_local(
                            restore_at
                        ).hour
                        self.hass.data[DOMAIN][self.entry.entry_id]["sell_restore"] = (
                            updated_restore
                        )
                        store = Store(
                            self.hass,
                            STORAGE_VERSION_SELL_RESTORE,
                            f"{STORAGE_KEY_SELL_RESTORE}.{self.entry.entry_id}",
                        )
                        await store.async_save(updated_restore)
            await set_program_soc(
                self.hass,
                self.prog_soc_entity,
                target_soc,
                entry=self.entry,
                logger=_LOGGER,
                context=self.integration_context,
            )
            if regulator.kind == "discharge_current":
                await set_discharge_current(
                    self.hass,
                    regulator.entity_id,
                    regulator.value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            else:
                await set_export_power(
                    self.hass,
                    regulator.entity_id,
                    regulator.value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
        except HomeAssistantError as err:
            _LOGGER.exception("%s sell write failed", self.sell_type)
            await self._rollback_sell_write(
                original_work_mode=original_work_mode,
                original_prog_soc=self.original_prog_soc,
                regulator=regulator,
            )
            outcome = request.build_no_action_fn(executable_export_kwh)
            outcome.action_type = "sell_failed"
            outcome.summary = (
                f"{self.scenario_name} skipped after inverter write failure"
            )
            outcome.reason = str(err)
            outcome.details.update(target_diagnostics)
            await self._log_outcome(outcome)
            return False

        export_power_w = regulator.value if regulator.kind == "export_power" else 0.0
        outcome = request.build_outcome_fn(
            target_soc,
            executable_export_kwh,
            export_power_w,
        )
        outcome.details.update(target_diagnostics)
        if regulator.kind == "discharge_current":
            outcome.details.pop("export_power_w", None)

        outcome.entities_changed = [
            *program_soc_restores,
            {"entity_id": self.prog_soc_entity, "value": target_soc},
        ]
        if work_mode_entity:
            outcome.entities_changed.append(
                {"entity_id": str(work_mode_entity), "option": WORK_MODE_EXPORT_FIRST}
            )
        if regulator.entity_id:
            outcome.entities_changed.append(
                {"entity_id": regulator.entity_id, "value": regulator.value}
            )

        await self._log_outcome(outcome)
        return True

    async def _rollback_sell_write(
        self,
        *,
        original_work_mode: str | None,
        original_prog_soc: float,
        regulator: SellRegulator,
    ) -> None:
        """Best-effort rollback of settings changed before a failed sell write."""
        if original_work_mode:
            try:
                await set_work_mode(
                    self.hass,
                    str(self.config.get(CONF_WORK_MODE_ENTITY) or ""),
                    original_work_mode,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            except HomeAssistantError:
                _LOGGER.exception("Failed to roll back work mode after sell error")
        try:
            await set_program_soc(
                self.hass,
                self.prog_soc_entity,
                original_prog_soc,
                entry=self.entry,
                logger=_LOGGER,
                context=self.integration_context,
            )
        except HomeAssistantError:
            _LOGGER.exception("Failed to roll back program SOC after sell error")
        if regulator.previous_value is None:
            return
        try:
            if regulator.kind == "discharge_current":
                await set_discharge_current(
                    self.hass,
                    regulator.entity_id,
                    regulator.previous_value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
            else:
                await set_export_power(
                    self.hass,
                    regulator.entity_id,
                    regulator.previous_value,
                    entry=self.entry,
                    logger=_LOGGER,
                    context=self.integration_context,
                )
        except HomeAssistantError:
            _LOGGER.exception("Failed to roll back sell regulator after sell error")

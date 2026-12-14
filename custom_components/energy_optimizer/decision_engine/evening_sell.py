"""Evening peak sell decision logic."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, time
from math import isfinite
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ..calculations.battery import calculate_battery_reserve
from ..calculations.energy import (
    calculate_losses,
    calculate_sufficiency_window,
    calculate_surplus_energy,
)
from ..calculations.price_windows import (
    average_buy_price_between,
    find_first_arbitrage_buy_hour,
)
from ..calculations.utils import build_hourly_usage_array
from ..const import (
    ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER,
    CONF_BUY_PRICE_SENSOR,
    CONF_MAX_EXPORT_POWER,
    CONF_PV_FORECAST_REMAINING,
    CONF_PV_PRODUCTION_SENSOR,
    DEFAULT_MAX_EXPORT_POWER,
    DOMAIN,
)
from ..decision_engine.common import (
    ForecastData,
    build_evening_sell_outcome,
    build_no_action_outcome,
    build_surplus_sell_outcome,
    compute_sufficiency,
    resolve_entry,
)
from ..helpers import (
    get_buy_price_payload,
    get_float_state_info,
    get_required_float_state,
)
from ..market_windows import MarketWindowResolver, ResolvedMarketWindow
from ..service_handlers.charge_completion import is_running_from_grid_active
from ..service_handlers.sell_restore import async_handle_sell_restore
from ..utils.decision_dump import active_decision_audit
from ..utils.forecast import get_heat_pump_forecast_window, get_pv_forecast_window
from ..utils.logging import DecisionOutcome
from ..utils.programs import get_active_program_entity
from ..utils.time_window import build_hour_window
from .sell_base import BaseSellStrategy, SellRequest, usable_kwh_reading

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


_LOGGER = logging.getLogger(__name__)


class EveningSellStrategy(BaseSellStrategy):
    """Evening sell strategy using high-price and surplus branches."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str | None,
        margin: float | None,
        is_primary: bool = True,
        is_first: bool = True,
        resolver: MarketWindowResolver | None = None,
    ) -> None:
        """Initialize evening sell strategy."""
        super().__init__(hass, entry_id=entry_id, margin=margin, resolver=resolver)
        self._is_primary = is_primary
        self._is_first = is_first
        self._has_secondary_window = False
        self._primary_sell_hour = 17
        self._secondary_sell_hour: int | None = None
        self._current_window: ResolvedMarketWindow
        self._current_window_hour = 17
        self._other_window_hour: int | None = None
        self._current_window_label = "A"
        self._other_window_label: str | None = None
        self._tomorrow_morning_price: float | None = None
        self._sell_horizon_details: dict[str, object] = {}

    @property
    def scenario_name(self) -> str:
        return "Evening Peak Sell"

    @property
    def sell_type(self) -> str:
        return "evening"

    @property
    def arbitrage_buy_reference(self) -> ResolvedMarketWindow:
        """Return the evening sell Arbitrage Buy Reference: the Night Buy Window."""
        return self.windows.night_buy

    @property
    def clamp_surplus_to_pv(self) -> bool:
        return True

    def _get_prog_soc_state(self) -> tuple[str, float] | None:
        self._resolve_window_context()
        prog_soc_entity = get_active_program_entity(
            self.hass, self.config, self._current_window.start
        )
        if prog_soc_entity is None:
            return None
        prog_soc_value = get_required_float_state(
            self.hass,
            prog_soc_entity,
            entity_name="Evening Sell Program SOC entity",
        )
        if prog_soc_value is None:
            return None
        return prog_soc_entity, prog_soc_value

    def _get_price(self) -> float | None:
        self._resolve_window_context()
        return self._current_window.price

    def _resolve_sell_hour(self) -> int:
        self._resolve_window_context()
        if self._has_secondary_window and self._is_first:
            return max(
                self._primary_sell_hour,
                self._secondary_sell_hour or self._primary_sell_hour,
            )
        return self._current_window_hour

    def _resolve_window_context(self) -> None:
        """Resolve current and other evening window metadata."""
        ranked = self.windows.evening_sell
        self._primary_sell_hour = ranked.primary.hour
        self._secondary_sell_hour = (
            ranked.secondary.hour if ranked.secondary is not None else None
        )
        self._has_secondary_window = ranked.secondary is not None

        if ranked.secondary is not None and not self._is_primary:
            self._current_window = ranked.secondary
            self._current_window_label = "B"
            self._other_window_label = "A"
            self._current_window_hour = ranked.secondary.hour
            self._other_window_hour = self._primary_sell_hour
        else:
            self._current_window = ranked.primary
            self._current_window_label = "A"
            self._other_window_label = "B" if self._has_secondary_window else None
            self._current_window_hour = self._primary_sell_hour
            self._other_window_hour = self._secondary_sell_hour

    def _hourly_cap_kwh(self) -> float:
        """Return sellable energy for one full hour based on inverter export power."""
        max_export_power = float(
            self.config.get(CONF_MAX_EXPORT_POWER, DEFAULT_MAX_EXPORT_POWER)
            or DEFAULT_MAX_EXPORT_POWER
        )
        return max(max_export_power / 1000.0, 0.0)

    def _daily_pv_generation_kwh(self) -> float:
        """Return valid actual-production plus remaining-forecast energy."""
        total = 0.0
        for config_key in (CONF_PV_PRODUCTION_SENSOR, CONF_PV_FORECAST_REMAINING):
            entity_id = self.config.get(config_key)
            if not entity_id:
                continue
            value, _, error = get_float_state_info(self.hass, str(entity_id))
            usable_value = usable_kwh_reading(value, error)
            if usable_value is not None:
                total += usable_value
        return total

    def _is_sell_active(self) -> bool:
        """Return whether an evening sell restore payload currently exists."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        if not isinstance(entry_data, dict):
            return False
        restore = entry_data.get("sell_restore")
        return isinstance(restore, dict) and restore.get("sell_type") == self.sell_type

    def _active_sell_window_end(self) -> datetime | None:
        """Return the active sell's executing-hour end, if one is recorded."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        if not isinstance(entry_data, dict):
            return None
        restore = entry_data.get("sell_restore")
        if not isinstance(restore, dict) or restore.get("sell_type") != self.sell_type:
            return None
        sell_window_end_raw = restore.get("sell_window_end")
        return (
            dt_util.parse_datetime(str(sell_window_end_raw))
            if sell_window_end_raw
            else None
        )

    async def _stop_expired_active_sell(self, *, reason: str) -> DecisionOutcome | None:
        """Restore an active sell only after its executing hour has ended."""
        expected_end = self._active_sell_window_end()
        now = dt_util.as_local(dt_util.utcnow())
        if expected_end is None or dt_util.as_utc(now) < dt_util.as_utc(expected_end):
            return None
        return await self._stop_active_sell(
            reason=reason, expected_sell_window_end=expected_end
        )

    async def _restore_expired_sell_or_return(
        self, outcome: DecisionOutcome, *, reason: str | None = None
    ) -> DecisionOutcome:
        """Restore an ended active sell instead of returning a declined decision."""
        restored = await self._stop_expired_active_sell(
            reason=reason or outcome.reason or "The next evening sell decision declined"
        )
        return restored if restored is not None else outcome

    async def _on_sell_decision_declined(self) -> DecisionOutcome | None:
        """Restore an expired active sell even when setup or execution aborts."""
        if not hasattr(self, "entry") or not hasattr(self, "windows"):
            return None
        self._resolve_window_context()
        return await self._stop_expired_active_sell(
            reason="Evening sell declined after the active sell hour ended"
        )

    async def _stop_active_sell(
        self,
        *,
        reason: str,
        expected_sell_window_end: datetime | None = None,
    ) -> DecisionOutcome | None:
        """Stop active evening sell immediately via the shared restore path."""
        restored = await async_handle_sell_restore(
            self.hass,
            self.entry,
            self.sell_type,
            expected_sell_window_end=expected_sell_window_end,
        )
        if not restored:
            return None
        details: dict[str, str | int | float] = {
            "window": self._current_window_label,
            "window_hour": self._current_window_hour,
            "window_source": str(self._current_window.source),
        }
        price = getattr(self, "price", None)
        if price is not None:
            details["evening_price"] = round(price, 2)
        if self._tomorrow_morning_price is not None:
            details["tomorrow_morning_price"] = round(self._tomorrow_morning_price, 2)
        return DecisionOutcome(
            scenario=self.scenario_name,
            action_type="sell_restore",
            summary="Stopped active evening peak sell",
            reason=reason,
            details=details,
        )

    async def _compute_base_evaluation(self) -> DecisionOutcome | SellRequest:
        """Compute sellable energy for the current window before A/B allocation."""
        if getattr(self, "_price_unavailable", False):
            self._sell_horizon_details = {
                "sell_horizon_mode": "normal",
                "sell_horizon_reason": "sell_price_unavailable",
                "arbitrage_hour": None,
            }
            return await self._surplus_sell()

        if not self.config.get(CONF_BUY_PRICE_SENSOR):
            self._sell_horizon_details = {
                "sell_horizon_mode": "static_fallback",
                "sell_horizon_reason": (
                    "static_margin_gate"
                    if self._arbitrage_margin_ok
                    else "static_margin_not_achieved"
                ),
                "arbitrage_hour": None,
            }
            if self._arbitrage_margin_ok:
                return await self._high_price_sell()
            return await self._surplus_sell()

        prices = get_buy_price_payload(
            self.hass,
            self.config,
            entry_id=self.entry.entry_id,
        )
        if not prices:
            self._sell_horizon_details = {
                "sell_horizon_mode": "normal",
                "sell_horizon_reason": "missing_buy_price_payload",
                "arbitrage_hour": None,
            }
            return await self._surplus_sell(day_buy_gate=True)

        night_buy = self.arbitrage_buy_reference
        night_buy_price = night_buy.price
        night_buy_price_limit = (
            night_buy_price * ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER
            if night_buy_price is not None
            else None
        )
        reference_details: dict[str, object] = {
            "buy_window_reference_price": (
                round(night_buy_price, 2) if night_buy_price is not None else None
            ),
            "buy_window_reference_source": str(night_buy.source),
            "buy_window_price_limit": (
                round(night_buy_price_limit, 2)
                if night_buy_price_limit is not None
                else None
            ),
        }
        if night_buy_price_limit is None or self.price <= night_buy_price_limit:
            # Buying the energy back in the Night Buy Window does not pay off,
            # so only the energy not needed before tomorrow's PV or Day Buy is sold.
            self._sell_horizon_details = {
                "sell_horizon_mode": "normal",
                "sell_horizon_reason": "night_buy_price_limit_not_exceeded",
                "arbitrage_hour": None,
                **reference_details,
            }
            return await self._surplus_sell(day_buy_gate=True)

        reserve_start_hour = (self._current_window_hour + 1) % 24
        local_now = dt_util.as_local(dt_util.utcnow())
        search_start = datetime.combine(
            local_now.date(),
            time(reserve_start_hour),
            tzinfo=local_now.tzinfo,
        )
        low_tariff = self.windows.low_tariff
        if not low_tariff.active:
            search_start = max(search_start, low_tariff.start)
        arbitrage = find_first_arbitrage_buy_hour(
            prices,
            str(self.config[CONF_BUY_PRICE_SENSOR]),
            start_local=search_start,
            end_local=night_buy.start,
            sell_price=self.price,
            min_arbitrage_margin=self.threshold_price,
        )
        if (
            arbitrage.start_local is not None
            and arbitrage.average_price is not None
            and arbitrage.arbitrage_margin is not None
        ):
            arbitrage_hour = arbitrage.start_local.hour
            self._sell_horizon_details = {
                "sell_horizon_mode": "arbitrage",
                "sell_horizon_reason": "qualifying_buy_price",
                "arbitrage_reason": arbitrage.reason,
                "arbitrage_hour": arbitrage_hour,
                "arbitrage_datetime": arbitrage.start_local.isoformat(),
                "arbitrage_buy_price": round(arbitrage.average_price, 2),
                "arbitrage_margin": round(arbitrage.arbitrage_margin, 2),
                **reference_details,
                "selected_end_hour": arbitrage_hour,
                "history_end_kind": "arb_b",
            }
            return await self._high_price_sell(
                start_hour=reserve_start_hour,
                end_hour=arbitrage_hour,
            )

        self._sell_horizon_details = {
            "sell_horizon_mode": "night_buy_window",
            "sell_horizon_reason": "no_qualifying_buy_price",
            "arbitrage_reason": arbitrage.reason,
            "arbitrage_hour": None,
            **reference_details,
            "selected_end_hour": night_buy.hour,
            "history_end_kind": "nb_s",
        }
        return await self._high_price_sell(
            start_hour=reserve_start_hour,
            end_hour=night_buy.hour,
        )

    def _apply_sell_horizon_details(self, outcome: DecisionOutcome) -> DecisionOutcome:
        """Attach the selected sell-demand horizon to diagnostics."""
        outcome.details.update(self._sell_horizon_details)
        return outcome

    def _allocate_window_surplus(self, base_surplus_kwh: float) -> float:
        """Allocate the sellable surplus for the current A/B window."""
        if not self._has_secondary_window:
            return base_surplus_kwh

        hourly_cap_kwh = self._hourly_cap_kwh()

        if self._is_primary and self._is_first:
            return min(base_surplus_kwh, hourly_cap_kwh)
        if self._is_primary and not self._is_first:
            return min(base_surplus_kwh, hourly_cap_kwh)
        if not self._is_primary and self._is_first:
            reserved_for_primary_kwh = min(base_surplus_kwh, hourly_cap_kwh)
            return max(0.0, base_surplus_kwh - reserved_for_primary_kwh)
        return base_surplus_kwh

    async def _get_sell_window_consumption_kwh(self) -> float:
        """Return forecast AC consumption during the selected sell hour."""
        sell_hour = self._current_window_hour
        end_hour = (sell_hour + 1) % 24
        hourly_usage = build_hourly_usage_array(
            self.config,
            self.hass.states.get,
            daily_load_fallback=None,
        )
        heat_pump_kwh, _ = await get_heat_pump_forecast_window(
            self.hass,
            self.config,
            start_hour=sell_hour,
            end_hour=end_hour,
        )
        _, losses_kwh = calculate_losses(self.hass, self.config, hours=1)
        return (hourly_usage[sell_hour] + heat_pump_kwh + losses_kwh) * self.margin

    async def _on_price_unavailable(self) -> bool:
        """Fall back to surplus sell when evening price sensor is unavailable."""
        _LOGGER.info(
            "Evening %s price unavailable (window source %s) - falling back to surplus sell",
            self._current_window_label,
            self._current_window.source,
        )
        self.price = 0.0
        self._price_unavailable = True
        return True

    async def _check_early_exit(self) -> DecisionOutcome | None:
        self._resolve_window_context()

        if getattr(self, "_price_unavailable", False):
            # Price unknown - skip tomorrow comparison and proceed to surplus sell.
            return None
        if not self.config.get(CONF_BUY_PRICE_SENSOR):
            return None
        self._tomorrow_morning_price = self.windows.morning_sell_tomorrow.primary.price
        if self._tomorrow_morning_price is None:
            return None
        if self.price > self._tomorrow_morning_price:
            return None

        outcome = build_no_action_outcome(
            scenario=self.scenario_name,
            summary="No evening peak sell action",
            reason="Evening price is not higher than tomorrow morning price",
            current_soc=self.current_soc,
            reserve_kwh=0.0,
            required_kwh=0.0,
            pv_forecast_kwh=0.0,
            details_extra={
                "evening_price": round(self.price, 2),
                "tomorrow_morning_price": round(self._tomorrow_morning_price, 2),
                "window": self._current_window_label,
                "window_source": str(self._current_window.source),
            },
        )
        return await self._restore_expired_sell_or_return(
            outcome,
            reason="Current evening window price is not higher than tomorrow morning price",
        )

    def _running_from_grid_sell_price_is_allowed(self) -> bool:
        prices = get_buy_price_payload(
            self.hass,
            self.config,
            entry_id=self.entry.entry_id,
        )
        average_future_buy_price = (
            average_buy_price_between(
                prices,
                start_local=self._current_window.end,
                end_local=datetime.combine(
                    self._current_window.end.date(),
                    time(22),
                    tzinfo=self._current_window.end.tzinfo,
                ),
            )
            if prices
            else None
        )
        return (
            average_future_buy_price is not None
            and isfinite(average_future_buy_price)
            and self.price
            > average_future_buy_price * ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER
        )

    async def _running_from_grid_gate_outcome(self) -> DecisionOutcome | None:
        """Return the gate rejection outcome, stopping an active sell if needed."""
        now = dt_util.as_local(dt_util.utcnow())
        if not is_running_from_grid_active(self.hass, self.entry, now):
            return None
        if self._running_from_grid_sell_price_is_allowed():
            return None
        return await self._handle_running_from_grid_gate_failure()

    async def _handle_running_from_grid_gate_failure(
        self,
    ) -> DecisionOutcome:
        reason = "Evening sell price does not exceed 120% of future buy price"
        outcome = build_no_action_outcome(
            scenario=self.scenario_name,
            summary="No evening peak sell action",
            reason=reason,
            current_soc=self.current_soc,
            reserve_kwh=0.0,
            required_kwh=0.0,
            pv_forecast_kwh=0.0,
            details_extra={
                "window": self._current_window_label,
                "window_hour": self._current_window_hour,
                "window_source": str(self._current_window.source),
                "evening_price": round(self.price, 2),
            },
        )
        return await self._restore_expired_sell_or_return(outcome, reason=reason)

    async def _evaluate_sell(self) -> DecisionOutcome | SellRequest:
        self._resolve_window_context()
        if self.windows.evening_sell.primary.is_fallback:
            outcome = build_no_action_outcome(
                scenario=self.scenario_name,
                summary="No evening peak sell action",
                reason="No eligible Evening Sell Market Window is available",
                current_soc=self.current_soc,
                reserve_kwh=0.0,
                required_kwh=0.0,
                pv_forecast_kwh=0.0,
                details_extra={"window_source": str(self._current_window.source)},
            )
            return await self._restore_expired_sell_or_return(outcome)

        if gate_outcome := await self._running_from_grid_gate_outcome():
            return gate_outcome

        evaluation = await self._compute_base_evaluation()

        if not self._has_secondary_window:
            if isinstance(evaluation, SellRequest):
                return replace(
                    evaluation,
                    daily_pv_generation_kwh=self._daily_pv_generation_kwh(),
                    sell_window_consumption_kwh=(
                        await self._get_sell_window_consumption_kwh()
                    ),
                )
            return await self._restore_expired_sell_or_return(evaluation)

        if isinstance(evaluation, DecisionOutcome):
            return await self._restore_expired_sell_or_return(
                evaluation,
                reason=evaluation.reason
                or "No sellable surplus remaining in second evening window",
            )

        allocated_surplus_kwh = self._allocate_window_surplus(evaluation.surplus_kwh)
        if allocated_surplus_kwh <= 0.0:
            outcome = evaluation.build_no_action_fn(allocated_surplus_kwh)
            outcome.details["window"] = self._current_window_label
            outcome.details["hourly_cap_kwh"] = round(self._hourly_cap_kwh(), 2)
            return await self._restore_expired_sell_or_return(
                outcome,
                reason="No sellable surplus remaining in second evening window",
            )

        return SellRequest(
            surplus_kwh=allocated_surplus_kwh,
            required_kwh=evaluation.required_kwh,
            daily_pv_generation_kwh=self._daily_pv_generation_kwh(),
            build_outcome_fn=evaluation.build_outcome_fn,
            build_no_action_fn=evaluation.build_no_action_fn,
            skip_restore=False,
            sell_window_consumption_kwh=(await self._get_sell_window_consumption_kwh()),
        )

    async def _high_price_sell(
        self,
        *,
        start_hour: int | None = None,
        end_hour: int = 22,
        surplus_offset_kwh: float = 0.0,
        skip_restore: bool = False,
    ) -> DecisionOutcome | SellRequest:
        if start_hour is None:
            start_hour = (self._now_hour + 1) % 24
        self._sell_horizon_details.setdefault("selected_end_hour", end_hour)
        history_end_kind = str(
            self._sell_horizon_details.get("history_end_kind", "sw_e")
        )

        hours_window = build_hour_window(start_hour, end_hour)
        hours = max(len(hours_window), 1)
        hourly_usage = build_hourly_usage_array(
            self.config,
            self.hass.states.get,
            daily_load_fallback=None,
        )
        usage_kwh = sum(hourly_usage[hour] for hour in hours_window)

        if hours_window:
            heat_pump_kwh, _ = await get_heat_pump_forecast_window(
                self.hass,
                self.config,
                start_hour=start_hour,
                end_hour=end_hour,
            )
            pv_forecast_kwh, _ = get_pv_forecast_window(
                self.hass,
                self.config,
                start_hour=start_hour,
                end_hour=end_hour,
                apply_efficiency=True,
                compensate=True,
                entry_id=self.entry.entry_id,
            )
            _, losses_kwh = calculate_losses(
                self.hass,
                self.config,
                hours=hours,
            )
        else:
            # The reserve ends the hour it starts: nothing has to be kept.
            heat_pump_kwh = pv_forecast_kwh = losses_kwh = 0.0

        if _LOGGER.isEnabledFor(logging.DEBUG):
            hourly_breakdown = {
                hour: {
                    "usage_kwh": round(hourly_usage[hour], 3),
                }
                for hour in hours_window
            }
            _LOGGER.debug(
                "Evening high-price input window %02d:00-%02d:00 | hours=%d | "
                "usage_kwh=%.3f heat_pump_kwh=%.3f pv_forecast_kwh=%.3f losses_kwh=%.3f "
                "losses_hourly_kwh=%.3f margin=%.3f",
                start_hour,
                end_hour,
                hours,
                usage_kwh,
                heat_pump_kwh,
                pv_forecast_kwh,
                losses_kwh,
                losses_kwh / hours if hours > 0 else 0.0,
                self.margin,
            )
            _LOGGER.debug(
                "Evening high-price usage hourly breakdown: %s", hourly_breakdown
            )

        required_kwh = (usage_kwh + heat_pump_kwh + losses_kwh) * self.margin
        reserve_kwh = calculate_battery_reserve(
            self.current_soc,
            self.battery_config.min_soc,
            self.battery_config.capacity_ah,
            self.battery_config.voltage,
            efficiency=self.battery_config.efficiency,
        )
        surplus_kwh = calculate_surplus_energy(
            reserve_kwh,
            required_kwh,
            pv_forecast_kwh,
        )
        if surplus_offset_kwh > 0:
            surplus_kwh = max(0.0, surplus_kwh - surplus_offset_kwh)
        _LOGGER.debug(
            "Evening high-price calculation | required=(usage %.3f + hp %.3f + losses %.3f) * margin %.3f = %.3f kWh | "
            "available=(reserve %.3f + pv %.3f)=%.3f kWh | surplus=%.3f kWh",
            usage_kwh,
            heat_pump_kwh,
            losses_kwh,
            self.margin,
            required_kwh,
            reserve_kwh,
            pv_forecast_kwh,
            reserve_kwh + pv_forecast_kwh,
            surplus_kwh,
        )
        if surplus_kwh <= 0.0:
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_no_action_outcome(
                        scenario=self.scenario_name,
                        summary="No evening peak sell action",
                        reason="No surplus energy available for selling",
                        current_soc=self.current_soc,
                        reserve_kwh=reserve_kwh,
                        required_kwh=required_kwh,
                        pv_forecast_kwh=pv_forecast_kwh,
                        details_extra={
                            "evening_price": round(self.price, 2),
                            "threshold_price": round(self.threshold_price, 2),
                        },
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=start_hour,
                end_hour=end_hour,
                end_kind=history_end_kind,
            )

        def _make_outcome(
            target_soc: float, surplus: float, export_w: float
        ) -> DecisionOutcome:
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_evening_sell_outcome(
                        target_soc=target_soc,
                        current_soc=self.current_soc,
                        surplus_kwh=surplus,
                        reserve_kwh=reserve_kwh,
                        required_kwh=required_kwh,
                        pv_forecast_kwh=pv_forecast_kwh,
                        heat_pump_kwh=heat_pump_kwh,
                        losses_kwh=losses_kwh,
                        start_hour=start_hour,
                        end_hour=end_hour,
                        export_power_w=export_w,
                        evening_price=self.price,
                        threshold_price=self.threshold_price,
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=start_hour,
                end_hour=end_hour,
                end_kind=history_end_kind,
            )

        def _make_no_action(_surplus: float) -> DecisionOutcome:
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_no_action_outcome(
                        scenario=self.scenario_name,
                        summary="No evening peak sell action",
                        reason="Calculated target SOC does not require discharge",
                        current_soc=self.current_soc,
                        reserve_kwh=reserve_kwh,
                        required_kwh=required_kwh,
                        pv_forecast_kwh=pv_forecast_kwh,
                        details_extra={
                            "evening_price": round(self.price, 2),
                            "threshold_price": round(self.threshold_price, 2),
                        },
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=start_hour,
                end_hour=end_hour,
                end_kind=history_end_kind,
            )

        return SellRequest(
            surplus_kwh=surplus_kwh,
            required_kwh=required_kwh,
            build_outcome_fn=_make_outcome,
            build_no_action_fn=_make_no_action,
            skip_restore=skip_restore,
        )

    def _tomorrow_demand_end_hour(self, *, day_buy_gate: bool) -> int:
        """Return the hour tomorrow's demand window ends without PV sufficiency."""
        tariff_end_hour = self.windows.high_tariff_end.hour
        if not day_buy_gate:
            return tariff_end_hour
        return self.windows.day_buy_next.start_hour_or(tariff_end_hour)

    def _surplus_history_end_kind(
        self, *, sufficiency_reached: bool, day_buy_gate: bool
    ) -> str:
        """Return the history boundary code of the surplus-sell demand horizon."""
        if sufficiency_reached:
            return "pv_s"
        if day_buy_gate and not self.windows.day_buy_next.is_fallback:
            return "db_s"
        return "tariff_e"

    def _day_buy_price_limit_exceeded(self) -> bool:
        """Record tomorrow's Day Buy price limit and say whether the sell price beats it."""
        day_buy = self.windows.day_buy_next
        price = day_buy.price
        limit = (
            price * ARBITRAGE_BUY_WINDOW_PRICE_MULTIPLIER if price is not None else None
        )
        self._sell_horizon_details.update(
            {
                "day_buy_reference_price": round(price, 2)
                if price is not None
                else None,
                "day_buy_reference_source": str(day_buy.source),
                "day_buy_price_limit": round(limit, 2) if limit is not None else None,
            }
        )
        return limit is not None and self.price > limit

    async def _surplus_sell(
        self,
        *,
        day_buy_gate: bool = False,
    ) -> DecisionOutcome | SellRequest:
        """Sell what is not needed before tomorrow's PV sufficiency.

        With `day_buy_gate` the demand horizon of a day without PV sufficiency
        ends at tomorrow's Day Buy Window, and only when the sell price exceeds
        that window's price limit; otherwise nothing is sold.
        """
        hourly_usage = build_hourly_usage_array(
            self.config,
            self.hass.states.get,
            daily_load_fallback=None,
        )
        reserve_kwh = calculate_battery_reserve(
            self.current_soc,
            self.battery_config.min_soc,
            self.battery_config.capacity_ah,
            self.battery_config.voltage,
            efficiency=self.battery_config.efficiency,
        )

        tomorrow_end = self._tomorrow_demand_end_hour(day_buy_gate=day_buy_gate)
        tomorrow_hp_kwh, tomorrow_hp_hourly = await get_heat_pump_forecast_window(
            self.hass,
            self.config,
            start_hour=0,
            end_hour=tomorrow_end,
        )
        tomorrow_pv_kwh, tomorrow_pv_hourly = get_pv_forecast_window(
            self.hass,
            self.config,
            start_hour=0,
            end_hour=tomorrow_end,
            apply_efficiency=True,
            compensate=True,
            entry_id=self.entry.entry_id,
        )
        tomorrow_losses_hourly, tomorrow_losses_kwh = calculate_losses(
            self.hass,
            self.config,
            hours=max(tomorrow_end, 1),
        )
        tomorrow_hour_window = build_hour_window(0, tomorrow_end)
        tomorrow_usage_kwh = sum(hourly_usage[hour] for hour in tomorrow_hour_window)
        tomorrow_forecasts = ForecastData(
            start_hour=0,
            end_hour=tomorrow_end,
            hours=max(len(tomorrow_hour_window), 1),
            hourly_usage=hourly_usage,
            usage_kwh=tomorrow_usage_kwh,
            heat_pump_kwh=tomorrow_hp_kwh,
            heat_pump_hourly=tomorrow_hp_hourly,
            pv_forecast_kwh=tomorrow_pv_kwh,
            pv_forecast_hourly=tomorrow_pv_hourly,
            losses_hourly=tomorrow_losses_hourly,
            losses_kwh=tomorrow_losses_kwh,
            margin=self.margin,
        )
        tomorrow_sufficiency = compute_sufficiency(
            tomorrow_forecasts,
            calculator=calculate_sufficiency_window,
        )
        self._sell_horizon_details.setdefault(
            "selected_end_hour",
            tomorrow_sufficiency.sufficiency_hour
            if tomorrow_sufficiency.sufficiency_reached
            else None,
        )
        today_start = (self._now_hour + 1) % 24
        history_end_hour = (
            tomorrow_sufficiency.sufficiency_hour
            if tomorrow_sufficiency.sufficiency_reached
            else tomorrow_end
        )
        history_end_kind = self._surplus_history_end_kind(
            sufficiency_reached=tomorrow_sufficiency.sufficiency_reached,
            day_buy_gate=day_buy_gate,
        )
        if (
            day_buy_gate
            and not tomorrow_sufficiency.sufficiency_reached
            and not self._day_buy_price_limit_exceeded()
        ):
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_no_action_outcome(
                        scenario=self.scenario_name,
                        summary="No evening peak sell action",
                        reason=(
                            "Next-day PV sufficiency was not reached and the evening "
                            "price does not exceed the Day Buy Window price limit"
                        ),
                        current_soc=self.current_soc,
                        reserve_kwh=reserve_kwh,
                        required_kwh=tomorrow_sufficiency.required_kwh,
                        pv_forecast_kwh=tomorrow_pv_kwh,
                        sufficiency_hour=tomorrow_sufficiency.sufficiency_hour,
                        sufficiency_reached=False,
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=today_start,
                end_hour=history_end_hour,
                end_kind=history_end_kind,
            )

        today_end = 24
        today_window = build_hour_window(today_start, today_end)
        today_hours = max(len(today_window), 1)

        today_usage_kwh = sum(hourly_usage[hour] for hour in today_window)
        today_hp_kwh, today_hp_hourly = await get_heat_pump_forecast_window(
            self.hass,
            self.config,
            start_hour=today_start,
            end_hour=today_end,
        )
        today_pv_kwh, today_pv_hourly = get_pv_forecast_window(
            self.hass,
            self.config,
            start_hour=today_start,
            end_hour=today_end,
            apply_efficiency=True,
            compensate=True,
            entry_id=self.entry.entry_id,
        )
        _, today_losses_kwh = calculate_losses(
            self.hass,
            self.config,
            hours=today_hours,
        )

        if _LOGGER.isEnabledFor(logging.DEBUG):
            today_usage_hourly = {
                hour: round(hourly_usage[hour], 3) for hour in today_window
            }
            tomorrow_usage_hourly = {
                hour: round(hourly_usage[hour], 3) for hour in tomorrow_hour_window
            }
            tomorrow_heat_pump_hourly = {
                hour: round(tomorrow_hp_hourly.get(hour, 0.0), 3)
                for hour in tomorrow_hour_window
            }
            tomorrow_pv_hourly_map = {
                hour: round(tomorrow_pv_hourly.get(hour, 0.0), 3)
                for hour in tomorrow_hour_window
            }
            today_heat_pump_hourly = {
                hour: round(today_hp_hourly.get(hour, 0.0), 3) for hour in today_window
            }
            today_pv_hourly_map = {
                hour: round(today_pv_hourly.get(hour, 0.0), 3) for hour in today_window
            }
            _LOGGER.debug(
                "Evening surplus input windows | today=%02d:00-%02d:00 (hours=%d) tomorrow=00:00-%02d:00 (hours=%d) | margin=%.3f",
                today_start,
                today_end,
                today_hours,
                tomorrow_end,
                max(len(tomorrow_hour_window), 1),
                self.margin,
            )
            _LOGGER.debug(
                "Evening surplus totals today | usage_kwh=%.3f heat_pump_kwh=%.3f pv_kwh=%.3f losses_kwh=%.3f losses_hourly_kwh=%.3f",
                today_usage_kwh,
                today_hp_kwh,
                today_pv_kwh,
                today_losses_kwh,
                today_losses_kwh / today_hours if today_hours > 0 else 0.0,
            )
            _LOGGER.debug(
                "Evening surplus totals tomorrow | usage_kwh=%.3f heat_pump_kwh=%.3f pv_kwh=%.3f losses_kwh=%.3f losses_hourly_kwh=%.3f",
                tomorrow_usage_kwh,
                tomorrow_hp_kwh,
                tomorrow_pv_kwh,
                tomorrow_losses_kwh,
                tomorrow_losses_hourly,
            )
            _LOGGER.debug("Evening surplus usage hourly today: %s", today_usage_hourly)
            _LOGGER.debug(
                "Evening surplus usage hourly tomorrow: %s", tomorrow_usage_hourly
            )
            _LOGGER.debug(
                "Evening surplus heat pump hourly today: %s", today_heat_pump_hourly
            )
            _LOGGER.debug(
                "Evening surplus heat pump hourly tomorrow: %s",
                tomorrow_heat_pump_hourly,
            )
            _LOGGER.debug("Evening surplus PV hourly today: %s", today_pv_hourly_map)
            _LOGGER.debug(
                "Evening surplus PV hourly tomorrow: %s", tomorrow_pv_hourly_map
            )

        today_required_kwh = (
            today_usage_kwh + today_hp_kwh + today_losses_kwh
        ) * self.margin
        if tomorrow_sufficiency.sufficiency_reached:
            tomorrow_required_kwh = tomorrow_sufficiency.required_sufficiency_kwh
            tomorrow_pv_kwh = tomorrow_sufficiency.pv_sufficiency_kwh
        else:
            tomorrow_required_kwh = tomorrow_sufficiency.required_kwh

        required_kwh = today_required_kwh + tomorrow_required_kwh
        pv_forecast_kwh = today_pv_kwh + tomorrow_pv_kwh
        _LOGGER.debug(
            "Evening surplus step 1 | today_required=(usage %.3f + hp %.3f + losses %.3f) * margin %.3f = %.3f kWh | "
            "tomorrow_required=%.3f kWh | required_total=%.3f kWh | pv_total=%.3f kWh",
            today_usage_kwh,
            today_hp_kwh,
            today_losses_kwh,
            self.margin,
            today_required_kwh,
            tomorrow_required_kwh,
            required_kwh,
            pv_forecast_kwh,
        )
        _LOGGER.debug(
            "Evening surplus sufficiency | required_sufficiency_kwh=%.3f pv_sufficiency_kwh=%.3f sufficiency_hour=%s sufficiency_reached=%s",
            tomorrow_sufficiency.required_sufficiency_kwh,
            tomorrow_sufficiency.pv_sufficiency_kwh,
            tomorrow_sufficiency.sufficiency_hour,
            tomorrow_sufficiency.sufficiency_reached,
        )

        tomorrow_net_kwh = max(0.0, tomorrow_required_kwh - tomorrow_pv_kwh)
        today_net_kwh = max(0.0, today_required_kwh - today_pv_kwh)
        total_needed_kwh = today_net_kwh + tomorrow_net_kwh
        surplus_kwh = max(0.0, reserve_kwh - total_needed_kwh)
        _LOGGER.debug(
            "Evening surplus step 2 | today_net=max(0, %.3f-%.3f)=%.3f kWh | "
            "tomorrow_net=max(0, %.3f-%.3f)=%.3f kWh | total_needed=%.3f kWh | reserve=%.3f kWh | surplus=max(0, reserve-total_needed)=%.3f kWh",
            today_required_kwh,
            today_pv_kwh,
            today_net_kwh,
            tomorrow_required_kwh,
            tomorrow_pv_kwh,
            tomorrow_net_kwh,
            total_needed_kwh,
            reserve_kwh,
            surplus_kwh,
        )

        if surplus_kwh <= 0.0:
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_no_action_outcome(
                        scenario=self.scenario_name,
                        summary="No surplus sell action",
                        reason="No surplus energy available for surplus sell",
                        current_soc=self.current_soc,
                        reserve_kwh=reserve_kwh,
                        required_kwh=required_kwh,
                        pv_forecast_kwh=pv_forecast_kwh,
                        sufficiency_hour=tomorrow_sufficiency.sufficiency_hour,
                        sufficiency_reached=tomorrow_sufficiency.sufficiency_reached,
                        details_extra={
                            "evening_price": round(self.price, 2),
                            "threshold_price": round(self.threshold_price, 2),
                            "surplus_kwh": round(surplus_kwh, 2),
                            "total_needed_kwh": round(total_needed_kwh, 2),
                        },
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=today_start,
                end_hour=history_end_hour,
                end_kind=history_end_kind,
            )

        def _make_outcome(
            target_soc: float, surplus: float, export_w: float
        ) -> DecisionOutcome:
            outcome = build_surplus_sell_outcome(
                target_soc=target_soc,
                current_soc=self.current_soc,
                surplus_kwh=surplus,
                reserve_kwh=reserve_kwh,
                today_net_kwh=today_net_kwh,
                tomorrow_net_kwh=tomorrow_net_kwh,
                total_needed_kwh=total_needed_kwh,
                pv_today_kwh=today_pv_kwh,
                pv_tomorrow_kwh=tomorrow_pv_kwh,
                heat_pump_today_kwh=today_hp_kwh,
                heat_pump_tomorrow_kwh=tomorrow_hp_kwh,
                sufficiency_hour=tomorrow_sufficiency.sufficiency_hour,
                sufficiency_reached=tomorrow_sufficiency.sufficiency_reached,
                export_power_w=export_w,
                evening_price=self.price,
                threshold_price=self.threshold_price,
            )
            return self._apply_history_window(
                self._apply_sell_horizon_details(
                    self._apply_arbitrage_gate_details(outcome)
                ),
                start_hour=today_start,
                end_hour=history_end_hour,
                end_kind=history_end_kind,
            )

        def _make_no_action(current_surplus_kwh: float) -> DecisionOutcome:
            outcome = self._apply_sell_horizon_details(
                self._apply_arbitrage_gate_details(
                    build_no_action_outcome(
                        scenario=self.scenario_name,
                        summary="No surplus sell action",
                        reason="Calculated target SOC does not require discharge",
                        current_soc=self.current_soc,
                        reserve_kwh=reserve_kwh,
                        required_kwh=required_kwh,
                        pv_forecast_kwh=pv_forecast_kwh,
                        sufficiency_hour=tomorrow_sufficiency.sufficiency_hour,
                        sufficiency_reached=tomorrow_sufficiency.sufficiency_reached,
                        details_extra={
                            "evening_price": round(self.price, 2),
                            "threshold_price": round(self.threshold_price, 2),
                            "surplus_kwh": round(current_surplus_kwh, 2),
                            "total_needed_kwh": round(total_needed_kwh, 2),
                        },
                    )
                )
            )
            return self._apply_history_window(
                outcome,
                start_hour=today_start,
                end_hour=history_end_hour,
                end_kind=history_end_kind,
            )

        return SellRequest(
            surplus_kwh=surplus_kwh,
            required_kwh=required_kwh,
            build_outcome_fn=_make_outcome,
            build_no_action_fn=_make_no_action,
        )


async def async_run_evening_sell(
    hass: HomeAssistant,
    *,
    entry_id: str | None = None,
    margin: float | None = None,
    is_primary: bool = True,
    is_first: bool = True,
    trigger: str = "manual:evening_sell",
) -> None:
    """Run evening peak sell routine."""
    entry = resolve_entry(hass, entry_id)
    if entry is None:
        return
    strategy = EveningSellStrategy(
        hass,
        entry_id=entry_id,
        margin=margin,
        is_primary=is_primary,
        is_first=is_first,
    )
    async with active_decision_audit(hass, entry, trigger=trigger):
        await strategy.run()

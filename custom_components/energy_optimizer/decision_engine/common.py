"""Shared helpers for decision engine modules."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from ..calculations.battery import (
    apply_efficiency_compensation,
    calculate_charge_current,
    calculate_charge_target_soc,
    calculate_soc_delta,
    calculate_target_soc_from_reserve,
    soc_to_kwh,
)
from ..calculations.energy import (
    calculate_losses,
    calculate_sufficiency_window,
    hourly_demand,
)
from ..calculations.utils import build_hourly_usage_array
from ..const import (
    CONF_BATTERY_CAPACITY_AH,
    CONF_BATTERY_EFFICIENCY,
    CONF_BATTERY_SOC_SENSOR,
    CONF_BATTERY_VOLTAGE,
    CONF_MAX_CHARGE_CURRENT,
    CONF_MAX_SOC,
    CONF_MIN_SOC,
    CONF_MIN_SOC_PV,
    CONF_PROG2_SOC_ENTITY,
    CONF_PROG3_SOC_ENTITY,
    CONF_PROG4_SOC_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    CONF_PV_FORECAST_TODAY,
    DEFAULT_BATTERY_CAPACITY_AH,
    DEFAULT_BATTERY_EFFICIENCY,
    DEFAULT_BATTERY_VOLTAGE,
    DEFAULT_MAX_CHARGE_CURRENT,
    DEFAULT_MAX_SOC,
    DEFAULT_MIN_SOC,
    DEFAULT_MIN_SOC_PV,
    DOMAIN,
)
from ..controllers.inverter import set_program_soc
from ..helpers import get_required_float_state
from ..market_windows import (
    MarketWindowResolver,
    MarketWindows,
    ResolvedMarketWindow,
    market_window_resolver,
)
from ..utils.decision_dump import record_step
from ..utils.forecast import get_heat_pump_forecast_window, get_pv_forecast_window
from ..utils.logging import DecisionOutcome, log_decision_unified
from ..utils.pv_forecast import MorningPVForecast, get_morning_pv_forecast
from ..utils.time_window import build_hour_window

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Context, HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Gap and reserve-need threshold separating a charge decision from the rest.
GAP_EPSILON_KWH = 0.001


@dataclasses.dataclass(frozen=True, slots=True)
class BatteryConfig:
    """Battery configuration extracted from config entry data."""

    capacity_ah: float
    voltage: float
    min_soc: float
    min_soc_pv: float
    max_soc: float
    efficiency: float
    max_charge_current: int = DEFAULT_MAX_CHARGE_CURRENT


@dataclasses.dataclass(frozen=True, slots=True)
class ForecastData:
    """PV, heat pump, usage and loss forecast data for a time window."""

    start_hour: int
    end_hour: int
    hours: int
    hourly_usage: list[float]
    usage_kwh: float
    heat_pump_kwh: float
    heat_pump_hourly: dict[int, float]
    pv_forecast_kwh: float
    pv_forecast_hourly: dict[int, float]
    losses_hourly: float
    losses_kwh: float
    margin: float
    morning_pv_forecast: MorningPVForecast | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class SufficiencyResult:
    """Result of calculate_sufficiency_window for a time window."""

    required_kwh: float
    required_sufficiency_kwh: float
    pv_sufficiency_kwh: float
    sufficiency_hour: int
    sufficiency_reached: bool


@dataclasses.dataclass(frozen=True, slots=True)
class EnergyBalance:
    """Core energy balance for a decision window."""

    reserve_kwh: float
    required_kwh: float
    needed_reserve_kwh: float
    gap_kwh: float
    pv_compensation_factor: float | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ChargeAction:
    """Charge calculation result reusable by morning and afternoon."""

    gap_to_charge_kwh: float
    soc_delta: float
    target_soc: float
    charge_current: float


def build_forecast_hour_window(
    start_hour: int,
    end_hour: int,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> list[int]:
    """Build an hourly sequence, preserving absolute spans across midnight."""
    if start_at is not None and end_at is not None:
        duration_hours = int(
            (dt_util.as_utc(end_at) - dt_util.as_utc(start_at)).total_seconds() // 3600
        )
        if duration_hours > 0:
            return [(start_hour + offset) % 24 for offset in range(duration_hours)]
    return build_hour_window(start_hour, end_hour)


def get_battery_config(config: dict[str, Any]) -> BatteryConfig:
    """Extract battery configuration from config entry data."""
    return BatteryConfig(
        capacity_ah=config.get(CONF_BATTERY_CAPACITY_AH, DEFAULT_BATTERY_CAPACITY_AH),
        voltage=config.get(CONF_BATTERY_VOLTAGE, DEFAULT_BATTERY_VOLTAGE),
        min_soc=config.get(CONF_MIN_SOC, DEFAULT_MIN_SOC),
        min_soc_pv=config.get(CONF_MIN_SOC_PV, DEFAULT_MIN_SOC_PV),
        max_soc=config.get(CONF_MAX_SOC, DEFAULT_MAX_SOC),
        efficiency=config.get(CONF_BATTERY_EFFICIENCY, DEFAULT_BATTERY_EFFICIENCY),
        max_charge_current=config.get(
            CONF_MAX_CHARGE_CURRENT, DEFAULT_MAX_CHARGE_CURRENT
        ),
    )


async def gather_forecasts(
    hass: HomeAssistant,
    config: dict[str, Any],
    *,
    start_hour: int,
    end_hour: int,
    margin: float,
    entry_id: str,
    apply_efficiency: bool = True,
    compensate: bool = True,
    use_morning_pv_fallback: bool = False,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ForecastData:
    """Gather all forecast data for a time window."""
    hour_window = build_forecast_hour_window(
        start_hour,
        end_hour,
        start_at=start_at,
        end_at=end_at,
    )
    hours = max(len(hour_window), 1)

    hourly_usage = build_hourly_usage_array(
        config,
        hass.states.get,
        daily_load_fallback=None,
    )
    usage_kwh = sum(hourly_usage[hour] for hour in hour_window)

    heat_pump_kwh, heat_pump_hourly = await get_heat_pump_forecast_window(
        hass,
        config,
        start_hour=start_hour,
        end_hour=end_hour,
        hours_ahead=hours,
    )
    morning_pv_forecast = None
    if use_morning_pv_fallback:
        if config.get(CONF_PV_FORECAST_TODAY):
            pv_kwargs: dict[str, Any] = {}
            if start_at is not None:
                pv_kwargs["start_at"] = start_at
            if end_at is not None:
                pv_kwargs["end_at"] = end_at
            morning_pv_forecast = get_morning_pv_forecast(
                hass,
                config,
                start_hour=start_hour,
                end_hour=end_hour,
                apply_efficiency=apply_efficiency,
                **pv_kwargs,
            )
            pv_forecast_kwh = morning_pv_forecast.total_kwh
            pv_forecast_hourly = morning_pv_forecast.hourly_kwh
        else:
            pv_forecast_kwh, pv_forecast_hourly = get_pv_forecast_window(
                hass,
                config,
                start_hour=start_hour,
                end_hour=end_hour,
                apply_efficiency=apply_efficiency,
                compensate=compensate,
                entry_id=entry_id,
            )
    else:
        pv_forecast_kwh, pv_forecast_hourly = get_pv_forecast_window(
            hass,
            config,
            start_hour=start_hour,
            end_hour=end_hour,
            apply_efficiency=apply_efficiency,
            compensate=compensate,
            entry_id=entry_id,
        )
    losses_hourly, losses_kwh = calculate_losses(hass, config, hours=hours)

    return ForecastData(
        start_hour=start_hour,
        end_hour=end_hour,
        hours=hours,
        hourly_usage=hourly_usage,
        usage_kwh=usage_kwh,
        heat_pump_kwh=heat_pump_kwh,
        heat_pump_hourly=heat_pump_hourly,
        pv_forecast_kwh=pv_forecast_kwh,
        pv_forecast_hourly=pv_forecast_hourly,
        losses_hourly=losses_hourly,
        losses_kwh=losses_kwh,
        margin=margin,
        morning_pv_forecast=morning_pv_forecast,
        start_at=start_at,
        end_at=end_at,
    )


def compute_sufficiency(
    forecasts: ForecastData,
    *,
    calculator: Callable[
        ..., tuple[float, float, float, int, bool]
    ] = calculate_sufficiency_window,
) -> SufficiencyResult:
    """Compute sufficiency window from gathered forecasts."""
    (
        required_kwh,
        required_sufficiency_kwh,
        pv_sufficiency_kwh,
        sufficiency_hour,
        sufficiency_reached,
    ) = calculator(
        start_hour=forecasts.start_hour,
        end_hour=forecasts.end_hour,
        hourly_usage=forecasts.hourly_usage,
        heat_pump_hourly=forecasts.heat_pump_hourly,
        losses_hourly=forecasts.losses_hourly,
        margin=forecasts.margin,
        pv_forecast_hourly=forecasts.pv_forecast_hourly,
        hour_window=build_forecast_hour_window(
            forecasts.start_hour,
            forecasts.end_hour,
            start_at=forecasts.start_at,
            end_at=forecasts.end_at,
        ),
    )
    result = SufficiencyResult(
        required_kwh=required_kwh,
        required_sufficiency_kwh=required_sufficiency_kwh,
        pv_sufficiency_kwh=pv_sufficiency_kwh,
        sufficiency_hour=sufficiency_hour,
        sufficiency_reached=sufficiency_reached,
    )
    if (
        forecasts.morning_pv_forecast is not None
        and not forecasts.morning_pv_forecast.sufficiency_available
    ):
        return SufficiencyResult(
            required_kwh=result.required_kwh,
            required_sufficiency_kwh=0.0,
            pv_sufficiency_kwh=0.0,
            sufficiency_hour=forecasts.end_hour,
            sufficiency_reached=False,
        )
    return result


def resolve_arbitrage_margin_gate(
    sell_price: float,
    min_arbitrage_price: float,
    buy_reference: ResolvedMarketWindow,
) -> tuple[bool, dict[str, float | str]]:
    """Return the Arbitrage Margin gate result and diagnostic details.

    The `min_arbitrage_price` config key now represents a minimum Arbitrage
    Margin threshold instead of an absolute sell-price floor. The margin is
    calculated as `sell_price - buy_reference.price` and acts only as a strict
    on/off gate; it does not scale the arbitrage energy volume. A reference
    without a price fails the gate closed.
    """
    buy_reference_price = buy_reference.price
    buy_reference_source = str(buy_reference.source)
    details: dict[str, float | str] = {
        "sell_price": round(sell_price, 2),
        "min_arbitrage_price": round(float(min_arbitrage_price or 0.0), 2),
        "buy_reference_source": buy_reference_source,
    }
    if buy_reference_price is None:
        details["arbitrage_reason"] = "missing_buy_reference_price"
        record_step(
            "arbitrage_margin_gate",
            kind="gate",
            inputs={
                "sell_price": round(sell_price, 2),
                "buy_reference_price": None,
                "buy_reference_source": buy_reference_source,
            },
            result=False,
        )
        return False, details

    arbitrage_margin = sell_price - buy_reference_price
    details["buy_reference_price"] = round(buy_reference_price, 2)
    details["arbitrage_margin"] = round(arbitrage_margin, 2)
    if arbitrage_margin <= float(min_arbitrage_price or 0.0):
        details["arbitrage_reason"] = "margin_below_threshold"
        record_step(
            "arbitrage_margin_gate",
            kind="gate",
            inputs={
                "sell_price": round(sell_price, 2),
                "buy_reference_price": round(buy_reference_price, 2),
                "buy_reference_source": buy_reference_source,
                "arbitrage_margin": round(arbitrage_margin, 2),
                "threshold": round(float(min_arbitrage_price or 0.0), 2),
            },
            result=False,
        )
        return False, details

    details["arbitrage_reason"] = "enabled"
    record_step(
        "arbitrage_margin_gate",
        kind="gate",
        inputs={
            "sell_price": round(sell_price, 2),
            "buy_reference_price": round(buy_reference_price, 2),
            "buy_reference_source": buy_reference_source,
            "arbitrage_margin": round(arbitrage_margin, 2),
            "threshold": round(float(min_arbitrage_price or 0.0), 2),
        },
        result=True,
    )
    return True, details


def resolve_demand_price_gate(
    buy_price: float | None,
    demand_price: float | None,
    efficiency: float,
) -> tuple[bool, dict[str, float | str | None]]:
    """Return whether the Demand Window Price blocks a charge for consumption.

    A kWh bought into the battery delivers `η²` kWh (`efficiency` is one-way,
    in percent), so the purchase is blocked when `buy_price / η²` is not below
    the Demand Window Price. Without both prices the gate is not applied.
    """
    details: dict[str, float | str | None] = {
        "buy_window_price": buy_price,
        "demand_window_price": (
            round(demand_price, 3) if demand_price is not None else None
        ),
    }
    if buy_price is None or demand_price is None or efficiency <= 0:
        details["demand_price_gate"] = "unavailable"
        return False, details

    delivered_price = buy_price / (efficiency / 100.0) ** 2
    blocked = delivered_price >= demand_price
    details["delivered_price"] = round(delivered_price, 3)
    details["demand_price_gate"] = "blocked" if blocked else "passed"
    record_step(
        "demand_price_gate",
        kind="gate",
        inputs={
            "buy_window_price": buy_price,
            "delivered_price": round(delivered_price, 3),
            "demand_window_price": round(demand_price, 3),
        },
        result=not blocked,
    )
    return blocked, details


def calculate_charge_action(
    bc: BatteryConfig,
    *,
    gap_kwh: float,
    current_soc: float,
    target_charge_time_hours: float = 2.0,
    target_floor: float | None = None,
) -> ChargeAction:
    """Calculate charge parameters from energy gap.

    The target is derived from the Charge Base -- the maximum of the reported
    SOC and ``target_floor`` (defaulting to ``bc.min_soc``) -- so a battery that
    starts below the floor still charges toward at least that floor. When the
    reported SOC is below the floor, the fill-to-floor energy is added to the
    gap before sizing the charge current, keeping the requested current able to
    deliver the full window energy. Reported-SOC-only math (reserve, arbitrage)
    is untouched.
    """
    if target_floor is None:
        target_floor = bc.min_soc
    gap_to_charge_kwh = apply_efficiency_compensation(gap_kwh, bc.efficiency)
    soc_delta = calculate_soc_delta(
        gap_to_charge_kwh,
        capacity_ah=bc.capacity_ah,
        voltage=bc.voltage,
    )
    target_base = max(current_soc, target_floor)
    if target_base != current_soc:
        _LOGGER.warning(
            "Charge action target base clamped to floor %.1f (reported SOC %.1f)",
            target_floor,
            current_soc,
        )
    target_soc = calculate_charge_target_soc(
        target_base + soc_delta,
        max_soc=bc.max_soc,
    )
    fill_kwh = 0.0
    if current_soc < target_floor:
        fill_kwh = soc_to_kwh(
            target_floor - current_soc,
            bc.capacity_ah,
            bc.voltage,
        )
    total_energy_kwh = gap_to_charge_kwh + fill_kwh
    charge_current = calculate_charge_current(
        total_energy_kwh,
        current_soc=current_soc,
        capacity_ah=bc.capacity_ah,
        voltage=bc.voltage,
        target_charge_time_hours=target_charge_time_hours,
    )
    action = ChargeAction(
        gap_to_charge_kwh=gap_to_charge_kwh,
        soc_delta=soc_delta,
        target_soc=target_soc,
        charge_current=charge_current,
    )
    record_step(
        "charge_action",
        kind="calculation",
        inputs={
            "gap_kwh": round(gap_kwh, 2),
            "current_soc": round(current_soc, 1),
            "target_charge_time_hours": round(target_charge_time_hours, 2),
            "target_base": round(target_base, 1),
            "target_floor": round(target_floor, 1),
        },
        result={
            "target_soc": round(action.target_soc, 1),
            "charge_current_a": round(action.charge_current, 1),
            "to_charge_kwh": round(action.gap_to_charge_kwh, 2),
            "fill_to_floor_kwh": round(fill_kwh, 3),
        },
    )
    return action


def calculate_target_soc_from_needed_reserve(
    *,
    needed_reserve_kwh: float,
    min_soc: float,
    max_soc: float,
    capacity_ah: float,
    voltage: float,
) -> float:
    """Calculate absolute target SOC from needed reserve for no-action paths."""
    return calculate_target_soc_from_reserve(
        needed_reserve_kwh=needed_reserve_kwh,
        min_soc=min_soc,
        max_soc=max_soc,
        capacity_ah=capacity_ah,
        voltage=voltage,
    )


def build_no_action_outcome(
    *,
    scenario: str,
    reason: str,
    summary: str = "No action needed",
    current_soc: float,
    reserve_kwh: float,
    required_kwh: float,
    pv_forecast_kwh: float,
    sufficiency_hour: int | None = None,
    sufficiency_reached: bool | None = None,
    details_extra: dict[str, Any] | None = None,
) -> DecisionOutcome:
    """Build a shared no-action decision outcome payload."""
    details: dict[str, Any] = {
        "result": summary,
        "current_soc": round(current_soc, 1),
        "reserve_kwh": round(reserve_kwh, 2),
        "required_kwh": round(required_kwh, 2),
        "pv_forecast_kwh": round(pv_forecast_kwh, 2),
    }

    if sufficiency_hour is not None and sufficiency_reached is not None:
        details["sufficiency_hour"] = sufficiency_hour
        details["sufficiency_reached"] = sufficiency_reached

    if details_extra:
        details.update(details_extra)

    return DecisionOutcome(
        scenario=scenario,
        action_type="no_action",
        summary=summary,
        reason=reason,
        details=details,
    )


def mark_secure_energy(
    outcome: DecisionOutcome,
    *,
    current_soc: float,
    target_soc: float,
    gap_kwh: float,
    program_number: int | None = None,
    program_numbers: Sequence[int] | None = None,
) -> None:
    """Label a no-grid-charge outcome as Secure Energy.

    The caller decides eligibility from its own independent reserve signal. The
    label is a decision, independent of whether the program SOC already held the
    target. Inverter writes are not changed here.
    """
    outcome.action_type = "secure_energy"
    outcome.summary = (
        f"Energy reserve secured at {target_soc:.0f}% without grid charging"
    )
    outcome.details.update(
        {
            "result": outcome.summary,
            "current_soc": round(current_soc, 1),
            "target_soc": round(target_soc, 1),
            "gap_kwh": round(gap_kwh, 2),
            "grid_charge_kwh": 0.0,
        }
    )
    if program_number is not None:
        outcome.details["program_number"] = program_number
    if program_numbers is not None:
        outcome.details["program_numbers"] = list(program_numbers)


def mark_running_from_grid(
    outcome: DecisionOutcome,
    *,
    current_soc: float,
    target_soc: float,
    program_numbers: Sequence[int],
) -> None:
    """Label an outcome as Running From Grid: the purchase was blocked by price."""
    outcome.action_type = "running_from_grid"
    outcome.summary = f"Running from grid, battery held at {target_soc:.0f}%"
    outcome.details.update(
        {
            "result": outcome.summary,
            "current_soc": round(current_soc, 1),
            "target_soc": round(target_soc, 1),
            "grid_charge_kwh": 0.0,
            "program_numbers": list(program_numbers),
        }
    )


async def handle_no_action_soc_update(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    integration_context: Context,
    prog_soc_entity: str,
    current_prog_soc: float,
    target_soc: float,
    outcome: DecisionOutcome,
) -> bool:
    """Handle no-action path: conditionally update program SOC and log outcome."""
    entities_changed: list[dict[str, float | str]] = []
    if abs(target_soc - current_prog_soc) > 0.01:
        await set_program_soc(
            hass,
            prog_soc_entity,
            target_soc,
            entry=entry,
            logger=_LOGGER,
            context=integration_context,
        )
        entities_changed.append({"entity_id": prog_soc_entity, "value": target_soc})

    if entities_changed:
        outcome.summary = f"Set program SOC to {target_soc:.0f}%"
        outcome.entities_changed = entities_changed

    await log_decision_unified(
        hass, entry, outcome, context=integration_context, logger=_LOGGER
    )
    return bool(entities_changed)


def resolve_entry(hass: HomeAssistant, entry_id: str | None) -> ConfigEntry | None:
    """Resolve a config entry for the integration.

    If entry_id is provided, validates and returns the matching entry.
    If entry_id is None, returns the single entry if exactly one exists.
    """
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            _LOGGER.error("Invalid entry_id '%s' for %s", entry_id, DOMAIN)
            return None
        return entry

    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        _LOGGER.error("No Energy Optimizer configuration found")
        return None
    if len(entries) > 1:
        _LOGGER.error(
            "Multiple %s config entries exist; service call must include entry_id",
            DOMAIN,
        )
        return None

    return entries[0]


class MarketWindowReader:
    """Mixin for strategies that read one Market Window snapshot per run.

    The injected resolver wins; otherwise the entry's own is used. The strategy
    entry points validate the entry before building a strategy, so it resolves.
    """

    hass: HomeAssistant
    _entry_id: str | None
    _injected_resolver: MarketWindowResolver | None
    windows: MarketWindows

    @property
    def _resolver(self) -> MarketWindowResolver:
        """Return the injected resolver, else the entry's own."""
        if self._injected_resolver is not None:
            return self._injected_resolver
        entry = resolve_entry(self.hass, self._entry_id)
        if entry is None:
            raise ValueError("Market Window Resolver needs a valid config entry")
        return market_window_resolver(self.hass, entry.entry_id)


def get_entry_data(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    """Return runtime integration data dict for an entry, when available."""
    if (
        DOMAIN in hass.data
        and entry_id in hass.data[DOMAIN]
        and isinstance(hass.data[DOMAIN][entry_id], dict)
    ):
        return hass.data[DOMAIN][entry_id]
    return None


def get_required_prog2_soc_state(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, float] | None:
    """Return Program 2 SOC entity id and value when available."""
    prog2_soc_entity = config.get(CONF_PROG2_SOC_ENTITY)
    prog2_soc_value = get_required_float_state(
        hass,
        prog2_soc_entity,
        entity_name="Program 2 SOC entity",
    )
    if prog2_soc_value is None:
        return None
    return str(prog2_soc_entity), prog2_soc_value


def get_required_prog3_soc_state(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, float] | None:
    """Return Program 3 SOC entity id and value when available."""
    prog3_soc_entity = config.get(CONF_PROG3_SOC_ENTITY)
    prog3_soc_value = get_required_float_state(
        hass,
        prog3_soc_entity,
        entity_name="Program 3 SOC entity",
    )
    if prog3_soc_value is None:
        return None
    return str(prog3_soc_entity), prog3_soc_value


def get_required_prog4_soc_state(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, float] | None:
    """Return Program 4 SOC entity id and value when available."""
    prog4_soc_entity = config.get(CONF_PROG4_SOC_ENTITY)
    prog4_soc_value = get_required_float_state(
        hass,
        prog4_soc_entity,
        entity_name="Program 4 SOC entity",
    )
    if prog4_soc_value is None:
        return None
    return str(prog4_soc_entity), prog4_soc_value


def get_required_prog5_soc_state(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, float] | None:
    """Return Program 5 SOC entity id and value when available."""
    prog5_soc_entity = config.get(CONF_PROG5_SOC_ENTITY)
    prog5_soc_value = get_required_float_state(
        hass,
        prog5_soc_entity,
        entity_name="Program 5 SOC entity",
    )
    if prog5_soc_value is None:
        return None
    return str(prog5_soc_entity), prog5_soc_value


def get_required_current_soc_state(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, float] | None:
    """Return battery SOC entity id and value when available."""
    battery_soc_entity = config.get(CONF_BATTERY_SOC_SENSOR)
    current_soc = get_required_float_state(
        hass,
        battery_soc_entity,
        entity_name="Battery SOC sensor",
    )
    if current_soc is None:
        return None
    return str(battery_soc_entity), current_soc


def build_charge_outcome_base(
    *,
    scenario: str,
    action: ChargeAction,
    balance: EnergyBalance,
    forecasts: ForecastData,
    current_soc: float,
    efficiency: float,
    pv_compensation_factor: float | None,
    arbitrage_kwh: float | None = None,
    details_extra: dict[str, Any] | None = None,
) -> DecisionOutcome:
    """Build the shared charge decision outcome payload."""
    summary = f"Battery scheduled to charge to {action.target_soc:.0f}%"
    if arbitrage_kwh is None:
        reason = (
            f"Gap {action.gap_to_charge_kwh:.1f} kWh, reserve {balance.reserve_kwh:.1f} kWh, "
            f"required {balance.required_kwh:.1f} kWh, PV {forecasts.pv_forecast_kwh:.1f} kWh, "
            f"current {action.charge_current:.0f} A"
        )
    else:
        reason = (
            f"Gap {action.gap_to_charge_kwh:.1f} kWh, reserve {balance.reserve_kwh:.1f} kWh, "
            f"required {balance.required_kwh:.1f} kWh, PV {forecasts.pv_forecast_kwh:.1f} kWh, "
            f"arbitrage {arbitrage_kwh:.1f} kWh, current {action.charge_current:.0f} A"
        )

    details = {
        "result": summary,
        "target_soc": round(action.target_soc, 1),
        "current_soc": round(current_soc, 1),
        "needed_reserve_kwh": round(balance.needed_reserve_kwh, 2),
        "reserve_kwh": round(balance.reserve_kwh, 2),
        "required_kwh": round(balance.required_kwh, 2),
        "to_charge_kwh": round(action.gap_to_charge_kwh, 2),
        "gap_kwh": round(balance.gap_kwh, 2),
        "losses_kwh": round(forecasts.losses_kwh, 2),
        "pv_forecast_kwh": round(forecasts.pv_forecast_kwh, 2),
        "pv_compensation_factor": (
            round(pv_compensation_factor, 4)
            if pv_compensation_factor is not None
            else None
        ),
        "heat_pump_kwh": round(forecasts.heat_pump_kwh, 2),
        "charge_current_a": round(action.charge_current, 1),
        "efficiency": round(efficiency, 1),
        "margin": round(forecasts.margin, 2),
        "usage_kwh": round(forecasts.usage_kwh, 2),
        "window_start_hour": forecasts.start_hour,
        "window_end_hour": forecasts.end_hour,
        "window_end_day_offset": int(forecasts.end_hour < forecasts.start_hour),
        "window_duration_hours": len(
            build_hour_window(forecasts.start_hour, forecasts.end_hour)
        ),
        "window_hours": build_hour_window(
            forecasts.start_hour,
            forecasts.end_hour,
        ),
    }
    if arbitrage_kwh is not None:
        details["arbitrage_kwh"] = round(arbitrage_kwh, 2)
    if details_extra:
        details.update(details_extra)

    return DecisionOutcome(
        scenario=scenario,
        action_type="charge",
        summary=summary,
        reason=reason,
        details=details,
    )


def build_morning_charge_outcome(
    *,
    scenario: str,
    action: ChargeAction,
    balance: EnergyBalance,
    forecasts: ForecastData,
    sufficiency: SufficiencyResult,
    needed_reserve_sufficiency_kwh: float,
    gap_sufficiency_kwh: float,
    current_soc: float,
    efficiency: float,
    pv_compensation_factor: float | None,
    arbitrage_kwh: float | None = None,
    arbitrage_details: dict[str, float | str] | None = None,
) -> DecisionOutcome:
    """Build a morning charge decision outcome."""
    details_extra: dict[str, Any] = {
        "required_sufficiency_kwh": round(sufficiency.required_sufficiency_kwh, 2),
        "pv_sufficiency_kwh": round(sufficiency.pv_sufficiency_kwh, 2),
        "needed_reserve_sufficiency_kwh": round(needed_reserve_sufficiency_kwh, 2),
        "gap_full_kwh": round(balance.gap_kwh, 2),
        "gap_sufficiency_kwh": round(gap_sufficiency_kwh, 2),
        "gap_before_clamp_kwh": round(balance.gap_kwh, 2),
        "gap_clamped_kwh": round(max(balance.gap_kwh, 0.0), 2),
        "sufficiency_hour": sufficiency.sufficiency_hour,
        "sufficiency_reached": sufficiency.sufficiency_reached,
        **(
            forecasts.morning_pv_forecast.audit_details()
            if forecasts.morning_pv_forecast is not None
            else {}
        ),
        **(arbitrage_details or {}),
    }

    return build_charge_outcome_base(
        scenario=scenario,
        action=action,
        balance=balance,
        forecasts=forecasts,
        current_soc=current_soc,
        efficiency=efficiency,
        pv_compensation_factor=pv_compensation_factor,
        arbitrage_kwh=arbitrage_kwh,
        details_extra=details_extra,
    )


def _compute_arbitrage_from_cap(
    *,
    bc: BatteryConfig,
    forecasts: ForecastData,
    sell_start_hour: int,
    current_soc: float,
    required_kwh: float,
    cap_kwh: float,
) -> tuple[float, dict[str, float | int]]:
    """Compute arbitrage kWh and capacity/surplus metrics given a pre-resolved cap.

    Shared by afternoon (cap = forecast_adjusted) and morning (cap = remaining_kwh).
    Returns (arbitrage_kwh, metrics) where arbitrage_kwh may be 0.0 if arb_limit is zero.
    Callers are responsible for setting arbitrage_reason in their own details dict.
    """
    capacity_kwh = soc_to_kwh(100.0, bc.capacity_ah, bc.voltage)
    current_energy_kwh = soc_to_kwh(current_soc, bc.capacity_ah, bc.voltage)
    free_after = capacity_kwh - (current_energy_kwh + required_kwh)

    now = dt_util.as_local(dt_util.utcnow())
    forecast_starts_later = (
        forecasts.start_at is not None
        and dt_util.as_local(forecasts.start_at).date() > now.date()
    )
    surplus_start = (
        forecasts.start_hour
        if forecast_starts_later
        else max(forecasts.start_hour, now.hour)
    )
    surplus_end = min(sell_start_hour, forecasts.end_hour)
    if surplus_end <= surplus_start:
        surplus_kwh = 0.0
    else:
        surplus_kwh = sum(
            max(
                forecasts.pv_forecast_hourly.get(hour, 0.0)
                - hourly_demand(
                    hour,
                    hourly_usage=forecasts.hourly_usage,
                    heat_pump_hourly=forecasts.heat_pump_hourly,
                    losses_hourly=forecasts.losses_hourly,
                    margin=forecasts.margin,
                ),
                0.0,
            )
            for hour in range(surplus_start, surplus_end)
        )

    arb_limit = max(free_after - surplus_kwh, 0.0)
    arbitrage_kwh = min(arb_limit, cap_kwh)

    metrics: dict[str, float | int] = {
        "surplus_kwh": round(surplus_kwh, 2),
        "free_after_kwh": round(free_after, 2),
        "arb_limit_kwh": round(arb_limit, 2),
        "sell_window_start_hour": int(sell_start_hour),
    }
    return arbitrage_kwh, metrics


def build_evening_sell_outcome(
    *,
    scenario: str = "Evening Peak Sell",
    action_type: str = "high_sell",
    price_metric_key: str = "evening_price",
    threshold_metric_key: str = "threshold_price",
    target_soc: float,
    current_soc: float,
    surplus_kwh: float,
    reserve_kwh: float,
    required_kwh: float,
    pv_forecast_kwh: float,
    heat_pump_kwh: float,
    losses_kwh: float,
    start_hour: int,
    end_hour: int,
    export_power_w: float,
    evening_price: float | None,
    threshold_price: float,
) -> DecisionOutcome:
    """Build an evening sell decision outcome."""
    summary = f"Battery scheduled to sell down to {target_soc:.0f}%"
    return DecisionOutcome(
        scenario=scenario,
        action_type=action_type,
        summary=summary,
        reason=(
            f"Surplus {surplus_kwh:.1f} kWh, reserve {reserve_kwh:.1f} kWh, "
            f"required {required_kwh:.1f} kWh, PV {pv_forecast_kwh:.1f} kWh"
        ),
        details={
            "result": summary,
            "current_soc": round(current_soc, 1),
            "target_soc": round(target_soc, 1),
            "surplus_kwh": round(surplus_kwh, 2),
            "reserve_kwh": round(reserve_kwh, 2),
            "required_kwh": round(required_kwh, 2),
            "pv_forecast_kwh": round(pv_forecast_kwh, 2),
            "heat_pump_kwh": round(heat_pump_kwh, 2),
            "losses_kwh": round(losses_kwh, 2),
            "export_power_w": round(export_power_w, 0),
            price_metric_key: (
                round(evening_price, 2) if evening_price is not None else None
            ),
            threshold_metric_key: round(threshold_price, 2),
            "start_hour": start_hour,
            "end_hour": end_hour,
        },
    )


def build_surplus_sell_outcome(
    *,
    scenario: str = "Evening Peak Sell",
    action_type: str = "sell",
    price_metric_key: str = "evening_price",
    threshold_metric_key: str = "threshold_price",
    target_soc: float,
    current_soc: float,
    surplus_kwh: float,
    reserve_kwh: float,
    today_net_kwh: float,
    tomorrow_net_kwh: float,
    total_needed_kwh: float,
    pv_today_kwh: float,
    pv_tomorrow_kwh: float,
    heat_pump_today_kwh: float,
    heat_pump_tomorrow_kwh: float,
    sufficiency_hour: int,
    sufficiency_reached: bool,
    export_power_w: float,
    evening_price: float | None,
    threshold_price: float,
) -> DecisionOutcome:
    """Build a surplus-sell decision outcome."""
    summary = f"Surplus sell: battery scheduled to sell down to {target_soc:.0f}%"
    return DecisionOutcome(
        scenario=scenario,
        action_type=action_type,
        summary=summary,
        reason=(
            f"Surplus {surplus_kwh:.1f} kWh, reserve {reserve_kwh:.1f} kWh, "
            f"today net {today_net_kwh:.1f} kWh, tomorrow net {tomorrow_net_kwh:.1f} kWh"
        ),
        details={
            "result": summary,
            "current_soc": round(current_soc, 1),
            "target_soc": round(target_soc, 1),
            "surplus_kwh": round(surplus_kwh, 2),
            "reserve_kwh": round(reserve_kwh, 2),
            "today_net_kwh": round(today_net_kwh, 2),
            "tomorrow_net_kwh": round(tomorrow_net_kwh, 2),
            "total_needed_kwh": round(total_needed_kwh, 2),
            "pv_today_kwh": round(pv_today_kwh, 2),
            "pv_tomorrow_kwh": round(pv_tomorrow_kwh, 2),
            "heat_pump_today_kwh": round(heat_pump_today_kwh, 2),
            "heat_pump_tomorrow_kwh": round(heat_pump_tomorrow_kwh, 2),
            "sufficiency_hour": sufficiency_hour,
            "sufficiency_reached": sufficiency_reached,
            "export_power_w": round(export_power_w, 0),
            price_metric_key: (
                round(evening_price, 2) if evening_price is not None else None
            ),
            threshold_metric_key: round(threshold_price, 2),
        },
    )

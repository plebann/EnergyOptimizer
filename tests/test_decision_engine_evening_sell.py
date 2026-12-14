"""Tests for evening sell decision engine logic."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.energy_optimizer.calculations.price_windows import (
    ArbitrageBuyHourResult,
)
from custom_components.energy_optimizer.const import (
    CONF_BATTERY_CAPACITY_AH,
    CONF_BATTERY_EFFICIENCY,
    CONF_BATTERY_SOC_SENSOR,
    CONF_BATTERY_VOLTAGE,
    CONF_BUY_PRICE_SENSOR,
    CONF_DAILY_GRID_EXPORT_SENSOR,
    CONF_EXPORT_POWER_ENTITY,
    CONF_MAX_DISCHARGE_POWER,
    CONF_MAX_EXPORT_POWER,
    CONF_MIN_ARBITRAGE_PRICE,
    CONF_MIN_SOC,
    CONF_PROG3_SOC_ENTITY,
    CONF_PROG3_TIME_START_ENTITY,
    CONF_PROG4_SOC_ENTITY,
    CONF_PROG4_TIME_START_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    CONF_PROG5_TIME_START_ENTITY,
    CONF_PV_FORECAST_REMAINING,
    CONF_PV_PRODUCTION_SENSOR,
    CONF_TEST_MODE,
    CONF_WORK_MODE_ENTITY,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine.evening_sell import (
    EveningSellStrategy,
    async_run_evening_sell,
)
from custom_components.energy_optimizer.decision_engine.sell_base import SellRequest
from custom_components.energy_optimizer.helpers import get_float_state_info
from custom_components.energy_optimizer.market_windows import (
    LowTariff,
    MarketWindows,
    MarketWindowSource,
    RankedMarketWindow,
    ResolvedMarketWindow,
    StaticMarketWindowResolver,
    default_market_windows,
)
from custom_components.energy_optimizer.utils.logging import DecisionOutcome

pytestmark = pytest.mark.enable_socket

SELL_BASE = "custom_components.energy_optimizer.decision_engine.sell_base"
EVENING = "custom_components.energy_optimizer.decision_engine.evening_sell"


def _state(value: str) -> MagicMock:
    state = MagicMock()
    if isinstance(value, tuple):
        state.state, state.attributes = value
    else:
        state.state = value
        state.attributes = {}
    return state


_NOW = datetime(2026, 2, 24, 17, tzinfo=ZoneInfo("Europe/Warsaw"))


def _hour_window(
    day_offset: int, hour: int, price: float | None
) -> ResolvedMarketWindow:
    """Build a one-hour price-resolved window on the day of _NOW."""
    start = datetime.combine(
        _NOW.date() + timedelta(days=day_offset), time(hour), tzinfo=_NOW.tzinfo
    )
    return ResolvedMarketWindow(
        start=start,
        end=start + timedelta(hours=1),
        price=price,
        source=MarketWindowSource.PRICES,
    )


def _default_night_buy() -> ResolvedMarketWindow:
    return default_market_windows(_NOW).night_buy


def _windows(
    *,
    primary_hour: int = 17,
    primary_price: float = 700.0,
    secondary_hour: int | None = None,
    secondary_price: float | None = None,
    tomorrow_morning_price: float | None = None,
    night_buy: ResolvedMarketWindow | None = None,
    night_buy_start_hour: int = 1,
) -> MarketWindows:
    """Build the Market Window snapshot an Evening Sell run reads."""
    if night_buy is None:
        start = datetime.combine(
            _NOW.date() + timedelta(days=1),
            time(night_buy_start_hour),
            tzinfo=_NOW.tzinfo,
        )
        night_buy = ResolvedMarketWindow(
            start=start,
            end=start + timedelta(hours=5),
            price=200.0,
            source=MarketWindowSource.PLAN,
        )
    secondary = (
        _hour_window(0, secondary_hour, secondary_price)
        if secondary_hour is not None
        else None
    )
    overrides: dict[str, object] = {
        "evening_sell": RankedMarketWindow(
            primary=_hour_window(0, primary_hour, primary_price),
            secondary=secondary,
        ),
        "night_buy": night_buy,
    }
    if tomorrow_morning_price is not None:
        overrides["morning_sell_tomorrow"] = RankedMarketWindow(
            primary=_hour_window(1, 7, tomorrow_morning_price), secondary=None
        )
    return replace(default_market_windows(_NOW), **overrides)


def _setup_hass(
    config: dict[str, object],
    states: dict[str, str],
    windows: MarketWindows | None = None,
) -> MagicMock:
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.domain = DOMAIN
    entry.data = config
    entry.options = {}
    hass.config_entries.async_entries.return_value = [entry]
    hass.config_entries.async_get_entry.return_value = entry
    hass.states.get.side_effect = lambda entity_id: (
        _state(states[entity_id]) if entity_id in states else None
    )
    hass.services.async_call = AsyncMock()

    mock_opt_sensor = MagicMock()
    mock_opt_sensor.log_optimization = MagicMock()
    mock_hist_sensor = MagicMock()
    mock_hist_sensor.add_entry = MagicMock()

    hass.bus = MagicMock()
    hass.bus.async_fire = MagicMock()

    hass.data = {
        DOMAIN: {
            entry.entry_id: {
                "last_optimization_sensor": mock_opt_sensor,
                "optimization_history_sensor": mock_hist_sensor,
                "market_windows": StaticMarketWindowResolver(
                    windows if windows is not None else _windows()
                ),
            }
        }
    }
    return hass


def _base_config() -> dict[str, object]:
    return {
        CONF_BATTERY_SOC_SENSOR: "sensor.battery_soc",
        CONF_PROG5_SOC_ENTITY: "number.prog5_soc",
        CONF_PROG5_TIME_START_ENTITY: "time.prog5_start",
        CONF_MIN_ARBITRAGE_PRICE: 400.0,
        CONF_MAX_EXPORT_POWER: 12000,
        CONF_WORK_MODE_ENTITY: "select.work_mode",
        CONF_EXPORT_POWER_ENTITY: "number.export_power",
        CONF_PV_PRODUCTION_SENSOR: "sensor.pv_today",
        CONF_BATTERY_CAPACITY_AH: 37,
        CONF_BATTERY_VOLTAGE: 640,
        CONF_BATTERY_EFFICIENCY: 0.9,
        CONF_TEST_MODE: False,
    }


def _base_states() -> dict[str, str]:
    return {
        "sensor.battery_soc": "90",
        "number.prog5_soc": "50",
        "time.prog5_start": "15:00:00",
        "sensor.pv_today": "8",
    }


def _program_soc_layout() -> tuple[dict[str, object], dict[str, str]]:
    """Return the supported Program 3/4/5 afternoon layout."""
    config = _base_config()
    config.update(
        {
            CONF_PROG3_SOC_ENTITY: "number.prog3_soc",
            CONF_PROG3_TIME_START_ENTITY: "time.prog3_start",
            CONF_PROG4_SOC_ENTITY: "number.prog4_soc",
            CONF_PROG4_TIME_START_ENTITY: "time.prog4_start",
            CONF_PROG5_SOC_ENTITY: "number.prog5_soc",
            CONF_PROG5_TIME_START_ENTITY: "time.prog5_start",
        }
    )
    states = _base_states()
    states.update(
        {
            "number.prog3_soc": "43",
            "number.prog4_soc": "47",
            "number.prog5_soc": "51",
            "time.prog3_start": "06:00:00",
            "time.prog4_start": "13:00:00",
            "time.prog5_start": "15:00:00",
        }
    )
    return config, states


def _patch_common(monkeypatch: pytest.MonkeyPatch, outcomes: list) -> None:
    async def _capture_log(hass, entry, outcome, context, logger):
        outcomes.append(outcome)

    monkeypatch.setattr(
        f"{SELL_BASE}.log_decision_unified",
        _capture_log,
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.set_export_power",
        AsyncMock(),
    )

    class _StoreStub:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_save(self, _data: dict[str, object]) -> None:
            return None

        async def async_load(self) -> dict[str, object] | None:
            return None

    monkeypatch.setattr(
        f"{SELL_BASE}.Store",
        _StoreStub,
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 16, 0, 0),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.as_local",
        lambda _dt: _NOW,
    )
    monkeypatch.setattr(
        f"{EVENING}.build_hourly_usage_array",
        lambda config, get_state, daily_load_fallback=None: [0.0] * 24,
    )


class _CountingStoreStub:
    save_calls: list[dict[str, object]] = []
    load_data: dict[str, object] | None = None

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    async def async_save(self, data: dict[str, object]) -> None:
        self.__class__.save_calls.append(dict(data))

    async def async_load(self) -> dict[str, object] | None:
        return self.__class__.load_data


async def _run_window_pair(hass: MagicMock, *, first_primary: bool) -> None:
    """Run the first, then the second evening window of an A/B pair."""
    for is_primary, is_first in ((first_primary, True), (not first_primary, False)):
        await async_run_evening_sell(
            hass,
            entry_id="entry-1",
            margin=1.0,
            is_primary=is_primary,
            is_first=is_first,
        )


def _sell_request(surplus_kwh: float) -> SellRequest:
    return SellRequest(
        surplus_kwh=surplus_kwh,
        required_kwh=0.0,
        build_outcome_fn=lambda target, surplus, export: DecisionOutcome(
            scenario="Evening Peak Sell",
            action_type="sell",
            summary=f"Sell {surplus:.1f} kWh",
            details={
                "target_soc": target,
                "surplus_kwh": surplus,
                "export_power_w": export,
            },
        ),
        build_no_action_fn=lambda surplus: DecisionOutcome(
            scenario="Evening Peak Sell",
            action_type="no_action",
            summary="No evening peak sell action",
            reason="No sellable surplus remaining",
            details={"surplus_kwh": surplus},
        ),
    )


async def _run_evening_sell_with_daily_export(
    monkeypatch: pytest.MonkeyPatch,
    *,
    planned_surplus: float,
    production: str | None,
    remaining_forecast: str | None,
    exported_today: str | None,
    sell_hour_demand: float = 0.0,
) -> tuple[dict[str, object], list, dict[str, AsyncMock], MagicMock]:
    config = _base_config()
    config[CONF_PV_FORECAST_REMAINING] = "sensor.pv_remaining"
    if exported_today is not None:
        config[CONF_DAILY_GRID_EXPORT_SENSOR] = "sensor.exported_today"
    states = _base_states()
    if remaining_forecast is not None:
        states["sensor.pv_remaining"] = remaining_forecast
    if production is None:
        states.pop("sensor.pv_today", None)
    else:
        states["sensor.pv_today"] = production
    if exported_today is not None:
        states["sensor.exported_today"] = exported_today
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    if sell_hour_demand:
        monkeypatch.setattr(
            f"{EVENING}.build_hourly_usage_array",
            lambda config, get_state, daily_load_fallback=None: [
                sell_hour_demand if hour == 17 else 0.0 for hour in range(24)
            ],
        )
    setters = {
        name: AsyncMock()
        for name in (
            "set_work_mode",
            "set_program_soc",
            "set_export_power",
            "set_discharge_current",
        )
    }
    for name, setter in setters.items():
        monkeypatch.setattr(f"{SELL_BASE}.{name}", setter)

    async def _compute_base(self):
        return _sell_request(planned_surplus)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(0.0, {})),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *_args, **_kwargs: (0.0, 0.0)
    )
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)
    return config, outcomes, setters, hass


@pytest.mark.asyncio
async def test_evening_sell_caps_by_production_plus_remaining_forecast_minus_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outcomes, _, _ = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production="6",
        remaining_forecast="5",
        exported_today="3",
    )

    valid_meter_outcome = outcomes[-1]
    assert valid_meter_outcome.details["executable_export_ac_kwh"] == pytest.approx(8.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("production", "remaining_forecast", "expected_remaining_budget"),
    [
        (None, "5", 5.0),
        ("unknown", "5", 5.0),
        ("invalid", "5", 5.0),
        ("-1", "5", 5.0),
        ("NaN", "5", 5.0),
        ("inf", "5", 5.0),
        ("6", None, 6.0),
        ("6", "unknown", 6.0),
        ("6", "invalid", 6.0),
        ("6", "-1", 6.0),
        ("6", "NaN", 6.0),
        ("6", "inf", 6.0),
    ],
)
async def test_evening_sell_missing_pv_budget_terms_count_as_zero(
    monkeypatch: pytest.MonkeyPatch,
    production: str | None,
    remaining_forecast: str | None,
    expected_remaining_budget: float,
) -> None:
    _, outcomes, _, _ = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production=production,
        remaining_forecast=remaining_forecast,
        exported_today="0",
    )

    invalid_pv_term_outcome = outcomes[-1]
    assert invalid_pv_term_outcome.details["executable_export_ac_kwh"] == pytest.approx(
        expected_remaining_budget
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exported_today",
    [None, "unknown", "unavailable", "invalid", "-1", "NaN", "inf"],
)
async def test_evening_sell_unusable_daily_export_keeps_legacy_pv_clamp(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exported_today: str | None,
) -> None:
    logging.getLogger("unrelated").warning("noise")
    _, outcomes, _, _ = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production="6",
        remaining_forecast="5",
        exported_today=exported_today,
    )

    unusable_meter_outcome = outcomes[-1]
    assert unusable_meter_outcome.details["executable_export_ac_kwh"] == pytest.approx(
        6.0
    )  # legacy actual-production clamp
    if exported_today is None:
        assert not [
            record
            for record in caplog.records
            if record.name == SELL_BASE and record.levelname == "WARNING"
        ]
    else:
        warnings = [
            record
            for record in caplog.records
            if record.name == SELL_BASE and record.levelname == "WARNING"
        ]
        assert len(warnings) == 1
        assert "sensor.exported_today" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_evening_sell_stored_none_meter_is_unconfigured_without_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = _base_config()
    config[CONF_DAILY_GRID_EXPORT_SENSOR] = None
    config[CONF_PV_FORECAST_REMAINING] = "sensor.pv_remaining"
    states = {**_base_states(), "sensor.pv_remaining": "5"}
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _compute_base(self):
        return _sell_request(10.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(0.0, {})),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *_args, **_kwargs: (0.0, 0.0)
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(8.0)
    assert not [
        record
        for record in caplog.records
        if record.name == SELL_BASE and record.levelname == "WARNING"
    ]


@pytest.mark.asyncio
async def test_evening_sell_zero_daily_export_budget_writes_no_inverter_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outcomes, setters, _ = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production="6",
        remaining_forecast="5",
        exported_today="11",
        sell_hour_demand=1.0,
    )

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == (
        "Daily Export Budget exhausted: 11.000 kWh of PV energy today, "
        "11.000 kWh already exported"
    )
    assert outcomes[-1].details["daily_export_cap_applied"] is True
    assert outcomes[-1].details["daily_pv_remaining_budget_kwh"] == 0.0
    assert setters["set_work_mode"].await_count == 0
    assert setters["set_program_soc"].await_count == 0
    assert setters["set_export_power"].await_count == 0
    assert setters["set_discharge_current"].await_count == 0


@pytest.mark.asyncio
async def test_sell_reloads_daily_export_value_each_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outcomes, _, hass = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production="6",
        remaining_forecast="5",
        exported_today="3",
    )
    first_run = outcomes[-1]
    updated_states = {
        **_base_states(),
        "sensor.pv_today": "6",
        "sensor.pv_remaining": "5",
        "sensor.exported_today": "7",
    }
    hass.states.get.side_effect = lambda entity_id: (
        _state(updated_states[entity_id]) if entity_id in updated_states else None
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    second_run = outcomes[-1]
    assert first_run.details["executable_export_ac_kwh"] == pytest.approx(8.0)
    assert second_run.details["executable_export_ac_kwh"] == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_evening_sell_ab_windows_apply_the_daily_export_budget_with_a_fresh_meter_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config.update(
        {
            CONF_MAX_EXPORT_POWER: 9000,
            CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.exported_today",
            CONF_PV_FORECAST_REMAINING: "sensor.pv_remaining",
        }
    )
    states = {
        **_base_states(),
        "sensor.pv_today": "6",
        "sensor.pv_remaining": "5",
        "sensor.exported_today": "3",
    }
    hass = _setup_hass(
        config,
        states,
        windows=_windows(
            primary_hour=18,
            secondary_hour=19,
            secondary_price=600.0,
            tomorrow_morning_price=500.0,
        ),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    setters = {
        name: AsyncMock()
        for name in (
            "set_work_mode",
            "set_program_soc",
            "set_export_power",
            "set_discharge_current",
        )
    }
    for name, setter in setters.items():
        monkeypatch.setattr(f"{SELL_BASE}.{name}", setter)

    async def _compute_base(self):
        return _sell_request(12.0 if self._is_primary else 3.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(0.0, {})),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *_args, **_kwargs: (0.0, 0.0)
    )

    await async_run_evening_sell(
        hass, entry_id="entry-1", margin=1.0, is_primary=True, is_first=True
    )
    states["sensor.exported_today"] = "11"
    await async_run_evening_sell(
        hass, entry_id="entry-1", margin=1.0, is_primary=False, is_first=False
    )

    first, second = outcomes[-2:]
    assert first.details["executable_export_ac_kwh"] == 8.0
    assert first.details["daily_export_cap_reduced"] is True
    assert second.action_type == "no_action"
    assert second.reason == (
        "Daily Export Budget exhausted: 11.000 kWh of PV energy today, "
        "11.000 kWh already exported"
    )
    assert second.details["daily_pv_remaining_budget_kwh"] == 0.0
    assert setters["set_work_mode"].await_count == 1
    assert setters["set_program_soc"].await_count == 1
    assert setters["set_export_power"].await_count == 1
    assert setters["set_discharge_current"].await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "production",
        "remaining_forecast",
        "exported_today",
        "expected_exported",
        "expected_budget",
    ),
    [
        ("1.1", "2.2", "0", 0.0, 3.3),
        ("1.1", "2.2", "0.30000000000000004", 0.3, 3.0),
    ],
)
async def test_evening_sell_rounds_daily_export_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    production: str,
    remaining_forecast: str,
    exported_today: str,
    expected_exported: float,
    expected_budget: float,
) -> None:
    _, outcomes, _, _ = await _run_evening_sell_with_daily_export(
        monkeypatch,
        planned_surplus=10.0,
        production=production,
        remaining_forecast=remaining_forecast,
        exported_today=exported_today,
    )

    assert outcomes[-1].details["daily_pv_generation_kwh"] == 3.3
    assert outcomes[-1].details["daily_grid_exported_today_kwh"] == expected_exported
    assert outcomes[-1].details["daily_pv_remaining_budget_kwh"] == expected_budget


@pytest.mark.asyncio
async def test_evening_sell_unconfigured_pv_terms_do_not_read_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config.pop(CONF_PV_PRODUCTION_SENSOR)
    config.pop(CONF_DAILY_GRID_EXPORT_SENSOR, None)
    config.pop(CONF_PV_FORECAST_REMAINING, None)
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    read_entities: list[str | None] = []

    def _spy(hass, entity_id):
        read_entities.append(entity_id)
        return get_float_state_info(hass, entity_id)

    monkeypatch.setattr(f"{EVENING}.get_float_state_info", _spy)

    async def _compute_base(self):
        return _sell_request(1.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(0.0, {})),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *_args, **_kwargs: (0.0, 0.0)
    )
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert None not in read_entities


@pytest.mark.asyncio
async def test_evening_sell_high_sell_action_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy",
        lambda reserve, required, pv: 5.0,
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "high_sell"
    assert outcomes[-1].details["buy_reference_source"] == "plan"


@pytest.mark.asyncio
async def test_evening_sell_uses_next_day_qualifying_buy_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(night_buy_start_hour=4))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    local_now = datetime(2026, 2, 24, 17, tzinfo=UTC)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: local_now)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    bounds: dict[str, object] = {}

    def _find(_prices, _entity_id, **kwargs):
        bounds["start"] = kwargs["start_local"]
        bounds["end"] = kwargs["end_local"]
        bounds["kwargs"] = set(kwargs)
        return ArbitrageBuyHourResult(
            datetime(2026, 2, 25, 1, tzinfo=UTC),
            200.0,
            500.0,
            "enabled",
        )

    monkeypatch.setattr(f"{EVENING}.find_first_arbitrage_buy_hour", _find)
    forecast_windows: list[tuple[int, int]] = []

    async def _hp(_hass, _config, *, start_hour, end_hour):
        forecast_windows.append((start_hour, end_hour))
        return 1.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy", lambda *args, **kwargs: 5.0
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    # The high tariff is active by default, so the search starts with the low tariff.
    assert bounds["start"] == datetime(2026, 2, 24, 22, tzinfo=_NOW.tzinfo)
    assert bounds["end"].date() == datetime(2026, 2, 25).date()
    assert bounds["end"].hour == 4
    assert "max_buy_price" not in bounds["kwargs"]
    assert forecast_windows == [(18, 1), (17, 18)]
    assert outcomes[-1].details["sell_horizon_mode"] == "arbitrage"
    assert outcomes[-1].details["arbitrage_hour"] == 1
    assert outcomes[-1].details["buy_window_reference_price"] == 200.0
    assert outcomes[-1].details["buy_window_reference_source"] == "plan"
    assert outcomes[-1].details["buy_window_price_limit"] == 240.0
    assert outcomes[-1].history_windows == [["sr", 18, "next_h", 1, "arb_b", True]]


@pytest.mark.asyncio
async def test_evening_sell_without_qualifying_buy_hour_keeps_reserve_to_night_buy_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Above the Night Buy price limit the reserve ends at the Morning Charge start."""
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states(), windows=_windows(night_buy_start_hour=1))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    monkeypatch.setattr(
        f"{EVENING}.find_first_arbitrage_buy_hour",
        lambda *args, **kwargs: ArbitrageBuyHourResult(
            None, None, None, "margin_not_reached"
        ),
    )
    forecast_windows: list[tuple[int, int]] = []

    async def _hp(_hass, _config, *, start_hour, end_hour):
        forecast_windows.append((start_hour, end_hour))
        return 1.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy", lambda *args, **kwargs: 5.0
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "high_sell"
    assert forecast_windows == [(18, 1), (17, 18)]
    assert outcomes[-1].details["sell_horizon_mode"] == "night_buy_window"
    assert outcomes[-1].details["arbitrage_reason"] == "margin_not_reached"
    assert outcomes[-1].details["buy_window_price_limit"] == 240.0
    assert outcomes[-1].history_windows == [["sr", 18, "next_h", 1, "nb_s", True]]


@pytest.mark.asyncio
async def test_evening_sell_in_active_low_tariff_searches_from_the_sell_window_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the low tariff active the next hour can qualify, leaving no reserve."""
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    windows = replace(
        _windows(night_buy_start_hour=1),
        low_tariff=LowTariff(
            active=True,
            start=_NOW + timedelta(days=2),
            source=MarketWindowSource.CONFIG_ENTITY,
        ),
    )
    hass = _setup_hass(config, _base_states(), windows=windows)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    bounds: dict[str, object] = {}

    def _find(_prices, _entity_id, **kwargs):
        bounds["start"] = kwargs["start_local"]
        return ArbitrageBuyHourResult(kwargs["start_local"], 200.0, 500.0, "enabled")

    monkeypatch.setattr(f"{EVENING}.find_first_arbitrage_buy_hour", _find)
    forecast_windows: list[tuple[int, int]] = []

    async def _hp(_hass, _config, *, start_hour, end_hour):
        forecast_windows.append((start_hour, end_hour))
        return 1.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    surplus_inputs: dict[str, float] = {}

    def _surplus(reserve, required, pv):
        surplus_inputs.update(reserve=reserve, required=required, pv=pv)
        return 5.0

    monkeypatch.setattr(f"{EVENING}.calculate_surplus_energy", _surplus)

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert bounds["start"] == datetime(2026, 2, 24, 18, tzinfo=_NOW.tzinfo)
    assert outcomes[-1].action_type == "high_sell"
    assert outcomes[-1].details["sell_horizon_mode"] == "arbitrage"
    # Only the sell hour itself is forecast: the reserve window is empty.
    assert forecast_windows == [(17, 18)]
    assert surplus_inputs == {"reserve": 10.0, "required": 0.0, "pv": 0.0}


def _patch_no_pv_sufficiency(
    monkeypatch: pytest.MonkeyPatch, forecast_windows: list[tuple[int, int]]
) -> None:
    """Patch a surplus-sell run whose next day never reaches PV sufficiency."""

    async def _hp(_hass, _config, *, start_hour, end_hour):
        forecast_windows.append((start_hour, end_hour))
        return 1.0, {}

    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    monkeypatch.setattr(
        f"{EVENING}.find_first_arbitrage_buy_hour",
        MagicMock(side_effect=AssertionError("no arbitrage search expected")),
    )
    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 12.0
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 1.0, 13, False),
    )


def _day_buy_tomorrow(price: float) -> ResolvedMarketWindow:
    start = datetime.combine(
        _NOW.date() + timedelta(days=1), time(14), tzinfo=_NOW.tzinfo
    )
    return ResolvedMarketWindow(
        start=start,
        end=start + timedelta(hours=2),
        price=price,
        source=MarketWindowSource.PLAN,
    )


@pytest.mark.asyncio
async def test_evening_sell_below_night_buy_limit_without_day_buy_price_does_not_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the Night Buy nor the Day Buy price is known: both gates fail closed."""
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(
        config, _base_states(), windows=_windows(night_buy=_default_night_buy())
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_no_pv_sufficiency(monkeypatch, [])

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    assert "Day Buy Window price limit" in (outcomes[-1].reason or "")
    assert outcomes[-1].details["sell_horizon_mode"] == "normal"
    assert outcomes[-1].details["buy_window_reference_price"] is None
    assert outcomes[-1].details["buy_window_reference_source"] == "default"
    assert outcomes[-1].details["buy_window_price_limit"] is None
    assert outcomes[-1].details["day_buy_price_limit"] is None


@pytest.mark.asyncio
async def test_evening_sell_below_night_buy_limit_keeps_reserve_to_day_buy_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without PV sufficiency the reserve runs to a cheap enough Day Buy Window."""
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    windows = replace(
        _windows(primary_price=230.0), day_buy_next=_day_buy_tomorrow(150.0)
    )
    hass = _setup_hass(config, _base_states(), windows=windows)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    forecast_windows: list[tuple[int, int]] = []
    _patch_no_pv_sufficiency(monkeypatch, forecast_windows)

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell"
    assert forecast_windows[0] == (0, 14)
    assert outcomes[-1].details["day_buy_price_limit"] == 180.0
    assert outcomes[-1].history_windows == [["sr", 18, "next_h", 14, "db_s", True]]


@pytest.mark.asyncio
async def test_evening_sell_below_night_and_day_buy_limits_does_not_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    windows = replace(
        _windows(primary_price=230.0), day_buy_next=_day_buy_tomorrow(200.0)
    )
    hass = _setup_hass(config, _base_states(), windows=windows)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_no_pv_sufficiency(monkeypatch, [])

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].details["day_buy_reference_price"] == 200.0
    assert outcomes[-1].details["day_buy_price_limit"] == 240.0


@pytest.mark.asyncio
async def test_evening_sell_high_sell_no_surplus_no_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 2.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy",
        lambda reserve, required, pv: 0.0,
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert "No surplus energy available" in (outcomes[-1].reason or "")


@pytest.mark.asyncio
async def test_evening_sell_falls_back_to_surplus_sell_when_buy_reference_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(night_buy=_default_night_buy()))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 12.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 1.0, 13, False),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert outcomes[-1].details["arbitrage_reason"] == "missing_buy_reference_price"
    assert outcomes[-1].details["buy_reference_source"] == "default"


@pytest.mark.asyncio
async def test_evening_sell_surplus_sell_no_sufficiency_uses_full_tariff_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(primary_price=350.0))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 12.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 1.0, 13, False),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"


@pytest.mark.asyncio
async def test_evening_sell_skips_when_tomorrow_morning_price_is_higher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    states = _base_states()
    hass = _setup_hass(
        config,
        states,
        windows=_windows(primary_price=700.0, tomorrow_morning_price=750.0),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    set_work_mode_mock = AsyncMock()
    set_program_soc_mock = AsyncMock()
    set_export_power_mock = AsyncMock()
    monkeypatch.setattr(
        f"{SELL_BASE}.set_work_mode",
        set_work_mode_mock,
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.set_program_soc",
        set_program_soc_mock,
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.set_export_power",
        set_export_power_mock,
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert "not higher than tomorrow morning" in (outcomes[-1].reason or "").lower()
    assert outcomes[-1].details["window_source"] == "prices"
    set_work_mode_mock.assert_not_awaited()
    set_program_soc_mock.assert_not_awaited()
    set_export_power_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_sell_surplus_sell_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(primary_price=350.0))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(hass, config, start_hour, end_hour):
        if start_hour == 0:
            return 1.0, {}
        return 1.0, {}

    def _pv(hass, config, start_hour, end_hour, **kwargs):
        if start_hour == 0:
            return 3.0, {}
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        _pv,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 12.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 2.0, 5, True),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert outcomes[-1].details["sufficiency_hour"] == 5


@pytest.mark.asyncio
async def test_evening_sell_no_action_when_battery_energy_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An evening sell whose floored raw target is below the floor exports nothing."""
    config = _base_config()
    config[CONF_MIN_SOC] = 18
    states = _base_states()
    states["sensor.battery_soc"] = "19"
    hass = _setup_hass(config, states, windows=_windows(primary_price=350.0))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()
    set_discharge_current = AsyncMock()
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(f"{SELL_BASE}.set_export_power", set_export_power)
    monkeypatch.setattr(f"{SELL_BASE}.set_discharge_current", set_discharge_current)

    async def _hp(*args, **kwargs):
        return 0.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (0.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    # 2.0 kWh sellable surplus above the 19% SOC needs 2.222 kWh from the
    # battery, which floors the raw target to 9.0, below the 18.0 floor.
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 2.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (1.0, 0.5, 0.5, 5, True),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == "insufficient battery energy above minimum SOC"
    assert outcomes[-1].details["safety_soc_floor"] == 18.0
    assert outcomes[-1].details["floored_raw_target_soc"] == 9.0
    assert outcomes[-1].details["required_battery_energy_dc_kwh"] == pytest.approx(
        2.222
    )
    # Infeasible sell: no inverter write of any regulator kind, no restore payload.
    assert set_work_mode.await_count == 0
    assert set_program_soc.await_count == 0
    assert set_export_power.await_count == 0
    assert set_discharge_current.await_count == 0
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_evening_sell_surplus_sell_no_surplus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(primary_price=350.0))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (1.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 5.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 2.0, 8, True),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert "No surplus energy" in (outcomes[-1].reason or "")


@pytest.mark.asyncio
async def test_evening_sell_surplus_no_action_required_uses_sufficiency_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states, windows=_windows(primary_price=350.0))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{EVENING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window",
        lambda *args, **kwargs: (0.0, {}),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve",
        lambda *args, **kwargs: 5.0,
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_sufficiency_window",
        lambda **kwargs: (9.0, 8.0, 2.0, 8, True),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].details["required_kwh"] == 9.0


@pytest.mark.asyncio
async def test_evening_sell_max_discharge_power_clamp(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DC power limit caps sellable AC at max(0, P_dc * eta * duration - window_demand)."""
    # eta = 0.9, duration = 1.0h, window demand forced to 0 (heat pump forecast 0).
    config = _base_config()
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 0.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy", lambda reserve, required, pv: 7.0
    )

    # P_dc = 3.0 kW => max_sell = 3.0 * 0.9 * 1.0 - 0 = 2.7 kWh (surplus 7.0 clamped)
    config[CONF_MAX_DISCHARGE_POWER] = 3.0
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)
    assert outcomes
    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(2.7)

    # P_dc = 10.0 kW => max_sell = 9.0 kWh; surplus 7.0 is below the cap
    config[CONF_MAX_DISCHARGE_POWER] = 10.0
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)
    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(7.0)

    # No key => no DC cap
    del config[CONF_MAX_DISCHARGE_POWER]
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)
    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(7.0)

    # P_dc = 0 => no cap (0 means off)
    config[CONF_MAX_DISCHARGE_POWER] = 0.0
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)
    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(7.0)


@pytest.mark.asyncio
async def test_evening_sell_dc_limit_insufficient_no_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Window AC demand at or above the DC energy cap yields no_action."""
    # eta = 0.9, duration = 1.0h. P_dc = 1.0 kW => DC energy = 0.9 kWh.
    # Heat pump window demand = 2.0 kWh (>= 0.9) => no sellable energy.
    config = _base_config()
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 2.0, {}

    monkeypatch.setattr(f"{EVENING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{EVENING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{EVENING}.calculate_surplus_energy", lambda reserve, required, pv: 7.0
    )

    config[CONF_MAX_DISCHARGE_POWER] = 1.0
    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"


@pytest.mark.asyncio
async def test_evening_sell_a_first_splits_primary_then_secondary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_MAX_EXPORT_POWER] = 9000
    states = _base_states()
    states["sensor.pv_today"] = "20"
    hass = _setup_hass(
        config,
        states,
        windows=_windows(
            primary_hour=18,
            secondary_hour=19,
            secondary_price=600.0,
            tomorrow_morning_price=500.0,
        ),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _compute_base(self):
        return _sell_request(12.0 if self._is_primary else 3.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    _CountingStoreStub.save_calls = []
    _CountingStoreStub.load_data = None
    monkeypatch.setattr(f"{SELL_BASE}.Store", _CountingStoreStub)

    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=True,
        is_first=True,
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 18, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )
    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=False,
        is_first=False,
    )

    assert [outcome.details["surplus_kwh"] for outcome in outcomes[-2:]] == [9.0, 3.0]
    assert len(_CountingStoreStub.save_calls) == 2
    assert _CountingStoreStub.save_calls[0]["prog_soc_value"] == 50.0
    assert _CountingStoreStub.save_calls[1]["prog_soc_value"] == 50.0


@pytest.mark.asyncio
async def test_evening_sell_b_first_sells_only_overflow_before_primary_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_MAX_EXPORT_POWER] = 9000
    states = _base_states()
    states["sensor.pv_today"] = "20"
    hass = _setup_hass(
        config,
        states,
        windows=_windows(
            primary_hour=19,
            secondary_hour=18,
            secondary_price=600.0,
            tomorrow_morning_price=500.0,
        ),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _compute_base(self):
        if not self._is_primary and self._is_first:
            return _sell_request(12.0)
        return _sell_request(9.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    _CountingStoreStub.save_calls = []
    _CountingStoreStub.load_data = None
    monkeypatch.setattr(f"{SELL_BASE}.Store", _CountingStoreStub)

    await _run_window_pair(hass, first_primary=False)

    assert [outcome.details["surplus_kwh"] for outcome in outcomes[-2:]] == [3.0, 9.0]
    assert len(_CountingStoreStub.save_calls) == 2
    assert _CountingStoreStub.save_calls[0]["prog_soc_value"] == 50.0
    assert _CountingStoreStub.save_calls[1]["prog_soc_value"] == 50.0


@pytest.mark.asyncio
async def test_evening_sell_second_window_early_exit_restores_active_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_MAX_EXPORT_POWER] = 9000
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    states = _base_states()
    hass = _setup_hass(
        config,
        states,
        windows=_windows(
            primary_hour=18,
            secondary_hour=19,
            secondary_price=400.0,
            tomorrow_morning_price=500.0,
        ),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _compute_base(self):
        return _sell_request(8.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )

    restore_mock = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore_mock)

    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=True,
        is_first=True,
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 18, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )
    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=False,
        is_first=False,
    )

    assert restore_mock.await_count == 1
    assert outcomes[-1].action_type == "sell_restore"
    assert outcomes[-1].details["window_source"] == "prices"


@pytest.mark.asyncio
async def test_evening_sell_second_window_zero_surplus_restores_active_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_MAX_EXPORT_POWER] = 9000
    states = _base_states()
    hass = _setup_hass(
        config,
        states,
        windows=_windows(
            primary_hour=18,
            secondary_hour=19,
            secondary_price=600.0,
            tomorrow_morning_price=500.0,
        ),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _compute_base(self):
        if self._is_primary:
            return _sell_request(8.0)
        return DecisionOutcome(
            scenario="Evening Peak Sell",
            action_type="no_action",
            summary="No evening peak sell action",
            reason="No surplus energy available for selling",
            details={},
        )

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )

    restore_mock = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore_mock)

    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=True,
        is_first=True,
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 18, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )
    await async_run_evening_sell(
        hass,
        entry_id="entry-1",
        margin=1.0,
        is_primary=False,
        is_first=False,
    )

    assert restore_mock.await_count == 1
    assert outcomes[-1].action_type == "sell_restore"
    assert outcomes[-1].details["window_source"] == "prices"


@pytest.mark.asyncio
async def test_evening_sell_reads_one_snapshot_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run asks the resolver once, however many windows it reads."""
    hass = _setup_hass(_base_config(), _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    resolver = MagicMock(wraps=StaticMarketWindowResolver(_windows()))

    async def _compute_base(self):
        return _sell_request(2.0)

    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation", _compute_base
    )
    strategy = EveningSellStrategy(
        hass, entry_id="entry-1", margin=1.0, resolver=resolver
    )

    await strategy.run()

    assert resolver.windows.call_count == 1
    assert strategy.windows == _windows()


def _activate_running_from_grid(hass: MagicMock) -> None:
    hass.data[DOMAIN]["entry-1"]["charge_completion_plans"] = {
        "morning": {
            "running_from_grid": True,
            "window_start": (_NOW - timedelta(hours=1)).isoformat(),
            "complete_at": (_NOW + timedelta(hours=4)).isoformat(),
        }
    }


def _future_buy_prices(prices_by_hour: dict[int, float]) -> list[dict[str, object]]:
    return [
        {
            "time": datetime.combine(
                _NOW.date(), time(hour), tzinfo=_NOW.tzinfo
            ).isoformat(),
            "price": price,
        }
        for hour, price in prices_by_hour.items()
    ]


@pytest.mark.asyncio
async def test_evening_sell_does_not_sell_from_default_reference_when_no_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback = ResolvedMarketWindow(
        start=_NOW.replace(hour=17),
        end=_NOW.replace(hour=18),
        price=700.0,
        source=MarketWindowSource.DEFAULT,
        reason=default_market_windows(_NOW).evening_sell.primary.reason,
    )
    windows = replace(
        default_market_windows(_NOW),
        evening_sell=RankedMarketWindow(primary=fallback, secondary=None),
    )
    hass = _setup_hass(_base_config(), _base_states(), windows=windows)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    writes = [AsyncMock() for _ in range(3)]
    for name, mock in zip(
        ("set_work_mode", "set_program_soc", "set_export_power"), writes, strict=True
    ):
        monkeypatch.setattr(f"{SELL_BASE}.{name}", mock)

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    for mock in writes:
        mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_running_from_grid_gate_uses_buy_prices_after_selected_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states())
    _activate_running_from_grid(hass)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    payload = _future_buy_prices(
        {17: 100.0, 18: 100.0, 19: 200.0, 20: 100.0, 21: 100.0}
    )
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: payload
    )
    bounds: dict[str, datetime] = {}
    original_average = __import__(
        "custom_components.energy_optimizer.calculations.price_windows",
        fromlist=["average_buy_price_between"],
    ).average_buy_price_between

    def average(prices, *, start_local, end_local):
        bounds.update(start=start_local, end=end_local)
        return original_average(prices, start_local=start_local, end_local=end_local)

    monkeypatch.setattr(f"{EVENING}.average_buy_price_between", average, raising=False)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert bounds == {
        "start": datetime(2026, 2, 24, 18, tzinfo=_NOW.tzinfo),
        "end": datetime(2026, 2, 24, 22, tzinfo=_NOW.tzinfo),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sell_price", "should_sell"),
    [(120.0, False), (119.0, False), (121.0, True)],
)
async def test_running_from_grid_gate_requires_sell_price_above_120_percent(
    monkeypatch: pytest.MonkeyPatch, sell_price: float, should_sell: bool
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(
        config, _base_states(), windows=_windows(primary_price=sell_price)
    )
    _activate_running_from_grid(hass)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload",
        lambda *args, **kwargs: _future_buy_prices(dict.fromkeys(range(18, 22), 100.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert (outcomes[-1].action_type == "sell") is should_sell


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [[], _future_buy_prices({18: 100.0, 19: 100.0, 21: 100.0})]
)
async def test_running_from_grid_gate_fails_closed_for_missing_or_incomplete_hours(
    monkeypatch: pytest.MonkeyPatch, payload: list[dict[str, object]]
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states())
    _activate_running_from_grid(hass)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload", lambda *args, **kwargs: payload
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "average",
    [float("nan"), float("inf"), float("-inf")],
    ids=["nan", "positive_infinity", "negative_infinity"],
)
async def test_running_from_grid_gate_fails_closed_for_non_finite_future_average(
    monkeypatch: pytest.MonkeyPatch, average: float
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states())
    _activate_running_from_grid(hass)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: _NOW)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload",
        lambda *args, **kwargs: _future_buy_prices(dict.fromkeys(range(18, 22), 100.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.average_buy_price_between", lambda *args, **kwargs: average
    )
    inverter_writes = [AsyncMock() for _ in range(3)]
    for name, write in zip(
        ("set_work_mode", "set_program_soc", "set_export_power"),
        inverter_writes,
        strict=True,
    ):
        monkeypatch.setattr(f"{SELL_BASE}.{name}", write)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    for write in inverter_writes:
        write.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_mid_session_running_from_grid_rejection_preserves_active_sell_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states(), windows=_windows(primary_price=100.0))
    monkeypatch.setattr(f"{EVENING}.is_running_from_grid_active", lambda *_: True)
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 16, 30, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda _dt: _NOW.replace(hour=17, minute=30)
    )
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload",
        lambda *args, **kwargs: _future_buy_prices(dict.fromkeys(range(18, 22), 100.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.average_buy_price_between", lambda *args, **kwargs: 150.0
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_sell_without_running_from_grid_keeps_existing_price_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = _setup_hass(_base_config(), _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell"


@pytest.mark.asyncio
async def test_manual_evening_sell_outside_selected_clock_time_uses_selected_window_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states())
    _activate_running_from_grid(hass)
    plan = hass.data[DOMAIN]["entry-1"]["charge_completion_plans"]["morning"]
    plan["window_start"] = _NOW.replace(hour=0).isoformat()
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    outside_window_now = _NOW.replace(hour=9)
    monkeypatch.setattr(f"{EVENING}.dt_util.as_local", lambda _dt: outside_window_now)
    selected_bounds: dict[str, datetime] = {}
    original_average = __import__(
        "custom_components.energy_optimizer.calculations.price_windows",
        fromlist=["average_buy_price_between"],
    ).average_buy_price_between

    def average(prices, *, start_local, end_local):
        selected_bounds.update(start=start_local, end=end_local)
        return original_average(prices, start_local=start_local, end_local=end_local)

    monkeypatch.setattr(f"{EVENING}.average_buy_price_between", average)
    monkeypatch.setattr(
        f"{EVENING}.get_buy_price_payload",
        lambda *args, **kwargs: _future_buy_prices(dict.fromkeys(range(18, 22), 100.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell"
    assert selected_bounds["start"] == datetime(2026, 2, 24, 18, tzinfo=_NOW.tzinfo)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hour", "expected_entity", "expected_baseline"),
    [
        (12, "number.prog3_soc", 43.0),
        (13, "number.prog4_soc", 47.0),
        (15, "number.prog5_soc", 51.0),
    ],
)
async def test_evening_sell_uses_program_active_at_selected_window_start(
    monkeypatch: pytest.MonkeyPatch,
    hour: int,
    expected_entity: str,
    expected_baseline: float,
) -> None:
    config, states = _program_soc_layout()
    hass = _setup_hass(config, states, windows=_windows(primary_hour=hour))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    set_program_soc = AsyncMock()
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._get_sell_window_consumption_kwh",
        AsyncMock(return_value=0.0),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell"
    assert set_program_soc.await_args.args[1] == expected_entity
    restore = hass.data[DOMAIN]["entry-1"]["sell_restore"]
    assert restore["prog_soc_entity"] == expected_entity
    assert restore["prog_soc_value"] == expected_baseline


@pytest.mark.asyncio
async def test_manual_evening_sell_uses_selected_window_program_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, states = _program_soc_layout()
    hass = _setup_hass(config, states, windows=_windows(primary_hour=12))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    set_program_soc = AsyncMock()
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: _NOW.replace(hour=9).astimezone(UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local",
        lambda _now: _NOW.replace(hour=9),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(1.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._get_sell_window_consumption_kwh",
        AsyncMock(return_value=0.0),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell"
    assert set_program_soc.await_args.args[1] == "number.prog3_soc"
    restore = hass.data[DOMAIN]["entry-1"]["sell_restore"]
    assert restore["prog_soc_entity"] == "number.prog3_soc"
    assert restore["prog_soc_value"] == 43.0


def _activate_evening_sell_until(hass: MagicMock, *, sell_window_end: datetime) -> None:
    hass.data[DOMAIN]["entry-1"]["sell_restore"] = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "sell_window_end": sell_window_end.isoformat(),
        "restore_at": (sell_window_end + timedelta(hours=1, seconds=1)).isoformat(),
    }


@pytest.mark.asyncio
async def test_rejected_adjacent_primary_window_restores_expired_sell_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(
        config,
        _base_states(),
        windows=_windows(primary_hour=18, tomorrow_morning_price=750.0),
    )
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 17, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell_restore"
    restore.assert_awaited_once_with(
        hass,
        hass.config_entries.async_get_entry.return_value,
        "evening",
        expected_sell_window_end=_NOW.replace(hour=18),
    )


@pytest.mark.asyncio
async def test_no_surplus_in_adjacent_primary_window_restores_expired_sell_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = _setup_hass(
        _base_config(), _base_states(), windows=_windows(primary_hour=18)
    )
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 17, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(0.0).build_no_action_fn(0.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell_restore"
    restore.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_mid_session_no_action_preserves_active_sell_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = _setup_hass(
        _base_config(), _base_states(), windows=_windows(primary_hour=18)
    )
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 16, 30, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(0.0).build_no_action_fn(0.0)),
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_active_sell_restores_when_soc_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = _base_states()
    states.pop("sensor.battery_soc")
    hass = _setup_hass(_base_config(), states, windows=_windows(primary_hour=18))
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 17, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    restore.assert_awaited_once()
    assert outcomes[-1].action_type == "sell_restore"


@pytest.mark.asyncio
async def test_expired_active_sell_restores_when_daily_export_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_DAILY_GRID_EXPORT_SENSOR] = "sensor.exported_today"
    states = _base_states()
    states["sensor.exported_today"] = "10"
    hass = _setup_hass(config, states, windows=_windows(primary_hour=18))
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    set_work_mode = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(
            return_value=replace(
                _sell_request(2.0),
                daily_pv_generation_kwh=8.0,
                sell_window_consumption_kwh=0.0,
            )
        ),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._get_sell_window_consumption_kwh",
        AsyncMock(return_value=0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 17, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell_restore"
    restore.assert_awaited_once()
    set_work_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_active_sell_restores_when_safety_soc_floor_prevents_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = _base_states()
    states["sensor.battery_soc"] = "15"
    hass = _setup_hass(_base_config(), states, windows=_windows(primary_hour=18))
    _activate_evening_sell_until(hass, sell_window_end=_NOW.replace(hour=18))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    restore = AsyncMock()
    set_work_mode = AsyncMock()
    monkeypatch.setattr(f"{EVENING}.async_handle_sell_restore", restore)
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._compute_base_evaluation",
        AsyncMock(return_value=_sell_request(3.0)),
    )
    monkeypatch.setattr(
        f"{EVENING}.EveningSellStrategy._get_sell_window_consumption_kwh",
        AsyncMock(return_value=0.0),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 17, tzinfo=UTC),
    )
    monkeypatch.setattr(
        f"{EVENING}.dt_util.as_local", lambda value: value.astimezone(_NOW.tzinfo)
    )

    await async_run_evening_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "sell_restore"
    restore.assert_awaited_once()
    set_work_mode.assert_not_awaited()

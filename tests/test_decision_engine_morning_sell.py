"""Tests for morning sell decision engine logic."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.energy_optimizer.calculations.price_windows import (
    ArbitrageBuyHourResult,
)
from custom_components.energy_optimizer.const import (
    CONF_BATTERY_CAPACITY_AH,
    CONF_BATTERY_EFFICIENCY,
    CONF_BATTERY_SOC_SENSOR,
    CONF_BATTERY_VOLTAGE,
    CONF_BATTERY_VOLTAGE_SENSOR,
    CONF_BUY_PRICE_SENSOR,
    CONF_DAILY_GRID_EXPORT_SENSOR,
    CONF_DISCHARGE_CURRENT_ENTITY,
    CONF_EXPORT_POWER_ENTITY,
    CONF_MIN_ARBITRAGE_PRICE,
    CONF_MIN_SOC,
    CONF_MIN_SOC_PV,
    CONF_MORNING_SELL_PV_COVERAGE_MARGIN,
    CONF_PROG3_SOC_ENTITY,
    CONF_PV_FORECAST_TODAY,
    CONF_PV_PRODUCTION_SENSOR,
    CONF_TEST_MODE,
    CONF_WORK_MODE_ENTITY,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine.morning_sell import (
    MorningSellStrategy,
    async_run_morning_sell,
)
from custom_components.energy_optimizer.helpers import get_float_state_info
from custom_components.energy_optimizer.market_windows import (
    MarketWindowSource,
    RankedMarketWindow,
    ResolvedHour,
    StaticMarketWindowResolver,
    default_market_windows,
)
from custom_components.energy_optimizer.utils.pv_forecast import MorningPVForecast
from tests.conftest import MARKET_WINDOWS_NOW, market_windows, window

pytestmark = pytest.mark.enable_socket

SELL_BASE = "custom_components.energy_optimizer.decision_engine.sell_base"
MORNING = "custom_components.energy_optimizer.decision_engine.morning_sell"


def _state(value: str) -> MagicMock:
    state = MagicMock()
    if isinstance(value, tuple):
        state.state, state.attributes = value
    else:
        state.state = value
        state.attributes = {}
    return state


def _snapshot_windows(states: dict[str, str], **overrides: object):
    """Build the snapshot Morning Sell reads: the sell prices come from `states`."""
    morning_price = (
        float(states["sensor.morning_price"])
        if "sensor.morning_price" in states
        else None
    )
    evening_price = (
        float(states["sensor.evening_price"])
        if "sensor.evening_price" in states
        else None
    )
    return market_windows(
        **{
            "morning_sell": RankedMarketWindow(window(7, 8, price=morning_price), None),
            "evening_sell": RankedMarketWindow(
                window(17, 18, price=evening_price), None
            ),
            "day_buy": window(13, 15, price=50.0),
            "high_tariff_end": ResolvedHour(13, MarketWindowSource.PRICES),
            "morning_sell_buy_reference": window(8, 10, price=50.0),
            **overrides,
        }
    )


def _setup_hass(
    config: dict[str, object],
    states: dict[str, str],
    **window_overrides: object,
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
                    _snapshot_windows(states, **window_overrides)
                ),
                "battery_space_sensor": SimpleNamespace(
                    entity_id="sensor.energy_optimizer_battery_space"
                ),
            }
        }
    }
    return hass


def _base_config() -> dict[str, object]:
    return {
        CONF_BATTERY_SOC_SENSOR: "sensor.battery_soc",
        CONF_PROG3_SOC_ENTITY: "number.prog3_soc",
        CONF_MIN_ARBITRAGE_PRICE: 400.0,
        CONF_WORK_MODE_ENTITY: "select.work_mode",
        CONF_EXPORT_POWER_ENTITY: "number.export_power",
        CONF_DISCHARGE_CURRENT_ENTITY: "number.discharge_current",
        CONF_PV_PRODUCTION_SENSOR: "sensor.pv_today",
        CONF_PV_FORECAST_TODAY: "sensor.pv_forecast_today",
        CONF_MORNING_SELL_PV_COVERAGE_MARGIN: 0.5,
        CONF_BATTERY_CAPACITY_AH: 37,
        CONF_BATTERY_VOLTAGE: 640,
        CONF_BATTERY_EFFICIENCY: 0.9,
        CONF_MIN_SOC: 20,
        CONF_MIN_SOC_PV: 12,
        CONF_TEST_MODE: False,
    }


def _base_states() -> dict[str, str]:
    return {
        "sensor.battery_soc": "90",
        "number.prog3_soc": "50",
        "sensor.morning_price": "250",
        "sensor.evening_price": "200",
        "sensor.pv_today": "8",
        "number.discharge_current": ("12", {"max": 30}),
        "sensor.pv_forecast_today": "2",
        "sensor.energy_optimizer_battery_space": "3",
    }


def _patch_common(monkeypatch: pytest.MonkeyPatch, outcomes: list) -> None:
    async def _capture_log(hass, entry, outcome, context, logger):
        outcomes.append(outcome)

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

    monkeypatch.setattr(
        f"{SELL_BASE}.log_decision_unified",
        _capture_log,
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.Store",
        _FakeStore,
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
    monkeypatch.setattr(
        f"{SELL_BASE}.set_discharge_current",
        AsyncMock(),
    )
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=2.0,
            hourly_kwh=dict.fromkeys(range(24), 0.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=2.0,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[],
            sufficiency_available=True,
        ),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 7, 0, 0),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.as_local",
        lambda _dt: SimpleNamespace(hour=7),
    )
    monkeypatch.setattr(
        f"{MORNING}.build_hourly_usage_array",
        lambda config, get_state, daily_load_fallback=None: [0.0] * 24,
    )


async def _run_morning_sell_with_daily_export(
    monkeypatch: pytest.MonkeyPatch,
    *,
    planned_surplus: float,
    forecast: float,
    exported_today: str | None,
    window_total: float | None = None,
    sell_hour_demand: float = 0.0,
) -> tuple[dict[str, object], list, dict[str, AsyncMock]]:
    config = _base_config()
    if exported_today is not None:
        config[CONF_DAILY_GRID_EXPORT_SENSOR] = "sensor.exported_today"
    states = _base_states()
    if exported_today is not None:
        states["sensor.exported_today"] = exported_today
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    if sell_hour_demand:
        monkeypatch.setattr(
            f"{MORNING}.build_hourly_usage_array",
            lambda config, get_state, daily_load_fallback=None: [
                sell_hour_demand if hour == 7 else 0.0 for hour in range(24)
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
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=forecast if window_total is None else window_total,
            hourly_kwh={7: 1.0, 8: 1.0},
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=forecast,
            raw_hourly_kwh=forecast,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[7, 8],
            sufficiency_available=True,
        ),
    )
    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(0.0, {})),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses", lambda *_args, **_kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **_kwargs: (1.0, 0.0, 1.0, 13, True),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve", lambda *_args, **_kwargs: 12.0
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda *_args, **_kwargs: planned_surplus,
    )
    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)
    return config, outcomes, setters


@pytest.mark.asyncio
async def test_morning_sell_caps_by_remaining_daily_pv_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outcomes, _ = await _run_morning_sell_with_daily_export(
        monkeypatch,
        planned_surplus=9.0,
        forecast=10.0,
        exported_today="3",
        window_total=2.0,
    )

    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(7.0)
    assert outcomes[-1].details["daily_pv_generation_kwh"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_morning_sell_zero_daily_export_budget_writes_no_inverter_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outcomes, setters = await _run_morning_sell_with_daily_export(
        monkeypatch,
        planned_surplus=9.0,
        forecast=0.0,
        exported_today="5",
        sell_hour_demand=1.0,
    )

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == (
        "Daily Export Budget exhausted: 0.000 kWh of PV energy today, "
        "5.000 kWh already exported"
    )
    assert outcomes[-1].details["daily_export_cap_applied"] is True
    assert outcomes[-1].details["daily_pv_remaining_budget_kwh"] == 0.0
    assert outcomes[-1].details["daily_grid_exported_today_kwh"] == pytest.approx(5.0)
    assert setters["set_work_mode"].await_count == 0
    assert setters["set_program_soc"].await_count == 0
    assert setters["set_export_power"].await_count == 0
    assert setters["set_discharge_current"].await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exported_today",
    [None, "unknown", "unavailable", "invalid", "-1", "NaN", "inf"],
)
async def test_morning_sell_skips_cap_for_unusable_daily_export(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exported_today: str | None,
) -> None:
    logging.getLogger("unrelated").warning("noise")
    _, outcomes, _ = await _run_morning_sell_with_daily_export(
        monkeypatch,
        planned_surplus=12.0,
        forecast=10.0,
        exported_today=exported_today,
    )

    assert outcomes[-1].details["executable_export_ac_kwh"] == pytest.approx(12.0)
    assert outcomes[-1].details["daily_export_cap_applied"] is False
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
@pytest.mark.parametrize("forecast", [float("nan"), float("inf"), float("-inf"), -1.0])
async def test_morning_sell_unusable_forecast_aggregate_counts_as_zero_budget(
    monkeypatch: pytest.MonkeyPatch, forecast: float
) -> None:
    _, outcomes, setters = await _run_morning_sell_with_daily_export(
        monkeypatch,
        planned_surplus=9.0,
        forecast=forecast,
        exported_today="0",
        sell_hour_demand=1.0,
    )

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].details["daily_pv_generation_kwh"] == 0.0
    assert all(setter.await_count == 0 for setter in setters.values())


@pytest.mark.asyncio
async def test_morning_sell_unconfigured_meter_does_not_read_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_entities: list[str | None] = []

    def _spy(hass, entity_id):
        read_entities.append(entity_id)
        return get_float_state_info(hass, entity_id)

    monkeypatch.setattr(f"{SELL_BASE}.get_float_state_info", _spy)
    await _run_morning_sell_with_daily_export(
        monkeypatch,
        planned_surplus=1.0,
        forecast=10.0,
        exported_today=None,
    )

    assert None not in read_entities


@pytest.mark.asyncio
async def test_morning_sell_executes_with_surplus_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.morning_price"] = "100"
    states["sensor.evening_price"] = "50"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 5.0,
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"


@pytest.mark.asyncio
async def test_morning_sell_uses_full_surplus_when_margin_gate_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.morning_price"] = "500"
    states["sensor.evening_price"] = "100"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{MORNING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 5.0,
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].details["selected_surplus_kwh"] == 5.0
    assert outcomes[-1].details["arbitrage_reason"] == "enabled"


@pytest.mark.asyncio
async def test_morning_sell_uses_first_qualifying_buy_hour_as_demand_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    states = _base_states()
    states["sensor.morning_price"] = "500"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    local_now = datetime(2026, 2, 24, 7, tzinfo=UTC)
    monkeypatch.setattr(f"{MORNING}.dt_util.as_local", lambda _dt: local_now)
    monkeypatch.setattr(
        f"{MORNING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    bounds: dict[str, object] = {}

    def _find(_prices, _entity_id, **kwargs):
        bounds["start"] = kwargs["start_local"]
        bounds["end"] = kwargs["end_local"]
        bounds["max_buy_price"] = kwargs["max_buy_price"]
        return ArbitrageBuyHourResult(
            datetime(2026, 2, 24, 10, tzinfo=UTC),
            50.0,
            450.0,
            "enabled",
        )

    monkeypatch.setattr(f"{MORNING}.find_first_arbitrage_buy_hour", _find)
    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window", AsyncMock(return_value=(1.0, {}))
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window", lambda *args, **kwargs: (2.0, {})
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 12, True),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy", lambda *args, **kwargs: 5.0
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert bounds["start"].hour == 8
    assert bounds["end"].hour == 13
    assert bounds["max_buy_price"] == 60.0
    assert outcomes[-1].details["sell_horizon_mode"] == "arbitrage"
    assert outcomes[-1].details["selected_end_hour"] == 10
    assert outcomes[-1].details["buy_window_reference_price"] == 50.0
    assert outcomes[-1].details["buy_window_price_limit"] == 60.0
    assert outcomes[-1].history_windows == [["sr", 8, "next_h", 10, "arb_b", False]]


@pytest.mark.asyncio
async def test_morning_sell_uses_pv_sufficiency_when_day_buy_reference_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states(), day_buy=window(13, 15, price=None))
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    monkeypatch.setattr(
        f"{MORNING}.get_buy_price_payload", lambda *args, **kwargs: [{}]
    )
    monkeypatch.setattr(
        f"{MORNING}.find_first_arbitrage_buy_hour",
        lambda *args, **kwargs: pytest.fail(
            "Arbitrage lookup must not run without reference"
        ),
    )
    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        AsyncMock(return_value=(1.0, {})),
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses", lambda *args, **kwargs: (0.0, 0.0)
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 10, True),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy", lambda *args, **kwargs: 5.0
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].details["sell_horizon_mode"] == "pv_sufficiency"
    assert outcomes[-1].details["arbitrage_reason"] == "missing_buy_window_reference"
    assert outcomes[-1].details["buy_window_reference_price"] is None
    assert outcomes[-1].details["buy_window_price_limit"] is None


@pytest.mark.asyncio
async def test_morning_sell_without_sufficiency_or_margin_sells_sunset_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.morning_price"] = "100"
    states["sensor.evening_price"] = "150"
    states["sensor.energy_optimizer_battery_space"] = "3"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 5.0,
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert (
        outcomes[-1].details["surplus_selection_reason"]
        == "surplus_to_sunset_above_free_space"
    )
    assert outcomes[-1].details["selected_surplus_kwh"] == 2.0


@pytest.mark.asyncio
async def test_morning_sell_surplus_below_free_space_and_to_22_not_above_no_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.energy_optimizer_battery_space"] = "8"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, kwargs["end_hour"], False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    surplus_calls = iter([5.0, 6.0])
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: next(surplus_calls),
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert (
        outcomes[-1].details["surplus_selection_reason"]
        == "surplus_to_sunset_not_above_free_space"
    )


@pytest.mark.asyncio
async def test_morning_sell_surplus_below_free_space_and_to_22_above_sells_min_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.energy_optimizer_battery_space"] = "8"
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, kwargs["end_hour"], False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    surplus_calls = iter([5.0, 9.5])
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: next(surplus_calls),
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert outcomes[-1].details["selected_surplus_kwh"] == 1.5
    assert (
        outcomes[-1].details["surplus_selection_reason"]
        == "surplus_to_sunset_above_free_space"
    )


@pytest.mark.asyncio
async def test_morning_sell_no_surplus_no_action(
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
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (1.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 3.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 0.0,
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert "No eligible surplus energy" in (outcomes[-1].reason or "")


@pytest.mark.asyncio
async def test_morning_sell_uses_pv_sufficiency_as_demand_window_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    async def _hp(*args, **kwargs):
        return 1.0, {8: 1.0, 9: 1.0, 10: 1.0, 11: 1.0, 12: 1.0}

    def _pv(*args, **kwargs):
        return 5.0, {8: 0.5, 9: 1.0, 10: 1.0, 11: 1.0, 12: 1.5}

    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window",
        _hp,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        _pv,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (5.0, 2.0, 1.0, 10, True),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    captured_surplus_inputs: list[tuple[float, float, float]] = []

    def _surplus(reserve: float, required: float, pv: float) -> float:
        captured_surplus_inputs.append((reserve, required, pv))
        return max(reserve + pv - required, 0.0)

    monkeypatch.setattr(f"{MORNING}.calculate_surplus_energy", _surplus)

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert outcomes[-1].details["end_hour"] == 10
    assert outcomes[-1].details["sell_horizon_mode"] == "pv_sufficiency"
    assert outcomes[-1].details["sufficiency_hour"] == 10
    assert captured_surplus_inputs == [(10.0, 1.0, 2.0)]
    assert outcomes[-1].details["base_required_kwh_full"] == 1.0
    assert outcomes[-1].details["base_pv_forecast_kwh_full"] == 2.0
    assert outcomes[-1].details["required_sufficiency_kwh"] == 2.0
    assert outcomes[-1].details["pv_sufficiency_kwh"] == 1.0


@pytest.mark.asyncio
async def test_morning_sell_uses_min_soc_pv_for_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    hass = _setup_hass(config, states)
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    captured: dict[str, float] = {}

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{MORNING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (1.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )

    def _capture_reserve(current_soc, min_soc, *args, **kwargs):
        captured["min_soc"] = min_soc
        return 3.0

    monkeypatch.setattr(f"{MORNING}.calculate_battery_reserve", _capture_reserve)
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 0.0,
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert captured["min_soc"] == 12.0


@pytest.mark.asyncio
async def test_morning_sell_skips_when_required_reserve_exceeds_current_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.battery_soc"] = "50"
    hass = _setup_hass(config, states)
    outcomes: list = []

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()

    async def _capture_log(hass, entry, outcome, context, logger):
        outcomes.append(outcome)

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

    monkeypatch.setattr(f"{SELL_BASE}.log_decision_unified", _capture_log)
    monkeypatch.setattr(f"{SELL_BASE}.Store", _FakeStore)
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(f"{SELL_BASE}.set_export_power", set_export_power)
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=2.0,
            hourly_kwh=dict.fromkeys(range(24), 0.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=2.0,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[],
            sufficiency_available=True,
        ),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 7, 0, 0),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.as_local",
        lambda _dt: SimpleNamespace(hour=7),
    )
    monkeypatch.setattr(
        f"{MORNING}.build_hourly_usage_array",
        lambda config, get_state, daily_load_fallback=None: [0.0] * 24,
    )

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{MORNING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 8.0,
    )
    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    set_program_soc.assert_awaited()


@pytest.mark.asyncio
async def test_morning_sell_no_action_when_battery_energy_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sell whose floored raw target is below the safety floor exports nothing."""
    config = _base_config()
    states = _base_states()
    states["sensor.battery_soc"] = "50"
    hass = _setup_hass(config, states)
    outcomes: list = []

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()
    set_discharge_current = AsyncMock()

    async def _capture_log(hass, entry, outcome, context, logger):
        outcomes.append(outcome)

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

    monkeypatch.setattr(f"{SELL_BASE}.log_decision_unified", _capture_log)
    monkeypatch.setattr(f"{SELL_BASE}.Store", _FakeStore)
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(f"{SELL_BASE}.set_export_power", set_export_power)
    monkeypatch.setattr(f"{SELL_BASE}.set_discharge_current", set_discharge_current)
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=2.0,
            hourly_kwh=dict.fromkeys(range(24), 0.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=2.0,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[],
            sufficiency_available=True,
        ),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 7, 0, 0),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.as_local",
        lambda _dt: SimpleNamespace(hour=7),
    )
    monkeypatch.setattr(
        f"{MORNING}.build_hourly_usage_array",
        lambda config, get_state, daily_load_fallback=None: [0.0] * 24,
    )

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{MORNING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, False),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    # Selected surplus 9.0 kWh (12.0 minus the 3.0 kWh battery free space) needs
    # 10.0 kWh from the battery, which floors the raw target to 7.0, below the
    # 20.0 safety floor.
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 12.0,
    )
    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == "insufficient battery energy above minimum SOC"
    assert outcomes[-1].details["safety_soc_floor"] == 20.0
    assert outcomes[-1].details["floored_raw_target_soc"] == 7.0
    assert outcomes[-1].details["required_battery_energy_dc_kwh"] == pytest.approx(10.0)
    # Infeasible sell: no inverter write of any regulator kind, no restore payload.
    assert set_work_mode.await_count == 0
    assert set_program_soc.await_count == 0
    assert set_export_power.await_count == 0
    assert set_discharge_current.await_count == 0
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


def test_morning_sell_discharge_current_uses_ceiling_and_entity_max() -> None:
    """Current regulator converts final sell energy to whole amps."""
    state = MagicMock()
    state.state = "8"
    state.attributes = {"max": 9}
    hass = MagicMock()
    hass.states.get.return_value = state
    strategy = MorningSellStrategy(hass, entry_id="entry-1", margin=None)
    strategy.config = {
        CONF_DISCHARGE_CURRENT_ENTITY: "number.discharge_current",
        CONF_BATTERY_VOLTAGE_SENSOR: "sensor.battery_voltage",
    }
    strategy.battery_config = SimpleNamespace(voltage=640.0, efficiency=100.0)
    strategy._use_discharge_current = True
    strategy._regulator_diagnostics = {}

    voltage_state = MagicMock()
    voltage_state.state = "600"
    voltage_state.attributes = {}
    hass.states.get.side_effect = lambda entity_id: (
        state if entity_id == "number.discharge_current" else voltage_state
    )

    regulator = strategy._resolve_sell_regulator(5.1)

    assert regulator.kind == "discharge_current"
    assert regulator.entity_id == "number.discharge_current"
    assert regulator.previous_value == 8.0
    assert regulator.value == 9.0


def test_morning_sell_discharge_current_honors_zero_entity_maximum() -> None:
    """A zero maximum is a valid clamp, not a missing entity attribute."""
    state = MagicMock()
    state.state = "8"
    state.attributes = {"max": 0}
    hass = MagicMock()
    hass.states.get.return_value = state
    strategy = MorningSellStrategy(hass, entry_id="entry-1", margin=None)
    strategy.config = {CONF_DISCHARGE_CURRENT_ENTITY: "number.discharge_current"}
    strategy.battery_config = SimpleNamespace(voltage=640.0, efficiency=100.0)
    strategy._use_discharge_current = True
    strategy._regulator_diagnostics = {}

    regulator = strategy._resolve_sell_regulator(5.1)

    assert regulator.value == 0.0


def test_morning_sell_export_power_rounds_up_to_tens() -> None:
    """Export regulator rounds the final sell power up to 10 W."""
    state = MagicMock()
    state.state = "1200"
    state.attributes = {}
    hass = MagicMock()
    hass.states.get.return_value = state
    strategy = MorningSellStrategy(hass, entry_id="entry-1", margin=None)
    strategy.config = {CONF_EXPORT_POWER_ENTITY: "number.export_power"}
    strategy._use_discharge_current = False
    strategy._regulator_diagnostics = {}

    regulator = strategy._resolve_sell_regulator(2.301)

    assert regulator.kind == "export_power"
    assert regulator.previous_value == 1200.0
    assert regulator.value == 2310.0


@pytest.mark.asyncio
async def test_morning_sell_skips_without_valid_hourly_pv_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy aggregate forecast cannot select a Morning sell regulator."""
    config = _base_config()
    config.pop(CONF_PV_FORECAST_TODAY)
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == (
        "A valid hourly PV forecast is required to select the sell regulator"
    )


@pytest.mark.asyncio
async def test_morning_sell_skip_records_hourly_forecast_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persist parser provenance when hourly data blocks a sell decision."""
    hass = _setup_hass(_base_config(), _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=1.0,
            hourly_kwh={},
            status="missing_hourly",
            method="daylight_uniform",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=None,
            difference_kwh=None,
            tolerance_kwh=None,
            daylight_hours=[7, 8],
            sufficiency_available=False,
            source_state="2",
            source_last_updated="2026-08-14T05:00:00+00:00",
            source_last_changed="2026-08-14T04:00:00+00:00",
            evaluation_time="2026-08-14T07:00:00+02:00",
            evaluation_time_utc="2026-08-14T05:00:00+00:00",
            evaluation_timezone="Europe/Warsaw",
            selected_attribute=None,
            hourly_payload_present=False,
            hourly_payload_length=None,
            first_period_start=None,
            last_period_start=None,
            failure_reason="hourly_attribute_missing",
        ),
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    details = outcomes[-1].details
    assert outcomes[-1].action_type == "no_action"
    assert details["source_entity"] == "sensor.pv_forecast_today"
    assert details["source_state"] == "2"
    assert details["source_last_updated"] == "2026-08-14T05:00:00+00:00"
    assert details["evaluation_time"] == "2026-08-14T07:00:00+02:00"
    assert details["evaluation_time_utc"] == "2026-08-14T05:00:00+00:00"
    assert details["evaluation_timezone"] == "Europe/Warsaw"
    assert details["selected_attribute"] is None
    assert details["hourly_payload_present"] is False
    assert details["hourly_payload_length"] is None
    assert details["first_period_start"] is None
    assert details["last_period_start"] is None
    assert details["failure_reason"] == "hourly_attribute_missing"
    assert details["final_status"] == "missing_hourly"
    assert details["final_method"] == "daylight_uniform"


@pytest.mark.asyncio
async def test_morning_sell_skips_when_forecast_omits_sell_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial hourly forecast cannot select a Morning sell regulator."""
    hass = _setup_hass(_base_config(), _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    resolve_count = 0

    def _resolve_sell_hour(_strategy: MorningSellStrategy) -> int:
        nonlocal resolve_count
        resolve_count += 1
        return 7

    monkeypatch.setattr(
        MorningSellStrategy,
        "_resolve_sell_hour",
        _resolve_sell_hour,
    )
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=2.0,
            hourly_kwh=dict.fromkeys(range(24), 0.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=2.0,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[],
            sufficiency_available=True,
            recorded_hours=tuple(hour for hour in range(24) if hour != 7),
        ),
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].summary == "Morning sell skipped: PV forecast missing sell hour"
    assert outcomes[-1].reason == (
        "The hourly PV forecast does not contain the configured sell hour"
    )
    assert outcomes[-1].details["sell_hour"] == 7
    assert resolve_count == 2


@pytest.mark.asyncio
async def test_morning_sell_skips_without_discharge_current_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Current control is not applied when its baseline cannot be restored."""
    config = _base_config()
    config.pop(CONF_DISCHARGE_CURRENT_ENTITY)
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=10.0,
            hourly_kwh=dict.fromkeys(range(24), 10.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=10.0,
            raw_hourly_kwh=10.0,
            difference_kwh=0.0,
            tolerance_kwh=1.0,
            daylight_hours=[],
            sufficiency_available=True,
        ),
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == (
        "PV covers demand, but no discharge-current entity is configured"
    )


@pytest.mark.asyncio
async def test_morning_sell_skips_when_pv_floor_required_reserve_exceeds_current_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.battery_soc"] = "50"
    hass = _setup_hass(config, states)
    outcomes: list = []

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()

    async def _capture_log(hass, entry, outcome, context, logger):
        outcomes.append(outcome)

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

    monkeypatch.setattr(f"{SELL_BASE}.log_decision_unified", _capture_log)
    monkeypatch.setattr(f"{SELL_BASE}.Store", _FakeStore)
    monkeypatch.setattr(f"{SELL_BASE}.set_work_mode", set_work_mode)
    monkeypatch.setattr(f"{SELL_BASE}.set_program_soc", set_program_soc)
    monkeypatch.setattr(f"{SELL_BASE}.set_export_power", set_export_power)
    monkeypatch.setattr(
        f"{MORNING}.get_morning_pv_forecast",
        lambda *_args, **_kwargs: MorningPVForecast(
            total_kwh=2.0,
            hourly_kwh=dict.fromkeys(range(24), 0.0),
            status="valid_hourly",
            method="hourly",
            source_entity="sensor.pv_forecast_today",
            aggregate_kwh=2.0,
            raw_hourly_kwh=2.0,
            difference_kwh=0.0,
            tolerance_kwh=0.25,
            daylight_hours=[],
            sufficiency_available=True,
        ),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.utcnow",
        lambda: datetime(2026, 2, 24, 7, 0, 0),
    )
    monkeypatch.setattr(
        f"{SELL_BASE}.dt_util.as_local",
        lambda _dt: SimpleNamespace(hour=7),
    )
    monkeypatch.setattr(
        f"{MORNING}.build_hourly_usage_array",
        lambda config, get_state, daily_load_fallback=None: [0.0] * 24,
    )

    async def _hp(*args, **kwargs):
        return 1.0, {}

    monkeypatch.setattr(f"{MORNING}.get_heat_pump_forecast_window", _hp)
    monkeypatch.setattr(
        f"{MORNING}.get_pv_forecast_window",
        lambda *args, **kwargs: (2.0, {}),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_losses",
        lambda *args, **kwargs: (0.0, 0.0),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window",
        lambda **kwargs: (3.0, 2.0, 1.0, 13, True),
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve",
        lambda *args, **kwargs: 10.0,
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy",
        lambda reserve, required, pv: 8.0,
    )
    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    set_program_soc.assert_awaited()


def _patch_forecasts(monkeypatch: pytest.MonkeyPatch, *, sufficiency: tuple) -> None:
    monkeypatch.setattr(
        f"{MORNING}.get_heat_pump_forecast_window", AsyncMock(return_value=(1.0, {}))
    )
    monkeypatch.setattr(f"{MORNING}.get_pv_forecast_window", lambda *a, **k: (2.0, {}))
    monkeypatch.setattr(f"{MORNING}.calculate_losses", lambda *a, **k: (0.0, 0.0))
    monkeypatch.setattr(
        f"{MORNING}.calculate_sufficiency_window", lambda **kwargs: sufficiency
    )
    monkeypatch.setattr(f"{MORNING}.calculate_battery_reserve", lambda *a, **k: 10.0)
    monkeypatch.setattr(f"{MORNING}.calculate_surplus_energy", lambda *a, **k: 5.0)


@pytest.mark.asyncio
async def test_morning_sell_records_the_source_of_the_day_buy_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(config, _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{MORNING}.get_buy_price_payload", lambda *a, **k: [{}])
    monkeypatch.setattr(
        f"{MORNING}.find_first_arbitrage_buy_hour",
        lambda *a, **k: ArbitrageBuyHourResult(None, 0.0, 0.0, "margin_not_reached"),
    )
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 13, False))

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes[-1].details["buy_window_reference_price"] == 50.0
    assert outcomes[-1].details["buy_window_reference_source"] == "prices"


@pytest.mark.asyncio
async def test_morning_sell_default_day_buy_window_has_no_reference_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config[CONF_BUY_PRICE_SENSOR] = "sensor.buy_price"
    hass = _setup_hass(
        config,
        _base_states(),
        day_buy=default_market_windows(MARKET_WINDOWS_NOW).day_buy,
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    monkeypatch.setattr(f"{MORNING}.get_buy_price_payload", lambda *a, **k: [{}])
    monkeypatch.setattr(
        f"{MORNING}.find_first_arbitrage_buy_hour",
        lambda *a, **k: pytest.fail("Arbitrage lookup must not run without reference"),
    )
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 10, True))

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    details = outcomes[-1].details
    assert details["arbitrage_reason"] == "missing_buy_window_reference"
    assert details["buy_window_reference_source"] == "default"
    assert details["buy_window_reference_price"] is None


@pytest.mark.asyncio
async def test_morning_sell_arbitrage_margin_fails_closed_without_reference_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    states = _base_states()
    states["sensor.morning_price"] = "900"
    hass = _setup_hass(
        config,
        states,
        morning_sell_buy_reference=default_market_windows(MARKET_WINDOWS_NOW).night_buy,
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 13, False))

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    details = outcomes[-1].details
    assert details["arbitrage_reason"] == "missing_buy_reference_price"
    assert details["buy_reference_source"] == "default"
    assert details["sell_horizon_mode"] == "sunset_overflow"


@pytest.mark.asyncio
async def test_morning_sell_records_the_source_of_each_window_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults = default_market_windows(MARKET_WINDOWS_NOW)
    hass = _setup_hass(
        _base_config(),
        _base_states(),
        morning_sell=RankedMarketWindow(
            replace(window(7, 8, price=250.0), source=MarketWindowSource.PRICES),
            None,
        ),
        evening_sell=defaults.evening_sell,
        day_buy=defaults.day_buy,
        high_tariff_end=ResolvedHour(13, MarketWindowSource.CONFIG_ENTITY),
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 13, False))

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    details = outcomes[-1].details
    assert details["morning_price_source"] == "prices"
    assert details["evening_price_source"] == "default"
    # A Default Day Buy Window falls back to the High-Tariff end for the demand end.
    assert details["demand_end_source"] == "config_entity"


@pytest.mark.asyncio
async def test_morning_sell_demand_end_source_is_the_day_buy_window_when_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = _setup_hass(_base_config(), _base_states())
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 13, False))

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    details = outcomes[-1].details
    assert details["morning_price_source"] == "prices"
    assert details["evening_price_source"] == "prices"
    assert details["demand_end_source"] == "prices"


@pytest.mark.asyncio
async def test_morning_sell_logs_sell_with_none_price_when_morning_price_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    hass = _setup_hass(
        config,
        _base_states(),
        morning_sell=default_market_windows(MARKET_WINDOWS_NOW).morning_sell,
    )
    outcomes: list = []
    _patch_common(monkeypatch, outcomes)
    _patch_forecasts(monkeypatch, sufficiency=(3.0, 2.0, 1.0, 13, False))
    monkeypatch.setattr(
        f"{MORNING}.calculate_battery_reserve", lambda *args, **kwargs: 10.0
    )
    monkeypatch.setattr(
        f"{MORNING}.calculate_surplus_energy", lambda reserve, required, pv: 5.0
    )

    await async_run_morning_sell(hass, entry_id="entry-1", margin=1.0)

    assert outcomes
    assert outcomes[-1].action_type == "sell"
    assert outcomes[-1].details["morning_price"] is None

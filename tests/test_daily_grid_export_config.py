"""Tests for daily grid export sensor configuration."""

from __future__ import annotations

from unittest.mock import MagicMock

import probatio
import pytest
import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

from custom_components.energy_optimizer.config_flow import (
    EnergyOptimizerConfigFlow,
    EnergyOptimizerOptionsFlow,
)
from custom_components.energy_optimizer.const import CONF_DAILY_GRID_EXPORT_SENSOR

_FRESH_PV_LOAD_SUBMISSION = {
    "daily_load_sensor": "sensor.daily_load",
    "daily_losses_sensor": "sensor.daily_losses",
    "high_tariff_end_hour_sensor": "sensor.tariff_end",
    "high_tariff_start_hour_sensor": "sensor.tariff_start",
    "pv_forecast_today": "sensor.pv_today_forecast",
    "pv_forecast_tomorrow": "sensor.pv_tomorrow_forecast",
    "pv_forecast_remaining": "sensor.pv_remaining",
    "pv_production_sensor": "sensor.pv_production",
    "pv_peak_forecast": "sensor.pv_peak",
    "weather_forecast": "weather.home",
    "pv_efficiency": 1.0,
    "morning_sell_pv_coverage_margin": 0.5,
}


def _field(schema: vol.Schema, field: str) -> tuple[vol.Marker, object]:
    """Return the marker and validator for a schema field."""
    for marker, validator in schema.schema.items():
        if marker == field:
            return marker, validator
    raise AssertionError(f"Field {field} is missing from schema")


def _assert_daily_export_selector(schema: vol.Schema) -> vol.Marker:
    marker, entity_selector = _field(schema, CONF_DAILY_GRID_EXPORT_SENSOR)

    assert isinstance(marker, vol.Optional)
    assert isinstance(entity_selector, selector.EntitySelector)
    assert entity_selector.config["domain"] == ["sensor"]
    return marker


def _entry(data: dict[str, object] | None = None) -> MagicMock:
    entry = MagicMock(spec=["data", "options"])
    entry.data = dict(data or {})
    entry.options = {}
    return entry


@pytest.mark.asyncio
async def test_config_flow_pv_load_config_exposes_optional_daily_grid_export_sensor() -> (
    None
):
    result = await EnergyOptimizerConfigFlow().async_step_pv_load_config()

    _assert_daily_export_selector(result["data_schema"])


@pytest.mark.asyncio
async def test_options_flow_pv_load_config_exposes_and_prefills_daily_grid_export_sensor() -> (
    None
):
    entry = _entry({CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.daily_grid_export_today"})
    result = await EnergyOptimizerOptionsFlow(entry).async_step_pv_load_config()

    marker = _assert_daily_export_selector(result["data_schema"])
    assert marker.description["suggested_value"] == "sensor.daily_grid_export_today"
    assert not callable(marker.default)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_value",
    [None, "sensor.previous_export"],
)
async def test_options_daily_export_schema_accepts_omitted_frontend_field(
    stored_value: str | None,
) -> None:
    entry_data = (
        {} if stored_value is None else {CONF_DAILY_GRID_EXPORT_SENSOR: stored_value}
    )
    result = await EnergyOptimizerOptionsFlow(
        _entry(entry_data)
    ).async_step_pv_load_config()

    validated = result["data_schema"](dict(_FRESH_PV_LOAD_SUBMISSION))
    assert CONF_DAILY_GRID_EXPORT_SENSOR not in validated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry_data", [{}, {CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.previous_export"}]
)
async def test_options_daily_export_schema_accepts_sensor_and_serializes(
    entry_data: dict[str, object],
) -> None:
    result = await EnergyOptimizerOptionsFlow(
        _entry(entry_data)
    ).async_step_pv_load_config()

    submission = {
        **_FRESH_PV_LOAD_SUBMISSION,
        CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.new_export",
    }
    assert result["data_schema"](submission)[CONF_DAILY_GRID_EXPORT_SENSOR] == (
        "sensor.new_export"
    )
    fields = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    field = next(
        item for item in fields if item.get("name") == CONF_DAILY_GRID_EXPORT_SENSOR
    )
    assert field["selector"] == {
        "entity": {"domain": ["sensor"], "multiple": False, "reorder": False}
    }
    assert "default" not in field


@pytest.mark.asyncio
async def test_options_daily_export_submit_clears_omitted_field() -> None:
    entry = _entry({CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.previous_export"})
    flow = EnergyOptimizerOptionsFlow(entry)

    await flow.async_step_pv_load_config(user_input=dict(_FRESH_PV_LOAD_SUBMISSION))

    assert flow._data[CONF_DAILY_GRID_EXPORT_SENSOR] is None
    assert {**entry.data, **flow._data}[CONF_DAILY_GRID_EXPORT_SENSOR] is None


@pytest.mark.asyncio
async def test_options_daily_export_submit_stores_new_sensor() -> None:
    entry = _entry()
    flow = EnergyOptimizerOptionsFlow(entry)
    submission = {
        **_FRESH_PV_LOAD_SUBMISSION,
        CONF_DAILY_GRID_EXPORT_SENSOR: "sensor.new_export",
    }

    await flow.async_step_pv_load_config(user_input=submission)

    assert flow._data[CONF_DAILY_GRID_EXPORT_SENSOR] == "sensor.new_export"

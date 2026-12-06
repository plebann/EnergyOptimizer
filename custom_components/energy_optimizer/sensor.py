"""Sensor platform for Energy Optimizer integration."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_track_state_change_event,
    async_track_time_interval,
)

from .const import (
    CONF_BATTERY_SOC_SENSOR,
    CONF_BUY_PRICE_SENSOR,
    CONF_SELL_PRICE_SENSOR,
    DOMAIN,
)
from .entities.sensors import (
    BatteryCapacityAhSensor,
    BatteryCapacitySensor,
    BatteryEfficiencySensor,
    BatteryReserveSensor,
    BatterySpaceSensor,
    BatteryVoltageSensor,
    BuyPriceSensor,
    ConsumeWindowSensor,
    ConsumeWindowTomorrowSensor,
    DayBuyWindowSensor,
    DayBuyWindowTomorrowSensor,
    EveningSellWindowSensor,
    EveningSellWindowTomorrowSensor,
    LastBalancingTimestampSensor,
    LastOptimizationSensor,
    MaxSocSensor,
    MinArbitrageMarginSensor,
    MinSocSensor,
    MorningSellBuyReferenceSensor,
    MorningSellWindowSensor,
    MorningSellWindowTomorrowSensor,
    NightBuyWindowSensor,
    NightBuyWindowTomorrowSensor,
    OptimizationHistorySensor,
    PvForecastCompensationSensor,
    ScheduledActionsSensor,
    SellPriceSensor,
    UsableCapacitySensor,
)
from .entities.sensors.pricing import SnapshotCache
from .market_windows import market_window_resolver
from .services import check_and_update_balancing_completion

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Energy Optimizer sensors from a config entry."""
    config = dict(config_entry.data)
    coordinator = hass.data[DOMAIN][config_entry.entry_id].get("coordinator")
    if coordinator is None:
        _LOGGER.error("Coordinator not available for entry %s", config_entry.entry_id)
        return

    resolver = SnapshotCache(
        coordinator, market_window_resolver(hass, config_entry.entry_id)
    )

    sensors = [
        BatteryReserveSensor(coordinator, config_entry, config),
        BatterySpaceSensor(coordinator, config_entry, config),
        BatteryCapacitySensor(coordinator, config_entry, config),
        UsableCapacitySensor(coordinator, config_entry, config),
        BatteryCapacityAhSensor(coordinator, config_entry, config),
        BatteryVoltageSensor(coordinator, config_entry, config),
        BatteryEfficiencySensor(coordinator, config_entry, config),
        MinSocSensor(coordinator, config_entry, config),
        MaxSocSensor(coordinator, config_entry, config),
        BuyPriceSensor(coordinator, config_entry, config),
        NightBuyWindowSensor(coordinator, config_entry, config, resolver),
        DayBuyWindowSensor(coordinator, config_entry, config, resolver),
        NightBuyWindowTomorrowSensor(coordinator, config_entry, config, resolver),
        DayBuyWindowTomorrowSensor(coordinator, config_entry, config, resolver),
        SellPriceSensor(coordinator, config_entry, config),
        MinArbitrageMarginSensor(coordinator, config_entry, config),
        MorningSellBuyReferenceSensor(coordinator, config_entry, config, resolver),
        MorningSellWindowSensor(coordinator, config_entry, config, resolver),
        EveningSellWindowSensor(coordinator, config_entry, config, resolver),
        MorningSellWindowTomorrowSensor(coordinator, config_entry, config, resolver),
        EveningSellWindowTomorrowSensor(coordinator, config_entry, config, resolver),
        ConsumeWindowSensor(coordinator, config_entry, config, resolver),
        ConsumeWindowTomorrowSensor(coordinator, config_entry, config, resolver),
        PvForecastCompensationSensor(coordinator, config_entry, config),
    ]

    last_balancing_sensor = LastBalancingTimestampSensor(
        coordinator, config_entry, config
    )
    last_optimization_sensor = LastOptimizationSensor(coordinator, config_entry, config)
    optimization_history_sensor = OptimizationHistorySensor(
        coordinator, config_entry, config
    )
    scheduled_actions_sensor = ScheduledActionsSensor(coordinator, config_entry, config)

    sensors.extend(
        [
            last_balancing_sensor,
            last_optimization_sensor,
            optimization_history_sensor,
            scheduled_actions_sensor,
        ]
    )

    hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})[
        "last_balancing_sensor"
    ] = last_balancing_sensor
    hass.data[DOMAIN][config_entry.entry_id]["last_optimization_sensor"] = (
        last_optimization_sensor
    )
    hass.data[DOMAIN][config_entry.entry_id]["optimization_history_sensor"] = (
        optimization_history_sensor
    )
    hass.data[DOMAIN][config_entry.entry_id]["scheduled_actions_sensor"] = (
        scheduled_actions_sensor
    )
    hass.data[DOMAIN][config_entry.entry_id]["battery_space_sensor"] = next(
        sensor for sensor in sensors if isinstance(sensor, BatterySpaceSensor)
    )
    hass.data[DOMAIN][config_entry.entry_id]["pv_forecast_compensation_sensor"] = next(
        sensor for sensor in sensors if isinstance(sensor, PvForecastCompensationSensor)
    )

    if "listeners" not in hass.data[DOMAIN][config_entry.entry_id]:
        hass.data[DOMAIN][config_entry.entry_id]["listeners"] = []

    async_add_entities(sensors)

    refresh_entities = [
        entity_id
        for entity_id in {
            config.get(CONF_BATTERY_SOC_SENSOR),
            config.get(CONF_BUY_PRICE_SENSOR),
            config.get(CONF_SELL_PRICE_SENSOR),
        }
        if entity_id
    ]
    if refresh_entities:

        @callback
        def _async_sensor_changed(event: Event[EventStateChangedData]) -> None:
            """Handle sensor state change."""
            hass.async_create_task(coordinator.async_request_refresh())

        remove_listener = async_track_state_change_event(
            hass, refresh_entities, _async_sensor_changed
        )
        hass.data[DOMAIN][config_entry.entry_id]["listeners"].append(remove_listener)

    async def _check_balancing(_now: datetime) -> None:
        """Periodic check for balancing completion."""
        await check_and_update_balancing_completion(hass, config_entry)

    remove_listener = async_track_time_interval(
        hass, _check_balancing, timedelta(minutes=5)
    )
    hass.data[DOMAIN][config_entry.entry_id]["listeners"].append(remove_listener)

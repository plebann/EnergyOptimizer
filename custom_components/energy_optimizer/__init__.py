"""The Energy Optimizer integration."""

from __future__ import annotations

import logging
from math import floor
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_MAX_SOC,
    CONF_MIN_SOC,
    DEFAULT_MAX_SOC,
    DEFAULT_MIN_SOC,
    DOMAIN,
    SERVICE_OVERNIGHT_SCHEDULE,
)
from .coordinator import EnergyOptimizerCoordinator
from .market_windows import CoordinatorMarketWindowResolver
from .scheduler.action_scheduler import ActionScheduler
from .services import async_register_services
from .utils.decision_dump import emit_config_snapshot

if TYPE_CHECKING:
    from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
]

_CONSUME_WINDOW_ENTITY_MIGRATIONS = (
    (
        "midday_sell_window",
        "consume_window",
        "sensor.energy_optimizer_midday_sell_window",
        "sensor.energy_optimizer_consume_window",
    ),
    (
        "midday_sell_window_tomorrow",
        "consume_window_tomorrow",
        "sensor.energy_optimizer_midday_sell_window_tomorrow",
        "sensor.energy_optimizer_consume_window_tomorrow",
    ),
)

_REMOVED_SENSOR_SETTINGS = (
    "price_sensor",
    "tomorrow_price_sensor",
    "today_load_sensor",
    "pv_forecast_sensor",
    "battery_capacity_entity",
)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an Energy Optimizer config entry."""
    if entry.version >= 8:
        return True

    registry = er.async_get(hass)

    if entry.version < 3:
        # v2 -> v3: rename midday sell window sensors to consume window
        for (
            old_suffix,
            new_suffix,
            old_default_entity_id,
            new_default_entity_id,
        ) in _CONSUME_WINDOW_ENTITY_MIGRATIONS:
            old_unique_id = f"{entry.entry_id}_{old_suffix}"
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, old_unique_id)
            if entity_id is not None:
                new_unique_id = f"{entry.entry_id}_{new_suffix}"
                if entity_id == old_default_entity_id:
                    new_entity_id = registry.async_generate_entity_id(
                        "sensor",
                        new_default_entity_id.removeprefix("sensor."),
                    )
                    registry.async_update_entity(
                        entity_id,
                        new_entity_id=new_entity_id,
                        new_unique_id=new_unique_id,
                    )
                else:
                    registry.async_update_entity(
                        entity_id,
                        new_unique_id=new_unique_id,
                    )
        hass.config_entries.async_update_entry(entry, version=3)

    # v3 -> v4: drop the legacy max_sell_energy option (kWh). Units changed to kW
    # (max_discharge_power) so no value is carried over; users re-enter the limit.
    if entry.version < 4:
        data = dict(entry.data)
        if data.pop("max_sell_energy", None) is not None:
            hass.config_entries.async_update_entry(entry, data=data, version=4)
        else:
            hass.config_entries.async_update_entry(entry, version=4)

    # v4 -> v5: rename charge_current_entity key to grid_charge_current_entity.
    # The entity reference is preserved, only the config key name changes.
    if entry.version < 5:
        data = dict(entry.data)
        if "charge_current_entity" in data:
            data["grid_charge_current_entity"] = data.pop("charge_current_entity")
            hass.config_entries.async_update_entry(entry, data=data, version=5)
        else:
            hass.config_entries.async_update_entry(entry, version=5)

    # v5 -> v6: rename max_charge_current_entity key to charge_current_entity.
    # The entity reference is preserved, only the config key name changes.
    if entry.version < 6:
        data = dict(entry.data)
        if "max_charge_current_entity" in data:
            data["charge_current_entity"] = data.pop("max_charge_current_entity")
            hass.config_entries.async_update_entry(entry, data=data, version=6)
        else:
            hass.config_entries.async_update_entry(entry, version=6)

    # v6 -> v7: rename the upcoming buy-window entities.
    if entry.version < 7:
        for old_suffix, new_suffix in (
            ("night_buy_window_tomorrow", "night_buy_next_window"),
            ("day_buy_window_tomorrow", "day_buy_next_window"),
        ):
            old_unique_id = f"{entry.entry_id}_{old_suffix}"
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, old_unique_id)
            if entity_id is None:
                continue
            new_unique_id = f"{entry.entry_id}_{new_suffix}"
            default_old = f"sensor.energy_optimizer_{old_suffix}"
            default_new = f"sensor.energy_optimizer_{new_suffix}"
            renamed_entity_id = (
                registry.async_generate_entity_id(
                    "sensor", default_new.removeprefix("sensor.")
                )
                if entity_id == default_old
                else None
            )
            if renamed_entity_id is not None:
                registry.async_update_entity(
                    entity_id,
                    new_entity_id=renamed_entity_id,
                    new_unique_id=new_unique_id,
                )
            else:
                registry.async_update_entity(entity_id, new_unique_id=new_unique_id)
        hass.config_entries.async_update_entry(entry, version=7)

    # v7 -> v8: drop settings the runtime no longer reads. price_sensor was a
    # hidden fallback for sell_price_sensor (different unit, PLN/MWh), so it is
    # not carried over; the rest never had any runtime effect.
    data = dict(entry.data)
    if data.get("price_sensor") and not data.get("sell_price_sensor"):
        _LOGGER.warning(
            "Energy Optimizer no longer falls back to the legacy price sensor "
            "(%s). Configure a sell price sensor to keep export block control "
            "running",
            data["price_sensor"],
        )
    for key in _REMOVED_SENSOR_SETTINGS:
        data.pop(key, None)
    hass.config_entries.async_update_entry(entry, data=data, version=8)
    return True


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Energy Optimizer component."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Energy Optimizer from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(entry.entry_id, {})

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    coordinator = EnergyOptimizerCoordinator(hass, entry)
    await coordinator.async_restore_night_buy_window_plans()
    await coordinator.async_config_entry_first_refresh()
    hass.data[DOMAIN][entry.entry_id]["coordinator"] = coordinator
    hass.data[DOMAIN][entry.entry_id]["market_windows"] = (
        CoordinatorMarketWindowResolver(
            hass, entry, coordinator, coordinator.buy_window_manager
        )
    )
    emit_config_snapshot(hass, entry)

    # Entries created before the in-UI SOC band validation may still persist
    # a pair with no writable whole percent between the limits; the charge
    # target is then capped below the Safety SOC Floor.
    min_soc = entry.data.get(CONF_MIN_SOC, DEFAULT_MIN_SOC)
    max_soc = entry.data.get(CONF_MAX_SOC, DEFAULT_MAX_SOC)
    if floor(max_soc) < min_soc:
        _LOGGER.error(
            "Infeasible SOC pair (minimum %.1f%%, maximum %.1f%%): no whole "
            "percentage exists between the limits, and the inverter only "
            "writes whole-percent Program SOC values. The charge target is "
            "capped at %.0f%%, below the Safety SOC Floor. Correct the pair "
            "in the integration options.",
            min_soc,
            max_soc,
            floor(max_soc),
        )

    # Forward entry setup to sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register services (only once, not per config entry)
    if not hass.services.has_service(DOMAIN, SERVICE_OVERNIGHT_SCHEDULE):
        await async_register_services(hass)

    # Start scheduler for fixed actions
    scheduler = ActionScheduler(hass, entry, coordinator)
    scheduler.start()
    hass.data[DOMAIN][entry.entry_id]["scheduler"] = scheduler

    _LOGGER.info("Energy Optimizer scheduler enabled")

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # Stop scheduler
        entry_data = hass.data[DOMAIN].get(entry.entry_id, {})
        scheduler = entry_data.get("scheduler")
        if scheduler:
            scheduler.stop()

        entry_data.pop("coordinator", None)

        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options updates for a config entry."""
    await async_reload_entry(hass, entry)

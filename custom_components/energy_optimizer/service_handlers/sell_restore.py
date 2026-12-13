"""Sell restore handler."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Context
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_EXPORT_POWER_ENTITY,
    CONF_MAX_EXPORT_POWER,
    CONF_PROG3_SOC_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    CONF_WORK_MODE_ENTITY,
    DEFAULT_MAX_EXPORT_POWER,
    DOMAIN,
    STORAGE_KEY_SELL_RESTORE,
    STORAGE_VERSION_SELL_RESTORE,
    WORK_MODE_ZERO_EXPORT_TO_LOAD,
)
from ..controllers.inverter import (
    set_discharge_current,
    set_export_power,
    set_program_soc,
    set_work_mode,
)
from ..utils.decision_dump import active_decision_audit, emit_decision_dump, record_step
from .charge_completion import morning_charge_lock, program_completion_at

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_handle_sell_restore(
    hass: HomeAssistant,
    entry: ConfigEntry,
    sell_type: str,
    *,
    only_if_due_at: datetime | None = None,
) -> None:
    """Restore inverter state after a sell window under the shared control lock."""
    async with morning_charge_lock(hass, entry):
        if (
            only_if_due_at is not None
            and not await _sell_restore_checkpoint_is_due_locked(
                hass, entry, sell_type, only_if_due_at
            )
        ):
            return
        await _async_handle_sell_restore_locked(hass, entry, sell_type)


async def _sell_restore_checkpoint_is_due_locked(
    hass: HomeAssistant,
    entry: ConfigEntry,
    sell_type: str,
    at: datetime,
) -> bool:
    """Check the active checkpoint under lock before a clock listener consumes it."""
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    restore = entry_data.get("sell_restore")
    if not isinstance(restore, dict):
        store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION_SELL_RESTORE,
            f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
        )
        restore = await store.async_load()
    if not isinstance(restore, dict) or restore.get("sell_type") != sell_type:
        return False
    restore_at_raw = restore.get("restore_at")
    restore_at = (
        dt_util.parse_datetime(str(restore_at_raw))
        if restore_at_raw
        else _legacy_restore_at(restore)
    )
    return restore_at is not None and dt_util.as_utc(restore_at) <= dt_util.as_utc(at)


def _legacy_restore_at(restore: dict[str, Any]) -> datetime | None:
    """Date a legacy hour checkpoint, preserving overdue manual Evening Sells."""
    sell_time_raw = restore.get("timestamp")
    sell_time = dt_util.parse_datetime(str(sell_time_raw)) if sell_time_raw else None
    if sell_time is None:
        return None

    sell_time_local = dt_util.as_local(sell_time)
    restore_hour = int(restore.get("restore_hour", 0))
    restore_date = sell_time_local.date()
    evening_daytime_checkpoint = (
        restore.get("sell_type") == "evening" and 12 <= restore_hour <= 22
    )
    if not evening_daytime_checkpoint and restore_hour <= sell_time_local.hour:
        restore_date += timedelta(days=1)
    return datetime.combine(
        restore_date,
        datetime.min.time().replace(hour=restore_hour),
        tzinfo=sell_time_local.tzinfo,
    ) + timedelta(seconds=1)


async def _async_handle_sell_restore_locked(
    hass: HomeAssistant,
    entry: ConfigEntry,
    sell_type: str,
) -> bool:
    """Restore inverter state while the shared per-entry lock is held."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    restore = entry_data.get("sell_restore")
    store: Store[dict[str, Any]] = Store(
        hass,
        STORAGE_VERSION_SELL_RESTORE,
        f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
    )

    if not restore:
        restore = await store.async_load()

    if not restore or restore.get("sell_type") != sell_type:
        return False

    _LOGGER.info("Restoring inverter state after %s sell", sell_type)
    integration_context = Context()
    work_mode_entity = entry.data.get(CONF_WORK_MODE_ENTITY)

    async with active_decision_audit(
        hass, entry, trigger=f"scheduler:{sell_type}_sell_restore"
    ) as audit:
        if restore.get("work_mode"):
            work_mode = restore["work_mode"]
        else:
            work_mode = WORK_MODE_ZERO_EXPORT_TO_LOAD

        await set_work_mode(
            hass,
            str(work_mode_entity) if work_mode_entity else None,
            str(work_mode),
            entry=entry,
            logger=_LOGGER,
            context=integration_context,
        )

        restore_prog_soc_entity = restore.get("prog_soc_entity")
        prog_soc_entity: str | None
        if restore_prog_soc_entity:
            prog_soc_entity = str(restore_prog_soc_entity)
        elif sell_type == "evening":
            prog_soc_entity = entry.data.get(CONF_PROG5_SOC_ENTITY)
        else:
            prog_soc_entity = entry.data.get(CONF_PROG3_SOC_ENTITY)

        if restore.get("prog_soc_value") is not None:
            prog_soc_value = restore["prog_soc_value"]
        else:
            prog_soc_value = 11

        skip_prog_soc = bool(
            restore.get("skip_prog_soc") or restore.get("completion_owns_prog_soc")
        )
        if sell_type == "evening" and restore.get("restore_at"):
            completion_at = program_completion_at(
                hass, entry, str(prog_soc_entity or restore_prog_soc_entity or "")
            )
            if completion_at is not None:
                skip_prog_soc = skip_prog_soc or dt_util.as_utc(
                    completion_at
                ) <= dt_util.as_utc(dt_util.now())
        if (
            prog_soc_entity is not None
            and prog_soc_value is not None
            and not skip_prog_soc
        ):
            await set_program_soc(
                hass,
                str(prog_soc_entity),
                float(prog_soc_value),
                entry=entry,
                logger=_LOGGER,
                context=integration_context,
            )

        regulator = restore.get("regulator")
        if isinstance(regulator, dict):
            kind = regulator.get("kind")
            entity_id = regulator.get("entity_id")
            value = regulator.get("value")
            record_step(
                "sell_restore_regulator",
                kind="restore",
                inputs={"kind": kind, "entity_id": entity_id, "value": value},
                result="requested",
            )
            if kind == "discharge_current":
                assert value is not None
                await set_discharge_current(
                    hass,
                    str(entity_id) if entity_id else None,
                    float(value),
                    entry=entry,
                    logger=_LOGGER,
                    context=integration_context,
                )
            elif kind == "export_power":
                assert value is not None
                await set_export_power(
                    hass,
                    str(entity_id) if entity_id else None,
                    float(value),
                    entry=entry,
                    logger=_LOGGER,
                    context=integration_context,
                )
        else:
            export_power_entity = entry.data.get(CONF_EXPORT_POWER_ENTITY)
            max_export_power = float(
                entry.data.get(
                    CONF_MAX_EXPORT_POWER,
                    entry.data.get("inverter_max_power", DEFAULT_MAX_EXPORT_POWER),
                )
            )
            if export_power_entity:
                await set_export_power(
                    hass,
                    str(export_power_entity),
                    max_export_power,
                    entry=entry,
                    logger=_LOGGER,
                    context=integration_context,
                )

        emit_decision_dump(
            _LOGGER,
            audit,
            {
                "scenario": f"{sell_type.title()} Peak Sell Restore",
                "action_type": "sell_restore",
                "summary": "Restored inverter settings after sell window",
            },
        )

    entry_data.pop("sell_restore", None)
    await store.async_remove()
    return True


async def async_update_sell_restore_checkpoint(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    restore_at: datetime,
) -> None:
    """Update the next restore checkpoint without changing the active baseline."""
    async with morning_charge_lock(hass, entry):
        await _async_update_sell_restore_checkpoint_locked(
            hass, entry, restore_at=restore_at
        )


async def _async_update_sell_restore_checkpoint_locked(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    restore_at: datetime,
) -> None:
    """Persist a restore checkpoint while the shared per-entry lock is held."""
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    restore = entry_data.get("sell_restore")
    if not isinstance(restore, dict):
        store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION_SELL_RESTORE,
            f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
        )
        restore = await store.async_load()
    if not isinstance(restore, dict):
        return
    updated = dict(restore)
    updated["restore_at"] = restore_at.isoformat()
    updated["restore_hour"] = dt_util.as_local(restore_at).hour
    entry_data["sell_restore"] = updated
    store = Store(
        hass,
        STORAGE_VERSION_SELL_RESTORE,
        f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
    )
    await store.async_save(updated)


async def async_reconcile_sell_restore_checkpoint(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    restore_at: datetime,
    expected_sell_window_end: datetime | None = None,
    expected_generation: int | None = None,
) -> bool:
    """Persist a checkpoint and atomically restore it if it is already due.

    If an expected executing-hour end is supplied, ignore work queued for a
    session that has since advanced to another sell window.
    """
    async with morning_charge_lock(hass, entry):
        entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
        if (
            expected_generation is not None
            and entry_data.get("sell_restore_schedule_generation")
            != expected_generation
        ):
            return False
        if expected_sell_window_end is not None:
            active_restore = entry_data.get("sell_restore")
            if not isinstance(active_restore, dict):
                store: Store[dict[str, Any]] = Store(
                    hass,
                    STORAGE_VERSION_SELL_RESTORE,
                    f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
                )
                active_restore = await store.async_load()
                if isinstance(active_restore, dict):
                    entry_data["sell_restore"] = active_restore
            current_end_raw = (
                active_restore.get("sell_window_end")
                if isinstance(active_restore, dict)
                else None
            )
            current_end = (
                dt_util.parse_datetime(str(current_end_raw))
                if current_end_raw
                else None
            )
            if (
                not isinstance(active_restore, dict)
                or active_restore.get("sell_type") != "evening"
                or current_end is None
                or dt_util.as_utc(current_end)
                != dt_util.as_utc(expected_sell_window_end)
            ):
                return False
        await _async_update_sell_restore_checkpoint_locked(
            hass, entry, restore_at=restore_at
        )
        if (
            expected_generation is not None
            and entry_data.get("sell_restore_schedule_generation")
            != expected_generation
        ):
            return False
        if dt_util.as_utc(restore_at) > dt_util.as_utc(dt_util.now()):
            return False
        return await _async_handle_sell_restore_locked(hass, entry, "evening")


async def async_check_pending_sell_restore(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Check pending restore data after startup and run overdue restore."""
    async with morning_charge_lock(hass, entry):
        await _async_check_pending_sell_restore_locked(hass, entry)


async def _async_check_pending_sell_restore_locked(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Recover a pending checkpoint while the shared per-entry lock is held."""
    store: Store[dict[str, Any]] = Store(
        hass,
        STORAGE_VERSION_SELL_RESTORE,
        f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
    )
    data = await store.async_load()
    if not data:
        return

    now = dt_util.as_local(dt_util.utcnow())
    restore_at_raw = data.get("restore_at")
    restore_at = dt_util.parse_datetime(str(restore_at_raw)) if restore_at_raw else None
    restore_hour = int(data.get("restore_hour", 0))
    sell_time_raw = data.get("timestamp")
    sell_time = dt_util.parse_datetime(str(sell_time_raw)) if sell_time_raw else None

    if restore_at is None:
        restore_at = _legacy_restore_at(data)
        if restore_at is not None:
            data["restore_at"] = restore_at.isoformat()
            await store.async_save(data)

    overdue = (
        dt_util.as_utc(now) >= dt_util.as_utc(restore_at)
        if restore_at is not None
        else bool(
            sell_time
            and (
                now.date() > sell_time.date()
                or (now.date() == sell_time.date() and now.hour >= restore_hour)
            )
        )
    )
    if overdue:
        _LOGGER.info(
            "Startup: executing overdue sell restore for %s", data.get("sell_type")
        )
        await _async_handle_sell_restore_locked(hass, entry, str(data.get("sell_type")))
        return

    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})["sell_restore"] = (
        data
    )


async def async_load_pending_sell_restore(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Load persisted sell state before charge completions can relinquish ownership."""
    async with morning_charge_lock(hass, entry):
        await _async_load_pending_sell_restore_locked(hass, entry)


async def _async_load_pending_sell_restore_locked(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Load persisted sell state while the shared per-entry lock is held."""
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    if isinstance(entry_data.get("sell_restore"), dict):
        return
    store: Store[dict[str, Any]] = Store(
        hass,
        STORAGE_VERSION_SELL_RESTORE,
        f"{STORAGE_KEY_SELL_RESTORE}.{entry.entry_id}",
    )
    data = await store.async_load()
    if isinstance(data, dict):
        entry_data["sell_restore"] = data

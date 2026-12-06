"""Tests for Energy Optimizer config entry migrations."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from custom_components.energy_optimizer import async_migrate_entry
from custom_components.energy_optimizer.const import DOMAIN


def _migration_context(
    *,
    version: int,
    registry_entities: dict[tuple[str, str, str], str] | None = None,
) -> tuple[MagicMock, SimpleNamespace, MagicMock]:
    registry = MagicMock()
    registered_entity_ids = set((registry_entities or {}).values())
    registry.async_get_entity_id.side_effect = lambda *key: (
        registry_entities or {}
    ).get(key)

    def generate_entity_id(domain: str, suggested_object_id: str) -> str:
        entity_id = f"{domain}.{suggested_object_id}"
        suffix = 2
        while entity_id in registered_entity_ids:
            entity_id = f"{domain}.{suggested_object_id}_{suffix}"
            suffix += 1
        return entity_id

    registry.async_generate_entity_id.side_effect = generate_entity_id

    hass = MagicMock()
    entry_data: dict = {}
    entry = SimpleNamespace(entry_id="entry-1", version=version, data=entry_data)

    def update_entry(
        config_entry, *, data: dict | None = None, version: int | None = None
    ):
        if version is not None:
            config_entry.version = version
        if data is not None:
            config_entry.data = data

    hass.config_entries.async_update_entry.side_effect = update_entry
    return hass, entry, registry


@pytest.mark.asyncio
async def test_migrate_consume_window_entities_with_legacy_default_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(
        version=2,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window",
            ): "sensor.energy_optimizer_midday_sell_window",
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window_tomorrow",
            ): "sensor.energy_optimizer_midday_sell_window_tomorrow",
        },
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_update_entity.call_args_list == [
        call(
            "sensor.energy_optimizer_midday_sell_window",
            new_entity_id="sensor.energy_optimizer_consume_window",
            new_unique_id="entry-1_consume_window",
        ),
        call(
            "sensor.energy_optimizer_midday_sell_window_tomorrow",
            new_entity_id="sensor.energy_optimizer_consume_window_tomorrow",
            new_unique_id="entry-1_consume_window_tomorrow",
        ),
    ]
    hass.config_entries.async_update_entry.assert_any_call(entry, version=3)
    hass.config_entries.async_update_entry.assert_any_call(entry, version=4)


@pytest.mark.asyncio
async def test_migration_retains_customized_entity_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(
        version=2,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window",
            ): "sensor.customized_today",
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window_tomorrow",
            ): "sensor.customized_tomorrow",
        },
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_update_entity.call_args_list == [
        call(
            "sensor.customized_today",
            new_unique_id="entry-1_consume_window",
        ),
        call(
            "sensor.customized_tomorrow",
            new_unique_id="entry-1_consume_window_tomorrow",
        ),
    ]
    registry.async_generate_entity_id.assert_not_called()


@pytest.mark.asyncio
async def test_migration_uses_available_entity_id_when_default_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(
        version=2,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window",
            ): "sensor.energy_optimizer_midday_sell_window",
            (
                "sensor",
                DOMAIN,
                "other-entry_consume_window",
            ): "sensor.energy_optimizer_consume_window",
        },
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    registry.async_generate_entity_id.assert_called_once_with(
        "sensor",
        "energy_optimizer_consume_window",
    )
    registry.async_update_entity.assert_called_once_with(
        "sensor.energy_optimizer_midday_sell_window",
        new_entity_id="sensor.energy_optimizer_consume_window_2",
        new_unique_id="entry-1_consume_window",
    )


@pytest.mark.asyncio
async def test_migration_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    hass, entry, registry = _migration_context(
        version=2,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_midday_sell_window",
            ): "sensor.energy_optimizer_midday_sell_window",
        },
    )
    async_get = MagicMock(return_value=registry)
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        async_get,
    )

    assert await async_migrate_entry(hass, entry)
    assert await async_migrate_entry(hass, entry)

    async_get.assert_called_once_with(hass)
    registry.async_update_entity.assert_called_once()
    hass.config_entries.async_update_entry.assert_any_call(entry, version=3)
    hass.config_entries.async_update_entry.assert_any_call(entry, version=4)
    hass.config_entries.async_update_entry.assert_any_call(entry, version=5)
    assert entry.version == 8


@pytest.mark.asyncio
async def test_migration_tolerates_entry_without_old_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=2)
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    registry.async_update_entity.assert_not_called()
    hass.config_entries.async_update_entry.assert_any_call(entry, version=3)
    hass.config_entries.async_update_entry.assert_any_call(entry, version=4)
    hass.config_entries.async_update_entry.assert_any_call(entry, version=5)
    assert entry.version == 8


@pytest.mark.asyncio
async def test_max_sell_energy_key_removed_on_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=3)
    entry.data["max_sell_energy"] = 3.5
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert "max_sell_energy" not in entry.data
    registry.async_update_entity.assert_not_called()


@pytest.mark.asyncio
async def test_new_entry_v8_does_not_run_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, _ = _migration_context(version=8)
    async_get = MagicMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        async_get,
    )

    assert await async_migrate_entry(hass, entry)

    async_get.assert_not_called()
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_v4_to_v5_renames_charge_current_entity_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=4)
    entry.data["charge_current_entity"] = "number.charge_current"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert "charge_current_entity" not in entry.data
    assert entry.data["grid_charge_current_entity"] == "number.charge_current"
    registry.async_update_entity.assert_not_called()


@pytest.mark.asyncio
async def test_v4_without_old_key_only_bumps_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=4)
    entry.data["work_mode_entity"] = "select.mode"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert "charge_current_entity" not in entry.data
    assert "grid_charge_current_entity" not in entry.data
    assert entry.data["work_mode_entity"] == "select.mode"


@pytest.mark.asyncio
async def test_v5_to_v6_renames_max_charge_current_entity_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=5)
    entry.data["max_charge_current_entity"] = "number.max_charge_current"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert "max_charge_current_entity" not in entry.data
    assert entry.data["charge_current_entity"] == "number.max_charge_current"


@pytest.mark.asyncio
async def test_v5_without_old_key_only_bumps_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(version=5)
    entry.data["work_mode_entity"] = "select.mode"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert "charge_current_entity" not in entry.data
    assert "grid_charge_current_entity" not in entry.data
    assert entry.data["work_mode_entity"] == "select.mode"


@pytest.mark.asyncio
async def test_v4_with_both_legacy_charge_keys_migrates_to_distinct_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A v4 entry carrying both legacy keys must end with distinct grid and cap keys."""
    hass, entry, registry = _migration_context(version=4)
    entry.data["charge_current_entity"] = "number.charge_current"
    entry.data["max_charge_current_entity"] = "number.max_charge_current"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert entry.data["grid_charge_current_entity"] == "number.charge_current"
    assert entry.data["charge_current_entity"] == "number.max_charge_current"


@pytest.mark.asyncio
async def test_v6_entry_only_runs_buy_window_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A v6 entry must not re-run earlier key renames (regression guard)."""
    hass, entry, registry = _migration_context(version=6)
    entry.data["charge_current_entity"] = "number.max_charge_current"
    entry.data["grid_charge_current_entity"] = "number.grid_charge_current"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert entry.data["charge_current_entity"] == "number.max_charge_current"
    assert entry.data["grid_charge_current_entity"] == "number.grid_charge_current"
    versions = [
        c.kwargs["version"]
        for c in hass.config_entries.async_update_entry.call_args_list
        if "version" in c.kwargs
    ]
    assert versions == [7, 8]


@pytest.mark.asyncio
async def test_v6_to_v7_renames_buy_window_entities_with_default_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(
        version=6,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_night_buy_window_tomorrow",
            ): "sensor.energy_optimizer_night_buy_window_tomorrow",
            (
                "sensor",
                DOMAIN,
                "entry-1_day_buy_window_tomorrow",
            ): "sensor.energy_optimizer_day_buy_window_tomorrow",
        },
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_update_entity.call_args_list == [
        call(
            "sensor.energy_optimizer_night_buy_window_tomorrow",
            new_entity_id="sensor.energy_optimizer_night_buy_next_window",
            new_unique_id="entry-1_night_buy_next_window",
        ),
        call(
            "sensor.energy_optimizer_day_buy_window_tomorrow",
            new_entity_id="sensor.energy_optimizer_day_buy_next_window",
            new_unique_id="entry-1_day_buy_next_window",
        ),
    ]
    assert entry.version == 8


@pytest.mark.asyncio
async def test_v6_to_v7_keeps_customized_entity_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass, entry, registry = _migration_context(
        version=6,
        registry_entities={
            (
                "sensor",
                DOMAIN,
                "entry-1_night_buy_window_tomorrow",
            ): "sensor.my_night",
        },
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.er.async_get",
        lambda _: registry,
    )

    assert await async_migrate_entry(hass, entry)

    registry.async_update_entity.assert_called_once_with(
        "sensor.my_night",
        new_unique_id="entry-1_night_buy_next_window",
    )
    registry.async_generate_entity_id.assert_not_called()


@pytest.mark.asyncio
async def test_migrate_v7_drops_settings_the_runtime_no_longer_reads() -> None:
    hass, entry, _ = _migration_context(version=7)
    entry.data = {
        "price_sensor": "sensor.price",
        "tomorrow_price_sensor": "sensor.tomorrow_price",
        "today_load_sensor": "sensor.load_usage_daily",
        "pv_forecast_sensor": "sensor.pv_forecast",
        "battery_capacity_entity": "number.capacity",
        "sell_price_sensor": "sensor.sell_price",
        "battery_capacity_ah": 100,
    }

    assert await async_migrate_entry(hass, entry)

    assert entry.data == {
        "sell_price_sensor": "sensor.sell_price",
        "battery_capacity_ah": 100,
    }
    assert entry.version == 8


@pytest.mark.asyncio
async def test_migrate_v7_warns_when_only_legacy_price_sensor_was_set(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hass, entry, _ = _migration_context(version=7)
    entry.data = {"price_sensor": "sensor.price"}

    with caplog.at_level("WARNING"):
        assert await async_migrate_entry(hass, entry)

    assert entry.data == {}
    assert "sensor.price" in caplog.text
    assert "sell price sensor" in caplog.text


@pytest.mark.asyncio
async def test_migrate_v7_does_not_warn_when_sell_price_sensor_is_set(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hass, entry, _ = _migration_context(version=7)
    entry.data = {
        "price_sensor": "sensor.price",
        "sell_price_sensor": "sensor.sell_price",
    }

    with caplog.at_level("WARNING"):
        assert await async_migrate_entry(hass, entry)

    assert entry.data == {"sell_price_sensor": "sensor.sell_price"}
    assert caplog.text == ""


def test_config_flow_version_matches_latest_migration() -> None:
    from custom_components.energy_optimizer.config_flow import (
        EnergyOptimizerConfigFlow,
    )

    assert EnergyOptimizerConfigFlow.VERSION == 8

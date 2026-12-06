"""Tracking and diagnostic sensors for Energy Optimizer."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.helpers.restore_state import ExtraStoredData
from homeassistant.util import dt as dt_util

from ..base import EnergyOptimizerSensor

if TYPE_CHECKING:
    from ...coordinator import EnergyOptimizerCoordinator

_LOGGER = logging.getLogger(__name__)

_HISTORY_RETENTION = timedelta(days=14)
_HISTORY_MAX_BYTES = 14 * 1024
_SCENARIO_CODES = {
    "Morning Grid Charge": "mc",
    "Afternoon Grid Charge": "ac",
    "Morning Peak Sell": "ms",
    "Evening Peak Sell": "es",
}
_ACTION_CODES = {
    "charge": "c",
    "secure_energy": "e",
    "running_from_grid": "g",
    "sell": "s",
    "high_sell": "s",
    "no_action": "n",
    "sell_restore": "r",
}
_HORIZON_REASON_CODES = {
    "arbitrage": "arb",
    "day_buy_window": "db",
    "night_buy_window": "nb",
    "normal": "n",
    "pv_sufficiency": "pv",
    "static_fallback": "sf",
    "sunset_overflow": "sun",
}


class LastBalancingTimestampSensor(EnergyOptimizerSensor, RestoreSensor):
    """Sensor tracking last battery balancing timestamp."""

    _attr_name = "Last Battery Balancing"
    _attr_unique_id = "last_balancing_timestamp"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-clock"
    _attr_native_value: datetime | None = None
    _attr_extra_state_attributes: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        """Restore last state on startup."""
        await super().async_added_to_hass()

        if (last_state := await self.async_get_last_state()) is not None:
            if last_state.state not in ("unknown", "unavailable"):
                try:
                    self._attr_native_value = datetime.fromisoformat(last_state.state)
                except ValueError:
                    self._attr_native_value = None
            self._attr_extra_state_attributes = last_state.attributes or {}
            _LOGGER.info("Restored LastBalancingTimestampSensor: %s", last_state.state)

    @property
    def native_value(self) -> datetime | None:
        """Return the last balancing timestamp."""
        return self._attr_native_value

    def update_balancing_timestamp(self) -> None:
        """Update balancing timestamp to now."""
        now = dt_util.utcnow()
        self._attr_native_value = now
        self._attr_extra_state_attributes = {
            "timestamp_local": dt_util.now().isoformat(),
        }
        self.async_write_ha_state()


class OptimizationExtraStoredData(ExtraStoredData):
    """Custom ExtraStoredData for LastOptimizationSensor."""

    def __init__(
        self,
        native_value: datetime | None,
        scenario: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Initialize the stored data."""
        self.native_value = native_value
        self.scenario = scenario
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        """Return dict representation."""
        return {
            "native_value": self.native_value.isoformat()
            if self.native_value is not None
            else None,
            "scenario": self.scenario,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OptimizationExtraStoredData:
        """Restore from dict."""
        native_value = None
        if data.get("native_value"):
            native_value = datetime.fromisoformat(data["native_value"])
        return cls(
            native_value=native_value,
            scenario=data.get("scenario"),
            details=data.get("details", {}),
        )


class HistoryExtraStoredData(ExtraStoredData):
    """Custom ExtraStoredData for OptimizationHistorySensor."""

    def __init__(
        self,
        native_value: str,
        history: list[dict[str, Any]] | None = None,
    ) -> None:
        """Initialize the stored data."""
        self.native_value = native_value
        self.history = history or []

    def as_dict(self) -> dict[str, Any]:
        """Return dict representation."""
        return {
            "native_value": self.native_value,
            "history": self.history,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HistoryExtraStoredData:
        """Restore from dict."""
        history = data.get("history", [])
        if not isinstance(history, list):
            history = []
        history = [entry for entry in history if isinstance(entry, dict)]
        return cls(
            native_value=data.get("native_value", "No optimizations yet"),
            history=history,
        )


class LastOptimizationSensor(EnergyOptimizerSensor, RestoreSensor):
    """Sensor tracking last optimization run and decision."""

    _attr_name = "Last Optimization"
    _attr_unique_id = "last_optimization"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-clock"
    _attr_native_value: datetime | None = None
    _attr_extra_state_attributes: dict[str, Any] = {}
    _unrecorded_attributes = frozenset({"hourly_trace"})

    async def async_added_to_hass(self) -> None:
        """Restore last state on startup."""
        await super().async_added_to_hass()

        if (extra_data := await self.async_get_last_extra_data()) is not None:
            if isinstance(extra_data, OptimizationExtraStoredData):
                self._attr_native_value = extra_data.native_value
                if extra_data.scenario:
                    self._attr_extra_state_attributes = {
                        "scenario": extra_data.scenario,
                        **extra_data.details,
                    }
                _LOGGER.info(
                    "Restored LastOptimizationSensor: %s (scenario: %s)",
                    self._attr_native_value,
                    extra_data.scenario,
                )
            else:
                _LOGGER.warning("Unexpected extra data type for LastOptimizationSensor")

    @property
    def native_value(self) -> datetime | None:
        """Return the last optimization timestamp."""
        return self._attr_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return self._attr_extra_state_attributes

    @property
    def extra_restore_state_data(  # type: ignore[override]
        self,
    ) -> OptimizationExtraStoredData | None:
        """Return extra data to persist."""
        if self._attr_native_value is None:
            return None
        scenario = self._attr_extra_state_attributes.get("scenario")
        details = {
            k: v
            for k, v in self._attr_extra_state_attributes.items()
            if k not in ("scenario", "timestamp_local")
        }
        return OptimizationExtraStoredData(
            native_value=self._attr_native_value,
            scenario=scenario,
            details=details,
        )

    def log_optimization(self, scenario: str, details: dict[str, Any]) -> None:
        """Log an optimization run (called from service)."""
        self._attr_native_value = dt_util.utcnow()
        self._attr_extra_state_attributes = {
            "scenario": scenario,
            "timestamp_local": dt_util.now().isoformat(),
            **details,
        }
        self.async_write_ha_state()
        _LOGGER.debug("Logged optimization: %s - %s", scenario, details)


class ScheduledActionsSensor(EnergyOptimizerSensor):
    """Diagnostic sensor exposing today's scheduled actions."""

    _attr_translation_key = "scheduled_actions"
    _attr_unique_id = "scheduled_actions"
    _attr_icon = "mdi:calendar-clock"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_value = 0
    _unrecorded_attributes = frozenset({"actions", "next_action"})

    def __init__(
        self,
        coordinator: EnergyOptimizerCoordinator,
        config_entry: ConfigEntry,
        config: dict[str, Any],
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, config_entry, config)
        self._attr_extra_state_attributes: dict[str, Any] = {
            "date": dt_util.now().date().isoformat(),
            "timezone": str(dt_util.now().tzinfo),
            "generated_at": dt_util.now().isoformat(),
            "next_action": None,
            "actions": [],
            "summary": {
                "count": 0,
                "fixed_count": 0,
                "dynamic_count": 0,
                "event_driven_count": 0,
            },
        }

    @property
    def native_value(self) -> int:
        """Return the number of scheduled actions for today."""
        return int(self._attr_native_value or 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the structured daily schedule snapshot."""
        return self._attr_extra_state_attributes

    def update_schedule(self, snapshot: dict[str, Any]) -> None:
        """Store and publish a new schedule snapshot."""
        summary = snapshot.get("summary", {})
        count = summary.get("count")
        actions = snapshot.get("actions", [])
        self._attr_native_value = int(count if count is not None else len(actions))
        self._attr_extra_state_attributes = snapshot
        self.async_write_ha_state()

    def clear_schedule(self) -> None:
        """Clear the published schedule snapshot."""
        now = dt_util.now()
        self.update_schedule(
            {
                "date": now.date().isoformat(),
                "timezone": str(now.tzinfo),
                "generated_at": now.isoformat(),
                "next_action": None,
                "actions": [],
                "summary": {
                    "count": 0,
                    "fixed_count": 0,
                    "dynamic_count": 0,
                    "event_driven_count": 0,
                },
            }
        )


class PvForecastCompensationSensor(EnergyOptimizerSensor, RestoreSensor):
    """Sensor storing PV forecast compensation ratio and inputs."""

    _attr_translation_key = "pv_forecast_compensation"
    _attr_unique_id = "pv_forecast_compensation"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_value: float | None = None
    _attr_extra_state_attributes: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        """Restore last state and attributes."""
        await super().async_added_to_hass()

        if (last_state := await self.async_get_last_state()) is not None:
            try:
                self._attr_native_value = float(last_state.state)
            except (ValueError, TypeError):
                self._attr_native_value = None

            restored_attrs = dict(last_state.attributes or {})
            self._attr_extra_state_attributes = {
                "forecast_yesterday_kwh": restored_attrs.get("forecast_yesterday_kwh"),
                "forecast_today_kwh": restored_attrs.get("forecast_today_kwh"),
                "production_yesterday_kwh": restored_attrs.get(
                    "production_yesterday_kwh"
                ),
                "production_today_kwh": restored_attrs.get("production_today_kwh"),
            }

    @property
    def native_value(self) -> float | None:
        """Return the current compensation ratio."""
        return self._attr_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        return self._attr_extra_state_attributes

    def update_compensation(
        self,
        *,
        forecast_today_kwh: float | None,
        production_today_kwh: float | None,
        forecast_yesterday_kwh: float | None,
        production_yesterday_kwh: float | None,
    ) -> None:
        """Update attributes and recompute compensation factor."""

        def _ratio(production: float | None, forecast: float | None) -> float | None:
            if production is None or forecast is None:
                return None
            if forecast <= 0 or production < 0:
                return None
            return production / forecast

        ratio_today = _ratio(production_today_kwh, forecast_today_kwh)
        ratio_yesterday = _ratio(production_yesterday_kwh, forecast_yesterday_kwh)

        if ratio_today is not None and ratio_yesterday is not None:
            factor = (ratio_yesterday + ratio_today * 2.0) / 3.0
        elif ratio_today is not None:
            factor = ratio_today
        elif ratio_yesterday is not None:
            factor = ratio_yesterday
        else:
            factor = None

        if factor is not None and factor > 1:
            factor = 1 + factor * 0.1

        self._attr_native_value = round(factor, 4) if factor is not None else None
        self._attr_extra_state_attributes = {
            "forecast_yesterday_kwh": (
                round(forecast_yesterday_kwh, 2)
                if forecast_yesterday_kwh is not None
                else None
            ),
            "forecast_today_kwh": (
                round(forecast_today_kwh, 2) if forecast_today_kwh is not None else None
            ),
            "production_yesterday_kwh": (
                round(production_yesterday_kwh, 2)
                if production_yesterday_kwh is not None
                else None
            ),
            "production_today_kwh": (
                round(production_today_kwh, 2)
                if production_today_kwh is not None
                else None
            ),
        }
        self.async_write_ha_state()


class OptimizationHistorySensor(EnergyOptimizerSensor, RestoreSensor):
    """Sensor showing recent optimization history as text."""

    _attr_name = "Optimization History"
    _attr_unique_id = "optimization_history"
    _attr_icon = "mdi:history"
    _attr_native_value: str = "No optimizations yet"
    _unrecorded_attributes = frozenset({"history"})

    def __init__(
        self,
        coordinator: EnergyOptimizerCoordinator,
        config_entry: ConfigEntry,
        config: dict[str, Any],
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, config_entry, config)
        self._history: list[dict[str, Any]] = []

    async def async_added_to_hass(self) -> None:
        """Restore history on startup."""
        await super().async_added_to_hass()

        if (extra_data := await self.async_get_last_extra_data()) is not None:
            restored_data = None
            if isinstance(extra_data, HistoryExtraStoredData):
                restored_data = extra_data
            elif hasattr(extra_data, "as_dict"):
                restored_data = HistoryExtraStoredData.from_dict(extra_data.as_dict())

            if restored_data is not None:
                self._attr_native_value = restored_data.native_value
                self._history = self._trim_history(restored_data.history)
                _LOGGER.info(
                    "Restored OptimizationHistorySensor: %d entries",
                    len(self._history),
                )
            else:
                _LOGGER.warning(
                    "Unexpected extra data type for OptimizationHistorySensor"
                )

    @property
    def native_value(self) -> str:
        """Return the most recent optimization as text."""
        return self._attr_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the optimization history."""
        return {
            "history": self._history,
        }

    @property
    def extra_restore_state_data(  # type: ignore[override]
        self,
    ) -> HistoryExtraStoredData:
        """Return extra data to persist."""
        return HistoryExtraStoredData(
            native_value=self._attr_native_value,
            history=self._history,
        )

    def add_entry(
        self,
        scenario: str,
        details: dict[str, Any],
        *,
        action_type: str | None = None,
        reason: str | None = None,
        windows: list[list[str | int | bool]] | None = None,
    ) -> None:
        """Add a compact optimization entry to the history."""
        entry: dict[str, Any] = {
            "t": dt_util.now().isoformat(),
            "s": _SCENARIO_CODES.get(scenario, "ot"),
            "a": _ACTION_CODES.get(action_type or "", "o"),
            "r": self._reason_code(reason, details),
            "w": windows or [],
        }
        if values := self._build_values(details):
            entry["v"] = values
        if metrics := self._build_metrics(details):
            entry["m"] = metrics

        self._history.insert(0, entry)
        self._history = self._trim_history(self._history)
        self._attr_native_value = f"{scenario} - {details.get('result', 'completed')}"
        self.async_write_ha_state()

    @staticmethod
    def _build_values(details: dict[str, Any]) -> dict[str, float]:
        """Return compact inverter setpoints from an outcome."""
        values = {
            compact_key: float(details[source_key])
            for compact_key, source_key in {
                "s": "target_soc",
                "c": "charge_current_a",
            }.items()
            if isinstance(details.get(source_key), (int, float))
        }
        if isinstance(export_power_w := details.get("export_power_w"), (int, float)):
            values["e"] = round(float(export_power_w) / 1000.0, 2)
        return values

    @staticmethod
    def _build_metrics(details: dict[str, Any]) -> dict[str, float]:
        """Return compact decision metrics from an outcome."""
        metric_sources = {
            "g": ("to_charge_kwh", "gap_kwh"),
            "n": ("needed_reserve_all_kwh", "needed_reserve_kwh"),
            "x": ("surplus_kwh", "selected_surplus_kwh"),
            "q": ("required_kwh",),
            "p": ("evening_price", "morning_price"),
            "b": ("arbitrage_buy_price", "buy_reference_price"),
            "m": ("arbitrage_margin",),
        }
        metrics: dict[str, float] = {}
        for compact_key, source_keys in metric_sources.items():
            for source_key in source_keys:
                value = details.get(source_key)
                if isinstance(value, (int, float)):
                    metrics[compact_key] = float(value)
                    break
        return metrics

    @staticmethod
    def _reason_code(reason: str | None, details: dict[str, Any]) -> str:
        """Return the compact reason code for an outcome."""
        if isinstance(details.get("sell_horizon_mode"), str):
            return _HORIZON_REASON_CODES.get(
                str(details["sell_horizon_mode"]),
                "other",
            )
        if reason is None:
            return "completed"
        if "balancing" in reason.lower():
            return "balancing"
        if "surplus" in reason.lower():
            return "no_surplus"
        if "sufficiency" in reason.lower():
            return "no_sufficiency"
        return "other"

    @classmethod
    def _trim_history(cls, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Retain recent entries while keeping the attribute payload bounded."""
        cutoff = dt_util.now() - _HISTORY_RETENTION
        retained = [
            entry
            for entry in history
            if (timestamp := cls._entry_timestamp(entry)) is None or timestamp >= cutoff
        ]
        while retained and cls._history_size(retained) > _HISTORY_MAX_BYTES:
            retained.pop()
        return retained

    @staticmethod
    def _entry_timestamp(entry: dict[str, Any]) -> datetime | None:
        """Return a compact or legacy entry timestamp."""
        timestamp = entry.get("t", entry.get("timestamp"))
        if not isinstance(timestamp, str):
            return None
        return dt_util.parse_datetime(timestamp)

    @staticmethod
    def _history_size(history: list[dict[str, Any]]) -> int:
        """Return the serialized byte size of the history attribute."""
        return len(
            json.dumps(
                {"history": history},
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode()
        )

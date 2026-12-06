"""Charge timing collisions on a real Home Assistant, with a clock that moves.

The mock-based suites cannot express time, so the races between Morning Charge,
Afternoon Charge, their completions and Evening Behavior are exercised here on a
real ``hass``: real services, states, storage and ``async_track_point_in_time``
timers, with the clock advanced across the collision. The inverter is a stub
``number.set_value`` service that writes the state back, so what the tests assert
is what the inverter would hold.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, time, timedelta
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.energy_optimizer.const import (
    CONF_BALANCING_INTERVAL_DAYS,
    CONF_BALANCING_PV_THRESHOLD,
    CONF_CHARGE_CURRENT_ENTITY,
    CONF_PV_FORECAST_TOMORROW,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine.morning_charge import (
    async_run_morning_charge,
)
from custom_components.energy_optimizer.market_windows import StaticMarketWindowResolver
from custom_components.energy_optimizer.scheduler.action_scheduler import (
    ActionScheduler,
)
from custom_components.energy_optimizer.service_handlers.charge_completion import (
    async_restore_charge_completions,
    async_schedule_charge_completion,
    cancel_charge_completion_listeners,
    get_charge_completion_plan,
)
from tests.conftest import MARKET_WINDOWS_NOW, market_windows, window
from tests.test_morning_running_from_grid import (
    BUY_SENSOR,
    RFG_CONFIG,
    RFG_STATES,
    _prices,
)

TZ = ZoneInfo("Europe/Warsaw")
TODAY = MARKET_WINDOWS_NOW.date()
TOMORROW = TODAY + timedelta(days=1)
ENTRY_ID = "entry-1"
CURRENT = "number.grid_charge_current"
NIGHT_START = datetime.combine(TODAY, time(22), tzinfo=TZ)

CONFIG = {
    **RFG_CONFIG,
    CONF_CHARGE_CURRENT_ENTITY: "number.max_charge_current",
    CONF_PV_FORECAST_TOMORROW: "sensor.pv_forecast",
    CONF_BALANCING_INTERVAL_DAYS: 10,
    CONF_BALANCING_PV_THRESHOLD: 20.5,
    "program4_soc_entity": "number.prog4_soc",
    "program5_soc_entity": "number.prog5_soc",
}
STATES = {
    **RFG_STATES,
    "number.max_charge_current": "0",
    "sensor.pv_forecast": "0",
}


class Inverter:
    """Stub ``number.set_value`` that keeps the written value as the state."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.writes: list[tuple[str, float]] = []
        hass.services.async_register("number", "set_value", self._set_value)
        hass.services.async_register("notify", "notify", self._notify)

    async def _set_value(self, call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        value = float(call.data["value"])
        self.writes.append((entity_id, value))
        self.hass.states.async_set(entity_id, str(value))

    async def _notify(self, call: ServiceCall) -> None:
        """The decision notice; nothing here reads it."""

    def value(self, entity_id: str) -> float:
        return float(self.hass.states.get(entity_id).state)


@pytest.fixture
async def inverter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> AsyncIterator[tuple[Inverter, MockConfigEntry]]:
    """A config entry with its runtime data, on a hass in Warsaw time."""
    await hass.config.async_set_time_zone("Europe/Warsaw")
    freezer.move_to(datetime.combine(TODAY, time(21, 59), tzinfo=TZ))
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG, entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    for entity_id, state in STATES.items():
        hass.states.async_set(entity_id, state)
    coordinator = MagicMock()
    coordinator.data = {"price_payloads": {BUY_SENSOR: {"prices": []}}}
    hass.data[DOMAIN] = {
        ENTRY_ID: {
            "last_optimization_sensor": MagicMock(),
            "optimization_history_sensor": MagicMock(),
            "coordinator": coordinator,
            "market_windows": StaticMarketWindowResolver(
                market_windows(night_buy=window(22, 6, 0.3))
            ),
        }
    }
    yield Inverter(hass), entry
    cancel_charge_completion_listeners(hass, entry)


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, to: datetime
) -> None:
    """Move the clock to ``to`` and let every timer due by then run."""
    freezer.move_to(to)
    async_fire_time_changed(hass, to)
    await hass.async_block_till_done()


async def _hold_flat_price_morning_charge(hass: HomeAssistant) -> None:
    """Run Morning Charge with a flat price: it holds Programs 6, 1, 2 and 3."""
    hass.data[DOMAIN][ENTRY_ID]["coordinator"].data = {
        "price_payloads": {BUY_SENSOR: {"prices": _prices_to_22(0.3)}}
    }
    hass.data[DOMAIN][ENTRY_ID]["market_windows"] = StaticMarketWindowResolver(
        market_windows(
            night_buy=window(22, 6, 0.3), day_buy=window(13, 15, 0.6, next_day=True)
        )
    )
    await async_run_morning_charge(hass, entry_id=ENTRY_ID, margin=1.0)


def _prices_to_22(price: float) -> list[dict[str, Any]]:
    """Hourly prices from the Demand Window start to the extended horizon end."""
    return [
        *_prices(price),
        *(
            {
                "time": datetime.combine(TOMORROW, time(hour), tzinfo=TZ).isoformat(),
                "price": price,
            }
            for hour in range(13, 22)
        ),
    ]


async def test_afternoon_completion_at_22_leaves_the_current_morning_charge_set(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    inverter: tuple[Inverter, MockConfigEntry],
) -> None:
    """21:59 -> 22:00: the Afternoon hold ends, the Morning Charge keeps charging."""
    stub, entry = inverter
    hass.states.async_set("number.prog4_soc", "60")
    hass.states.async_set("number.prog5_soc", "60")
    hass.states.async_set(CURRENT, "5")
    await async_schedule_charge_completion(
        hass,
        entry,
        charge_type="afternoon",
        complete_at=NIGHT_START,
        window_start=NIGHT_START - timedelta(hours=10),
        window_end=NIGHT_START,
        restore_targets={"number.prog4_soc": 40.0, "number.prog5_soc": 12.0},
    )

    # Higher Night Buy price than the Demand Window: Morning Charge charges.
    hass.data[DOMAIN][ENTRY_ID]["coordinator"].data = {
        "price_payloads": {BUY_SENSOR: {"prices": _prices(0.9)}}
    }
    await async_run_morning_charge(hass, entry_id=ENTRY_ID, margin=1.0)
    morning_current = stub.value(CURRENT)
    assert morning_current > 0
    assert get_charge_completion_plan(hass, entry, "afternoon")[
        "charge_current_released"
    ]

    await _advance(hass, freezer, NIGHT_START)

    assert stub.value("number.prog4_soc") == 40
    assert stub.value("number.prog5_soc") == 12
    assert stub.value(CURRENT) == morning_current
    assert get_charge_completion_plan(hass, entry, "afternoon") is None


async def test_afternoon_completion_alone_stops_the_grid_charge(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    inverter: tuple[Inverter, MockConfigEntry],
) -> None:
    """Without a later Morning Charge, the same completion zeroes the current."""
    stub, entry = inverter
    hass.states.async_set("number.prog4_soc", "60")
    hass.states.async_set("number.prog5_soc", "60")
    hass.states.async_set(CURRENT, "5")
    await async_schedule_charge_completion(
        hass,
        entry,
        charge_type="afternoon",
        complete_at=NIGHT_START,
        window_start=NIGHT_START - timedelta(hours=10),
        window_end=NIGHT_START,
        restore_targets={"number.prog4_soc": 40.0, "number.prog5_soc": 12.0},
    )

    await _advance(hass, freezer, NIGHT_START)

    assert stub.value(CURRENT) == 0
    assert stub.value("number.prog4_soc") == 40


async def test_extended_morning_hold_completes_before_evening_behavior_writes(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    inverter: tuple[Inverter, MockConfigEntry],
) -> None:
    """21:59:00 completion returns Programs 6, 1, 2; 21:59:01 Evening Behavior owns them."""
    stub, entry = inverter
    freezer.move_to(NIGHT_START + timedelta(seconds=5))
    await _hold_flat_price_morning_charge(hass)
    plan = get_charge_completion_plan(hass, entry, "morning")
    complete_at = datetime.combine(TOMORROW, time(21, 59), tzinfo=TZ)
    assert plan["complete_at"] == complete_at.isoformat()
    assert stub.value("number.prog6_soc") == 20
    held = len(stub.writes)

    await _advance(hass, freezer, complete_at - timedelta(seconds=1))
    assert len(stub.writes) == held
    assert get_charge_completion_plan(hass, entry, "morning") is not None

    await _advance(hass, freezer, complete_at)
    assert get_charge_completion_plan(hass, entry, "morning") is None
    completion_writes = stub.writes[held:]
    assert {entity for entity, _ in completion_writes} >= {
        "number.prog6_soc",
        "number.prog1_soc",
        "number.prog2_soc",
    }
    assert all(
        value == 10 for entity, value in completion_writes if entity.endswith("_soc")
    )

    # The scheduler's own 21:59:01 listener runs Evening Behavior.
    scheduler = ActionScheduler(hass, entry, hass.data[DOMAIN][ENTRY_ID]["coordinator"])
    scheduler.start()
    try:
        await _advance(hass, freezer, complete_at + timedelta(seconds=1))
        await hass.async_block_till_done(wait_background_tasks=True)
    finally:
        scheduler.stop()

    program_socs = ("number.prog6_soc", "number.prog1_soc", "number.prog2_soc")
    soc_writes = [
        (entity, value)
        for entity, value in stub.writes[held:]
        if entity in program_socs
    ]
    # Completion returns the three programs first; Evening Behavior writes after.
    assert [entity for entity, _ in soc_writes[:3]] == list(program_socs)
    assert all(value == 10 for _, value in soc_writes[:3])
    evening = soc_writes[3:]
    assert {entity for entity, _ in evening} == set(program_socs)
    # The last write to each program is Evening Behavior's, and it is what is held.
    for entity in program_socs:
        assert stub.value(entity) == [v for e, v in evening if e == entity][-1]


async def test_persisted_completion_plan_is_restored_after_a_restart(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    inverter: tuple[Inverter, MockConfigEntry],
    hass_storage: dict[str, Any],
) -> None:
    """A hold written before a restart still completes at its planned time."""
    stub, entry = inverter
    freezer.move_to(NIGHT_START + timedelta(seconds=5))
    await _hold_flat_price_morning_charge(hass)
    complete_at = datetime.combine(TOMORROW, time(21, 59), tzinfo=TZ)
    stored = hass_storage[f"energy_optimizer.charge_completion.{ENTRY_ID}.morning"]
    assert stored["data"]["complete_at"] == complete_at.isoformat()

    # Restart: the runtime registries and timers are gone, the store stays.
    cancel_charge_completion_listeners(hass, entry)
    entry_data = hass.data[DOMAIN][ENTRY_ID]
    entry_data.pop("charge_completion_plans")
    entry_data.pop("morning_charge_lock")
    assert get_charge_completion_plan(hass, entry, "morning") is None
    held = len(stub.writes)

    await async_restore_charge_completions(hass, entry)

    assert get_charge_completion_plan(hass, entry, "morning") is not None
    assert len(stub.writes) == held
    await _advance(hass, freezer, complete_at)
    assert stub.value("number.prog6_soc") == 10
    assert stub.value("number.prog3_soc") == 10
    assert get_charge_completion_plan(hass, entry, "morning") is None

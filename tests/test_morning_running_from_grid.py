"""Morning Charge runs the house from the grid when buying does not pay (ADR 0005)."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.energy_optimizer.calculations.price_windows import (
    average_buy_price_between,
)
from custom_components.energy_optimizer.const import (
    CONF_BATTERY_EFFICIENCY,
    CONF_BUY_PRICE_SENSOR,
    CONF_PROG3_SOC_ENTITY,
    CONF_PROG3_TIME_START_ENTITY,
    CONF_PROG4_SOC_ENTITY,
    CONF_PROG4_TIME_START_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    CONF_PROG5_TIME_START_ENTITY,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine.common import (
    resolve_demand_price_gate,
)
from custom_components.energy_optimizer.decision_engine.morning_charge import (
    async_run_morning_charge,
)
from tests.conftest import MARKET_WINDOWS_NOW, market_windows, window
from tests.test_morning_charge_program_set import CONFIG, STATES, _hass, _writes

pytestmark = pytest.mark.enable_socket

BUY_SENSOR = "sensor.buy_price"
TZ = MARKET_WINDOWS_NOW.tzinfo
TOMORROW = MARKET_WINDOWS_NOW.date() + timedelta(days=1)
DEMAND_START = datetime.combine(TOMORROW, time(6), tzinfo=TZ)
DEMAND_END = datetime.combine(TOMORROW, time(13), tzinfo=TZ)

RFG_CONFIG = {
    **CONFIG,
    CONF_BUY_PRICE_SENSOR: BUY_SENSOR,
    CONF_PROG3_SOC_ENTITY: "number.prog3_soc",
    CONF_PROG3_TIME_START_ENTITY: "time.prog3_start",
    CONF_PROG4_SOC_ENTITY: "number.prog4_soc",
    CONF_PROG4_TIME_START_ENTITY: "time.prog4_start",
    CONF_PROG5_SOC_ENTITY: "number.prog5_soc",
    CONF_PROG5_TIME_START_ENTITY: "time.prog5_start",
}
RFG_STATES = {
    **STATES,
    "number.prog3_soc": "10",
    "time.prog3_start": "06:00:00",
    "number.prog4_soc": "10",
    "time.prog4_start": "13:00:00",
    "number.prog5_soc": "10",
    "time.prog5_start": "15:00:00",
}


def _prices(demand_price: float, *, skip_hour: int | None = None) -> list[dict]:
    """Hourly buy prices over the Demand Window, 06:00-13:00 tomorrow."""
    return [
        {
            "time": datetime.combine(TOMORROW, time(hour), tzinfo=TZ).isoformat(),
            "price": demand_price,
        }
        for hour in range(6, 13)
        if hour != skip_hour
    ]


def _setup(
    prices: list[dict] | None,
    *,
    efficiency: float = 100,
    night_price: float = 0.6,
    states: dict[str, str] | None = None,
) -> MagicMock:
    hass = _hass(
        {**RFG_STATES, **(states or {})},
        market_windows(night_buy=window(22, 6, night_price)),
        {**RFG_CONFIG, CONF_BATTERY_EFFICIENCY: efficiency},
    )
    coordinator = MagicMock()
    coordinator.data = {"price_payloads": {BUY_SENSOR: {"prices": prices or []}}}
    hass.data[DOMAIN]["entry-1"]["coordinator"] = coordinator
    return hass


def _soc_writes(hass: MagicMock) -> list[tuple[str, object]]:
    return [(w[1], w[2]) for w in _writes(hass) if w[1].endswith("_soc")]


def _action_type(hass: MagicMock) -> str:
    history = hass.data[DOMAIN]["entry-1"]["optimization_history_sensor"]
    return history.add_entry.call_args.kwargs["action_type"]


@pytest.fixture(autouse=True)
def schedule_completion(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    module = "custom_components.energy_optimizer.decision_engine.morning_charge"
    schedule = AsyncMock()
    monkeypatch.setattr(f"{module}.async_schedule_charge_completion", schedule)
    monkeypatch.setattr(f"{module}.async_clear_charge_completion", AsyncMock())
    monkeypatch.setattr(
        f"{module}.async_load_charge_completion_plan", AsyncMock(return_value=None)
    )
    return schedule


@pytest.mark.asyncio
async def test_flat_price_freezes_every_program_up_to_the_demand_window_end(
    schedule_completion: AsyncMock,
) -> None:
    """Night 0.60 and demand 0.60: no purchase, programs 6, 1, 2 and 3 hold SOC 20."""
    hass = _setup(_prices(0.6))

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _soc_writes(hass) == [
        ("number.prog6_soc", 20.0),
        ("number.prog1_soc", 20.0),
        ("number.prog2_soc", 20.0),
        ("number.prog3_soc", 20.0),
    ]
    # A grid charge started by an earlier run today is stopped.
    assert [w[2] for w in _writes(hass) if w[1] == "number.grid_charge_current"] == [0]
    assert _action_type(hass) == "running_from_grid"
    plan = schedule_completion.call_args.kwargs
    assert plan["complete_at"] == DEMAND_END
    assert plan["running_from_grid"] is True
    assert plan["restore_targets"] == {
        "number.prog6_soc": 10.0,
        "number.prog1_soc": 10.0,
        "number.prog2_soc": 10.0,
        "number.prog3_soc": 10.0,
    }


@pytest.mark.asyncio
async def test_higher_demand_price_charges_as_before() -> None:
    hass = _setup(_prices(0.9))

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    writes = _soc_writes(hass)
    assert [entity for entity, _ in writes] == [
        "number.prog6_soc",
        "number.prog1_soc",
        "number.prog2_soc",
    ]
    assert all(value > 20 for _, value in writes)
    assert _action_type(hass) == "charge"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("demand_price", "action_type"),
    [(0.70, "running_from_grid"), (0.80, "charge")],
)
async def test_round_trip_loss_sets_the_threshold(
    demand_price: float, action_type: str
) -> None:
    """Night 0.60 at 90 % one-way efficiency delivers at 0.741."""
    hass = _setup(_prices(demand_price), efficiency=90)

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _action_type(hass) == action_type


@pytest.mark.asyncio
@pytest.mark.parametrize("prices", [None, _prices(0.6, skip_hour=9)])
async def test_missing_demand_price_charges_as_before(
    prices: list[dict] | None,
) -> None:
    hass = _setup(prices)

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _action_type(hass) == "charge"


@pytest.mark.asyncio
async def test_flat_price_without_an_energy_gap_holds_nothing() -> None:
    """A battery that covers the demand is left to the existing behaviour."""
    hass = _setup(
        _prices(0.6), states={"sensor.battery_soc": "100", "sensor.daily_load": "2.4"}
    )

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert "number.prog3_soc" not in [entity for entity, _ in _soc_writes(hass)]
    assert _action_type(hass) != "running_from_grid"


@pytest.mark.asyncio
async def test_flat_price_charges_when_a_program_cannot_be_held() -> None:
    """Program 3 is unreadable, so the battery would drain there: charge as before."""
    hass = _setup(_prices(0.6), states={"number.prog3_soc": "unavailable"})

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    writes = _soc_writes(hass)
    assert [entity for entity, _ in writes] == [
        "number.prog6_soc",
        "number.prog1_soc",
        "number.prog2_soc",
    ]
    assert all(value > 20 for _, value in writes)
    assert _action_type(hass) == "charge"


@pytest.mark.asyncio
async def test_flat_price_charges_when_a_program_start_cannot_be_read() -> None:
    """Program 3 would hide inside Program 2's interval and never be held."""
    hass = _setup(_prices(0.6), states={"time.prog3_start": "unavailable"})

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert "number.prog3_soc" not in [entity for entity, _ in _soc_writes(hass)]
    assert _action_type(hass) == "charge"


@pytest.mark.asyncio
async def test_held_program_already_at_the_target_keeps_its_value(
    schedule_completion: AsyncMock,
) -> None:
    """Program 3 already holds 20 %: completion must not lower it to min_soc."""
    hass = _setup(_prices(0.6), states={"number.prog3_soc": "20"})

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _action_type(hass) == "running_from_grid"
    assert schedule_completion.call_args.kwargs["restore_targets"] == {
        "number.prog6_soc": 10.0,
        "number.prog1_soc": 10.0,
        "number.prog2_soc": 10.0,
    }


def test_average_buy_price_averages_each_hour_before_the_window() -> None:
    """One hourly point and four quarter-hour points weigh the same."""
    start = DEMAND_START
    prices = [{"time": start.isoformat(), "price": 1.0}] + [
        {
            "time": (start + timedelta(hours=1, minutes=minute)).isoformat(),
            "price": 0.5,
        }
        for minute in (0, 15, 30, 45)
    ]

    assert average_buy_price_between(
        prices, start_local=start, end_local=start + timedelta(hours=2)
    ) == pytest.approx(0.75)
    assert (
        average_buy_price_between(
            prices, start_local=start, end_local=start + timedelta(hours=3)
        )
        is None
    )


def test_average_buy_price_rejects_an_hour_with_missing_quarter_hours() -> None:
    """Three of four slots could hide the expensive one."""
    start = DEMAND_START
    prices = [
        {"time": (start + timedelta(minutes=minute)).isoformat(), "price": 0.5}
        for minute in (0, 15, 30)
    ]

    assert (
        average_buy_price_between(
            prices, start_local=start, end_local=start + timedelta(hours=1)
        )
        is None
    )


@pytest.mark.asyncio
async def test_extended_horizon_hold_ends_before_evening_behavior(
    schedule_completion: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evening Behavior writes Programs 6, 1 and 2 at 21:59:01.

    Program 5 is still held by Afternoon Charge and returns to the value that
    charge recorded, not to the held one read now.
    """
    prices = [
        {
            "time": datetime.combine(TOMORROW, time(hour), tzinfo=TZ).isoformat(),
            "price": 0.3,
        }
        for hour in range(6, 22)
    ]
    hass = _hass(
        RFG_STATES,
        market_windows(
            night_buy=window(22, 6, 0.3), day_buy=window(13, 15, 0.6, next_day=True)
        ),
        RFG_CONFIG,
    )
    coordinator = MagicMock()
    coordinator.data = {"price_payloads": {BUY_SENSOR: {"prices": prices}}}
    hass.data[DOMAIN]["entry-1"]["coordinator"] = coordinator
    hass.data[DOMAIN]["entry-1"]["charge_completion_plans"] = {
        "afternoon": {"programs": [{"entity_id": "number.prog5_soc", "soc": 12}]}
    }
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge."
        "async_take_charge_current",
        AsyncMock(),
    )

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _action_type(hass) == "running_from_grid"
    plan = schedule_completion.call_args.kwargs
    assert plan["complete_at"] == datetime.combine(TOMORROW, time(21, 59), tzinfo=TZ)
    assert plan["restore_targets"]["number.prog5_soc"] == 12.0
    assert plan["restore_targets"]["number.prog4_soc"] == 10.0


@pytest.mark.asyncio
async def test_charging_takes_the_charge_current_from_afternoon_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Afternoon hold completion due at 22:00 must not stop this charge."""
    take = AsyncMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge."
        "async_take_charge_current",
        take,
    )
    hass = _setup(_prices(0.9))

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _action_type(hass) == "charge"
    assert take.await_args.args[2] == "morning"


@pytest.mark.parametrize(
    ("buy", "demand", "efficiency", "blocked"),
    [
        (0.6, 0.6, 90, True),
        (0.6, 0.741, 90, False),
        (0.6, 0.74, 90, True),
        (None, 0.6, 90, False),
        (0.6, None, 90, False),
    ],
)
def test_demand_price_gate(
    buy: float | None, demand: float | None, efficiency: float, blocked: bool
) -> None:
    assert resolve_demand_price_gate(buy, demand, efficiency)[0] is blocked


@pytest.mark.asyncio
async def test_blocked_purchase_still_buys_arbitrage_and_holds_it(
    monkeypatch: pytest.MonkeyPatch, schedule_completion: AsyncMock
) -> None:
    """Arbitrage energy is charged and kept in programs 6, 1, 2 and 3 until 13:00."""
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge"
        "._calculate_morning_arbitrage_kwh",
        lambda *_args, **_kwargs: (1.0, {"arbitrage_reason": "enabled"}),
    )
    hass = _setup(_prices(0.6))

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    writes = _soc_writes(hass)
    assert [entity for entity, _ in writes] == [
        "number.prog6_soc",
        "number.prog1_soc",
        "number.prog2_soc",
        "number.prog3_soc",
    ]
    assert len({value for _, value in writes}) == 1
    assert writes[0][1] > 20
    assert next(w[2] for w in _writes(hass) if w[1] == "number.grid_charge_current") > 0
    assert _action_type(hass) == "charge"
    assert schedule_completion.call_args.kwargs["complete_at"] == DEMAND_END

    # Every held program already at the target: the completion still has to
    # zero the charge current this run turns on.
    target = str(writes[0][1])
    schedule_completion.reset_mock()
    held = {f"number.prog{number}_soc": target for number in (6, 1, 2, 3)}
    hass = _setup(_prices(0.6), states={**RFG_STATES, **held})

    await async_run_morning_charge(hass, entry_id="entry-1", margin=1.0)

    assert _soc_writes(hass) == []
    plan = schedule_completion.call_args.kwargs
    assert plan["restore_targets"] == {}
    assert plan["complete_at"] == DEMAND_END

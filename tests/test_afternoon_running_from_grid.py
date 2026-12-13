"""Afternoon Charge holds Programs 4 and 5 when buying does not pay (ADR 0005)."""

from __future__ import annotations

import asyncio
from datetime import datetime, time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.energy_optimizer.const import (
    CONF_BUY_PRICE_SENSOR,
    CONF_GRID_CHARGE_CURRENT_ENTITY,
    CONF_PROG5_SOC_ENTITY,
    DEFAULT_MIN_SOC_PV,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine.afternoon_charge import (
    async_run_afternoon_charge,
)
from custom_components.energy_optimizer.market_windows import (
    MarketWindowSource,
    RankedMarketWindow,
    ResolvedHour,
    StaticMarketWindowResolver,
)
from custom_components.energy_optimizer.service_handlers import charge_completion
from tests.conftest import MARKET_WINDOWS_NOW, market_windows, window
from tests.test_afternoon_charge import (
    _AFTERNOON_MODULE,
    _CHARGE_BASE_MODULE,
    _forecast,
    _hass,
)
from tests.test_charge_completion import _audit, _entry, _Store
from tests.test_charge_completion import _hass as _completion_hass

pytestmark = pytest.mark.enable_socket

BUY_SENSOR = "sensor.buy_price"
TODAY = MARKET_WINDOWS_NOW.date()
TZ = MARKET_WINDOWS_NOW.tzinfo
HOLD_END = datetime.combine(TODAY, time(22), tzinfo=TZ)
# 3 kWh of evening load against 1 kWh above the floor: protection is needed.
USAGE = dict.fromkeys(range(12, 22), 0.3)


async def _run(
    demand_price: float,
    *,
    arbitrage_enabled: bool = False,
    usage: dict[int, float] = USAGE,
    prog5_state: str = "12",
    pending_plan: dict | None = None,
    prog5_write_fails: bool = False,
    prog4_rollback_fails: bool = False,
    current_write_fails: bool = False,
    morning_plan: dict | None = None,
    pv: dict[int, float] | None = None,
) -> tuple[MagicMock, AsyncMock]:
    """Run Afternoon Charge at SOC 40 with a 0.30 Day Buy Window, 12:00-14:00.

    The returned schedule mock carries `events` (the plan save and every
    control write with whether the charge lock was held) and `clear_plan`.
    """
    hass, _assist = _hass(current_soc=40.0)
    lock = asyncio.Lock()
    events: list[tuple[str, bool]] = []

    async def _call(_domain: str, _service: str, data: dict, **_kwargs) -> None:
        entity_id = data.get("entity_id")
        events.append((entity_id, lock.locked()))
        if prog5_write_fails and entity_id == "number.program5_soc":
            raise HomeAssistantError("program 5 write failed")
        if current_write_fails and entity_id == "number.charge_current":
            raise HomeAssistantError("charge current write failed")
        if (
            prog4_rollback_fails
            and entity_id == "number.program4_soc"
            and data.get("value") == 40.0
        ):
            raise HomeAssistantError("program 4 rollback failed")

    async def _save_plan(*_args, **_kwargs) -> None:
        events.append(("plan", lock.locked()))

    hass.services.async_call = AsyncMock(side_effect=_call)
    config = hass.config_entries.async_get_entry.return_value.data
    config[CONF_BUY_PRICE_SENSOR] = BUY_SENSOR
    config[CONF_PROG5_SOC_ENTITY] = "number.program5_soc"
    base_state = hass.states.get.side_effect
    hass.states.get.side_effect = lambda entity_id: (
        MagicMock(state=prog5_state, attributes={})
        if entity_id == "number.program5_soc"
        else base_state(entity_id)
    )
    coordinator = MagicMock()
    coordinator.data = {
        "price_payloads": {
            BUY_SENSOR: {
                "prices": [
                    {
                        "time": datetime.combine(
                            TODAY, time(hour), tzinfo=TZ
                        ).isoformat(),
                        "price": demand_price,
                    }
                    for hour in range(12, 22)
                ]
            }
        }
    }
    entry_data = hass.data[DOMAIN]["entry-1"]
    entry_data["coordinator"] = coordinator
    entry_data["market_windows"] = StaticMarketWindowResolver(
        market_windows(
            day_buy=window(12, 14, 0.3),
            night_buy=window(4, 6, 0.3, next_day=True),
            evening_sell=RankedMarketWindow(
                primary=window(18, 19, 1.0), secondary=None
            ),
            high_tariff_start=ResolvedHour(14, MarketWindowSource.PRICES),
        )
    )
    schedule = AsyncMock(side_effect=_save_plan)
    schedule.events = events
    schedule.clear_plan = AsyncMock()
    gate = (arbitrage_enabled, {"arbitrage_reason": "test"})
    with (
        patch(
            f"{_CHARGE_BASE_MODULE}.gather_forecasts",
            AsyncMock(return_value=_forecast(usage=usage, pv=pv)),
        ),
        patch(f"{_AFTERNOON_MODULE}.resolve_arbitrage_margin_gate", return_value=gate),
        patch(f"{_AFTERNOON_MODULE}.async_schedule_charge_completion", schedule),
        patch(
            f"{_AFTERNOON_MODULE}.async_load_charge_completion_plan",
            AsyncMock(return_value=pending_plan),
        ),
        patch(
            f"{_AFTERNOON_MODULE}.get_charge_completion_plan",
            side_effect=lambda _hass_, _entry_, charge_type: {
                "afternoon": pending_plan,
                "morning": morning_plan,
            }[charge_type],
        ),
        patch(
            f"{_AFTERNOON_MODULE}.async_clear_charge_completion",
            schedule.clear_plan,
        ),
        patch(f"{_AFTERNOON_MODULE}.afternoon_charge_lock", return_value=lock),
    ):
        await async_run_afternoon_charge(hass, entry_id="entry-1", margin=1.0)
    return hass, schedule


def _number_writes(hass: MagicMock) -> dict[str, float]:
    return {
        call.args[2]["entity_id"]: call.args[2]["value"]
        for call in hass.services.async_call.call_args_list
        if call.args[:2] == ("number", "set_value")
    }


def _action_type(hass: MagicMock) -> str:
    history = hass.data[DOMAIN]["entry-1"]["optimization_history_sensor"]
    return history.add_entry.call_args.kwargs["action_type"]


@pytest.mark.asyncio
async def test_flat_price_holds_programs_4_and_5_until_22() -> None:
    hass, schedule = await _run(0.3)

    writes = _number_writes(hass)
    assert writes["number.program4_soc"] == writes["number.program5_soc"] >= 40
    assert writes.get("number.charge_current", 0) == 0
    assert _action_type(hass) == "running_from_grid"
    plan = schedule.call_args.kwargs
    assert plan["complete_at"] == HOLD_END
    assert plan["running_from_grid"] is True
    assert plan["restore_targets"] == {
        "number.program4_soc": 40.0,
        "number.program5_soc": 12.0,
    }


@pytest.mark.asyncio
async def test_higher_demand_price_charges_program_4_only() -> None:
    hass, schedule = await _run(0.9)

    writes = _number_writes(hass)
    assert "number.program5_soc" not in writes
    assert writes["number.charge_current"] > 0
    assert _action_type(hass) == "charge"
    assert schedule.call_args.kwargs.get("restore_targets") is None


@pytest.mark.asyncio
async def test_blocked_purchase_still_buys_arbitrage_and_holds_it() -> None:
    hass, schedule = await _run(0.3, arbitrage_enabled=True)

    writes = _number_writes(hass)
    assert writes["number.charge_current"] > 0
    assert writes["number.program4_soc"] == writes["number.program5_soc"] > 40
    assert _action_type(hass) == "charge"
    assert schedule.call_args.kwargs["complete_at"] == HOLD_END


@pytest.mark.asyncio
async def test_flat_price_without_an_energy_gap_leaves_program_5_alone() -> None:
    hass, _schedule = await _run(0.3, usage={})

    assert "number.program5_soc" not in _number_writes(hass)
    assert _action_type(hass) != "running_from_grid"


@pytest.mark.asyncio
async def test_flat_price_charges_when_program_5_cannot_be_held() -> None:
    """Without Program 5 the battery would drain after Program 4: charge as before."""
    hass, schedule = await _run(0.3, prog5_state="unavailable")

    writes = _number_writes(hass)
    assert "number.program5_soc" not in writes
    assert writes["number.charge_current"] > 0
    assert _action_type(hass) == "charge"
    assert schedule.call_args.kwargs.get("restore_targets") is None


@pytest.mark.asyncio
async def test_program_5_write_failure_undoes_the_hold_and_reports_it() -> None:
    hass, schedule = await _run(0.3, arbitrage_enabled=True, prog5_write_fails=True)

    writes = _number_writes(hass)
    assert writes["number.program4_soc"] == 40.0
    assert writes["number.charge_current"] == 0
    assert _action_type(hass) == "charge_failed"
    # The plan was stored before the writes and dropped after a clean rollback.
    schedule.assert_awaited_once()
    schedule.clear_plan.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_program_4_rollback_still_stops_charging_and_keeps_the_plan() -> (
    None
):
    hass, schedule = await _run(
        0.3, arbitrage_enabled=True, prog5_write_fails=True, prog4_rollback_fails=True
    )

    assert _number_writes(hass)["number.charge_current"] == 0
    assert _action_type(hass) == "charge_failed"
    schedule.clear_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_plan_is_stored_before_the_first_write_under_the_charge_lock() -> (
    None
):
    _, schedule = await _run(0.3)

    events = schedule.events
    # Program 4's start time is a permanent setting, written first.
    order = [entity for entity, _ in events]
    assert order.index("plan") < order.index("number.program4_soc")
    assert {entity for entity, _ in events} >= {
        "number.program4_soc",
        "number.program5_soc",
    }
    assert all(locked for _, locked in events)
    assert [entity for entity, _ in events].count("plan") == 1


@pytest.mark.asyncio
async def test_failed_hold_after_a_charge_today_reinstates_the_charge_plan() -> None:
    """The earlier charge keeps its completion at the end of the Day Buy Window."""
    day_buy_end = datetime.combine(TODAY, time(14), tzinfo=TZ)
    earlier = {
        "charge_type": "afternoon",
        "complete_at": day_buy_end.isoformat(),
        "window_start": datetime.combine(TODAY, time(12), tzinfo=TZ).isoformat(),
        "window_end": day_buy_end.isoformat(),
        "window_source": "plan",
    }

    _, schedule = await _run(
        0.3, arbitrage_enabled=True, prog5_write_fails=True, pending_plan=earlier
    )

    assert schedule.await_count == 2
    reinstated = schedule.await_args.kwargs
    assert reinstated["complete_at"] == day_buy_end
    assert reinstated["restore_targets"] is None
    schedule.clear_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_current_write_after_a_charge_today_reinstates_the_charge_plan() -> (
    None
):
    """Program 4 is back, so the earlier charge keeps its own completion."""
    day_buy_end = datetime.combine(TODAY, time(14), tzinfo=TZ)
    earlier = {
        "charge_type": "afternoon",
        "complete_at": day_buy_end.isoformat(),
        "window_start": datetime.combine(TODAY, time(12), tzinfo=TZ).isoformat(),
        "window_end": day_buy_end.isoformat(),
    }

    hass, schedule = await _run(
        0.3, arbitrage_enabled=True, current_write_fails=True, pending_plan=earlier
    )

    assert _action_type(hass) == "charge_failed"
    assert schedule.await_count == 2
    assert schedule.await_args.kwargs["complete_at"] == day_buy_end


@pytest.mark.asyncio
async def test_failed_current_write_drops_a_hold_plan_with_nothing_before_it() -> None:
    _, schedule = await _run(0.3, arbitrage_enabled=True, current_write_fails=True)

    schedule.assert_awaited_once()
    schedule.clear_plan.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_current_write_keeps_the_plan_when_program_4_stays_held() -> None:
    """The Program 4 rollback failed too: the plan still has to return it."""
    _, schedule = await _run(
        0.3,
        arbitrage_enabled=True,
        current_write_fails=True,
        prog4_rollback_fails=True,
    )

    schedule.assert_awaited_once()
    schedule.clear_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_keeps_the_baselines_morning_charge_recorded() -> None:
    """Programs 4 and 5 still hold a Morning Charge target, not their own values."""
    morning = {
        "programs": [
            {"entity_id": "number.program4_soc", "soc": 20},
            {"entity_id": "number.program5_soc", "soc": 15},
        ]
    }

    _, schedule = await _run(0.3, morning_plan=morning)

    assert schedule.call_args.kwargs["restore_targets"] == {
        "number.program4_soc": 20.0,
        "number.program5_soc": 15.0,
    }


@pytest.mark.asyncio
async def test_pv_stored_above_the_held_level_supplies_the_load() -> None:
    usage = dict.fromkeys(range(12, 22), 0.3)

    hass, _schedule = await _run(0.3, usage=usage, pv={15: 1.0})

    history = hass.data[DOMAIN]["entry-1"]["optimization_history_sensor"]
    details = history.add_entry.call_args.args[1]
    # 3.0 kWh of load: 0.3 straight from PV, 0.7 from the PV stored at 15:00.
    assert details["projected_load_grid_import_kwh"] == pytest.approx(2.0)


def test_charge_and_completion_share_one_lock_for_both_charges() -> None:
    """A Morning Charge completion at the Day Buy start cannot overlap Afternoon Charge."""
    hass = _completion_hass({})
    entry = _entry({})

    assert charge_completion.afternoon_charge_lock(
        hass, entry
    ) is charge_completion.morning_charge_lock(hass, entry)


@pytest.mark.asyncio
async def test_hold_ends_at_22_in_the_simulation() -> None:
    """After 22:00 the battery supplies the load again, as it will in reality."""
    usage = dict.fromkeys(range(12, 24), 0.3)

    hass, _schedule = await _run(0.3, usage=usage)

    history = hass.data[DOMAIN]["entry-1"]["optimization_history_sensor"]
    details = history.add_entry.call_args.args[1]
    assert _action_type(hass) == "running_from_grid"
    # Ten held hours (12:00-22:00) import 0.3 kWh each; 22:00-24:00 run on battery.
    assert details["projected_load_grid_import_kwh"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_afternoon_completion_waits_for_the_charge_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(
        {
            "charge_type": "afternoon",
            "complete_at": HOLD_END.isoformat(),
            "window_start": HOLD_END.isoformat(),
            "window_end": HOLD_END.isoformat(),
            "programs": [{"entity_id": "number.p4_soc", "soc": 20}],
        }
    )
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", AsyncMock())
    monkeypatch.setattr(charge_completion, "set_charge_current", AsyncMock())
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    hass = _completion_hass({"number.p4_soc": "50"})
    entry = _entry({})

    async with charge_completion.afternoon_charge_lock(hass, entry):
        task = asyncio.ensure_future(
            charge_completion.async_handle_charge_completion(hass, entry, "afternoon")
        )
        await asyncio.sleep(0)
        assert store.removed is False
    await task

    assert store.removed is True


@pytest.mark.asyncio
async def test_charge_after_a_hold_today_still_releases_the_held_programs() -> None:
    """An earlier, blocked run held Programs 4 and 5; this run buys instead."""
    held = {
        "programs": [
            {"entity_id": "number.program4_soc", "soc": 20},
            {"entity_id": "number.program5_soc", "soc": 12},
        ]
    }

    _, schedule = await _run(0.9, pending_plan=held)

    assert schedule.call_args.kwargs["restore_targets"] == {
        "number.program4_soc": 20.0,
        "number.program5_soc": 12.0,
    }


@pytest.mark.asyncio
async def test_hold_after_a_charge_today_does_not_keep_the_charge_target() -> None:
    """Program 4 still holds the earlier charge's target, not its normal value."""
    _, schedule = await _run(0.3, pending_plan={"charge_type": "afternoon"})

    assert schedule.call_args.kwargs["restore_targets"] == {
        "number.program4_soc": min(40.0, DEFAULT_MIN_SOC_PV),
        "number.program5_soc": 12.0,
    }


@pytest.mark.asyncio
async def test_afternoon_completion_failure_is_retried_as_afternoon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(
        {
            "charge_type": "afternoon",
            "complete_at": HOLD_END.isoformat(),
            "window_start": HOLD_END.isoformat(),
            "window_end": HOLD_END.isoformat(),
            "programs": [{"entity_id": "number.p4_soc", "soc": 20}],
        }
    )
    reschedule = AsyncMock()
    audit_triggers: list[str] = []

    def _recording_audit(*args, trigger: str, **kwargs):
        audit_triggers.append(trigger)
        return _audit(*args, trigger=trigger, **kwargs)

    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        charge_completion,
        "set_program_soc",
        AsyncMock(side_effect=HomeAssistantError("inverter unavailable")),
    )
    monkeypatch.setattr(charge_completion, "set_charge_current", AsyncMock())
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _recording_audit)
    monkeypatch.setattr(
        charge_completion, "async_schedule_charge_completion", reschedule
    )

    await charge_completion.async_handle_charge_completion(
        _completion_hass({"number.p4_soc": "50"}), _entry({}), "afternoon"
    )

    assert reschedule.await_args.kwargs["charge_type"] == "afternoon"
    assert reschedule.await_args.kwargs["restore_targets"] == {"number.p4_soc": 20.0}
    assert audit_triggers == ["scheduler:afternoon_charge_completion"]


def _held_plan(**extra: object) -> dict:
    return {
        "charge_type": "afternoon",
        "complete_at": HOLD_END.isoformat(),
        "window_start": HOLD_END.isoformat(),
        "window_end": HOLD_END.isoformat(),
        "programs": [{"entity_id": "number.p4_soc", "soc": 20}],
        **extra,
    }


@pytest.mark.asyncio
async def test_taking_the_charge_current_marks_the_other_pending_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    hass = _completion_hass({})
    plan = _held_plan()
    hass.data[DOMAIN]["entry-1"]["charge_completion_plans"] = {"afternoon": plan}

    await charge_completion.async_take_charge_current(hass, _entry({}), "morning")

    assert store.saved["charge_current_released"] is True
    assert plan["charge_current_released"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("released", "zeroed"), [(True, 0), (False, 1)])
async def test_completion_leaves_a_charge_current_the_other_charge_took(
    monkeypatch: pytest.MonkeyPatch, released: bool, zeroed: int
) -> None:
    """Morning Charge started at 22:00, before this 22:00 completion ran."""
    store = _Store(_held_plan(charge_current_released=released))
    set_soc = AsyncMock()
    set_current = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", set_current)
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    hass = _completion_hass({"number.p4_soc": "50"})
    entry = _entry({CONF_GRID_CHARGE_CURRENT_ENTITY: "number.grid_charge_current"})

    await charge_completion.async_handle_charge_completion(hass, entry, "afternoon")

    assert set_current.await_count == zeroed
    assert set_soc.await_args.args[1:3] == ("number.p4_soc", 20.0)
    assert store.removed is True


@pytest.mark.asyncio
async def test_failed_completion_retry_keeps_the_released_charge_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry five minutes later must not stop the other charge either."""
    store = _Store(_held_plan(charge_current_released=True))
    reschedule = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        charge_completion,
        "set_program_soc",
        AsyncMock(side_effect=HomeAssistantError("write failed")),
    )
    monkeypatch.setattr(charge_completion, "set_charge_current", AsyncMock())
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(
        charge_completion, "async_schedule_charge_completion", reschedule
    )
    hass = _completion_hass({"number.p4_soc": "50"})

    await charge_completion.async_handle_charge_completion(
        hass, _entry({}), "afternoon"
    )

    assert reschedule.await_args.kwargs["charge_current_released"] is True


@pytest.mark.asyncio
async def test_charging_takes_the_charge_current_from_morning_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Morning Charge completion retried during the Day Buy Window must not stop it."""
    take = AsyncMock()
    monkeypatch.setattr(f"{_AFTERNOON_MODULE}.async_take_charge_current", take)

    hass, _schedule = await _run(0.9)

    assert _action_type(hass) == "charge"
    assert take.await_args.args[2] == "afternoon"


@pytest.mark.asyncio
async def test_evening_behavior_waits_for_a_charge_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold completion at 21:59:00 finishes before Evening Behavior writes."""
    from custom_components.energy_optimizer.decision_engine import evening_behavior

    run = AsyncMock()
    hass = _completion_hass({})
    entry = _entry({})
    monkeypatch.setattr(evening_behavior, "resolve_entry", lambda *_args: entry)
    monkeypatch.setattr(evening_behavior, "market_window_resolver", MagicMock())
    monkeypatch.setattr(evening_behavior, "active_decision_audit", _audit)
    monkeypatch.setattr(evening_behavior, "_async_run_evening_behavior", run)

    async with charge_completion.morning_charge_lock(hass, entry):
        task = asyncio.ensure_future(
            evening_behavior.async_run_evening_behavior(hass, entry_id="entry-1")
        )
        await asyncio.sleep(0)
        run.assert_not_awaited()
    await task

    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_afternoon_completion_returns_held_programs_to_normal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(
        {
            "charge_type": "afternoon",
            "complete_at": HOLD_END.isoformat(),
            "window_start": HOLD_END.isoformat(),
            "window_end": HOLD_END.isoformat(),
            "programs": [
                {"entity_id": "number.p4_soc", "soc": 20},
                {"entity_id": "number.p5_soc", "soc": 12},
            ],
        }
    )
    set_soc = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", AsyncMock())
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    # Evening Sell left Program 5 at its sell target, which is its normal value.
    hass = _completion_hass({"number.p4_soc": "50", "number.p5_soc": "12"})

    await charge_completion.async_handle_charge_completion(
        hass, _entry({}), "afternoon"
    )

    assert [(c.args[1], c.args[2]) for c in set_soc.await_args_list] == [
        ("number.p4_soc", 20.0)
    ]
    assert store.removed is True

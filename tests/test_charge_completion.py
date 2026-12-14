"""Focused tests for temporary charge-target completion."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, call

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.energy_optimizer.const import (
    CONF_BATTERY_SOC_SENSOR,
    CONF_GRID_CHARGE_CURRENT_ENTITY,
    CONF_MIN_SOC,
    CONF_MIN_SOC_PV,
    CONF_PROG2_SOC_ENTITY,
    CONF_PROG4_SOC_ENTITY,
    DOMAIN,
)
from custom_components.energy_optimizer.decision_engine import charge_base
from custom_components.energy_optimizer.decision_engine.afternoon_charge import (
    AfternoonChargeStrategy,
)
from custom_components.energy_optimizer.decision_engine.common import (
    BatteryConfig,
    build_no_action_outcome,
    handle_no_action_soc_update,
)
from custom_components.energy_optimizer.decision_engine.morning_charge import (
    MorningChargeStrategy,
    _ProgramTarget,
)
from custom_components.energy_optimizer.market_windows import default_market_windows
from custom_components.energy_optimizer.service_handlers import charge_completion

pytestmark = pytest.mark.enable_socket


class _Store:
    """Small async store double."""

    def __init__(self, data=None) -> None:
        self.data = data
        self.saved = None
        self.removed = False

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        self.data = data
        self.saved = data

    async def async_remove(self) -> None:
        self.data = None
        self.removed = True


def _entry(data: dict[str, object]) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.domain = DOMAIN
    entry.data = data
    return entry


def _hass(states: dict[str, str]) -> MagicMock:
    hass = MagicMock()
    hass.states.get.side_effect = lambda entity_id: (
        MagicMock(state=states[entity_id]) if entity_id in states else None
    )
    hass.data = {DOMAIN: {"entry-1": {}}}
    hass.bus.async_fire = MagicMock()
    return hass


@asynccontextmanager
async def _audit(*_args, **_kwargs):
    yield MagicMock()


def _completion_store(charge_type: str) -> _Store:
    """Return a small persisted completion plan."""
    now = dt_util.now()
    return _Store(
        {
            "charge_type": charge_type,
            "complete_at": now.isoformat(),
            "window_start": (now - timedelta(hours=2)).isoformat(),
            "window_end": now.isoformat(),
        }
    )


@pytest.mark.asyncio
async def test_soc_only_no_action_update_reports_the_floor_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-action decision still reports the SOC write it made (#39)."""
    outcome = build_no_action_outcome(
        scenario="Morning Grid Charge",
        reason="reserve sufficient",
        current_soc=80,
        reserve_kwh=1,
        required_kwh=1,
        pv_forecast_kwh=0,
    )
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.common.set_program_soc",
        set_soc,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.common.log_decision_unified",
        log_outcome,
    )

    changed = await handle_no_action_soc_update(
        MagicMock(),
        _entry({}),
        integration_context=Context(),
        prog_soc_entity="number.program2_soc",
        current_prog_soc=20,
        target_soc=30,
        outcome=outcome,
    )

    assert changed is True
    assert outcome.action_type == "no_action"
    assert outcome.entities_changed == [
        {"entity_id": "number.program2_soc", "value": 30}
    ]


@pytest.mark.asyncio
async def test_morning_current_failure_restores_program_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A charge-current failure rolls back the already-written Program 2 controls."""
    strategy = MorningChargeStrategy(MagicMock(), entry_id="entry-1", margin=None)
    strategy.entry = _entry({})
    strategy.config = {"grid_charge_current_entity": "number.charge_current"}
    strategy.integration_context = Context()
    strategy._write_temporary_program_soc = AsyncMock(return_value=[])
    strategy._rollback_temporary_program_soc = AsyncMock()
    strategy._log_write_failure = AsyncMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.set_charge_current",
        AsyncMock(side_effect=HomeAssistantError("current write failed")),
    )

    changed = await strategy._apply_charge_action(
        MagicMock(target_soc=60, charge_current=10)
    )

    assert changed is None
    strategy._rollback_temporary_program_soc.assert_awaited_once()
    strategy._log_write_failure.assert_awaited_once_with("current write failed")


@pytest.mark.asyncio
async def test_morning_completion_scheduled_when_target_is_already_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A program already at the temporary target is still reset to `min_soc`."""
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc"})
    hass = _hass({"number.program2_soc": "60"})
    strategy = MorningChargeStrategy(hass, entry_id=entry.entry_id, margin=None)
    strategy.entry = entry
    strategy.config = entry.data
    strategy.bc = BatteryConfig(100, 50, 15, 15, 100, 100)
    strategy._program_set = (_ProgramTarget(2, "number.program2_soc", 60.0),)
    start = dt_util.now().replace(hour=4, minute=0, second=0, microsecond=0)
    strategy._resolve_completion_window = MagicMock(
        return_value=(start, start + timedelta(hours=2))
    )
    strategy.windows = default_market_windows(start)
    schedule = AsyncMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.async_schedule_charge_completion",
        schedule,
    )

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.async_load_charge_completion_plan",
        AsyncMock(return_value=None),
    )

    await strategy._schedule_completion(60)

    schedule.assert_awaited_once()
    assert schedule.await_args.kwargs["complete_at"] == start + timedelta(hours=2)
    assert schedule.await_args.kwargs["restore_targets"] == {"number.program2_soc": 15}


@pytest.mark.asyncio
async def test_morning_rollback_restores_empty_target_running_from_grid_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling back a new baseline keeps a previous marked empty plan intact."""
    entry = _entry({})
    hass = _hass({})
    start = datetime(2026, 8, 24, 2, 30, tzinfo=dt_util.UTC)
    end = start + timedelta(hours=3)
    previous_plan = {
        "charge_type": "morning",
        "complete_at": end.isoformat(),
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "window_source": "previous-window",
        "programs": [],
        "running_from_grid": True,
        "charge_current_released": True,
    }
    store = _Store(previous_plan.copy())
    strategy = MorningChargeStrategy(hass, entry_id=entry.entry_id, margin=None)
    strategy.entry = entry
    strategy.config = entry.data
    strategy.windows = default_market_windows(start)
    strategy._resolve_completion_window = MagicMock(
        return_value=(start + timedelta(days=1), end + timedelta(days=1))
    )
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.async_load_charge_completion_plan",
        AsyncMock(return_value=previous_plan),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.async_schedule_charge_completion",
        charge_completion.async_schedule_charge_completion,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.morning_charge.async_clear_charge_completion",
        charge_completion.async_clear_charge_completion,
    )
    monkeypatch.setattr(
        charge_completion,
        "async_track_point_in_time",
        lambda *_args: lambda: None,
    )

    await strategy._persist_baselines([])
    await strategy._rollback_temporary_program_soc()

    assert store.removed is False
    assert store.saved is not None
    assert store.saved["complete_at"] == end.isoformat()
    assert store.saved["window_start"] == start.isoformat()
    assert store.saved["window_end"] == end.isoformat()
    assert store.saved["window_source"] == "previous-window"
    assert store.saved["programs"] == []
    assert store.saved["running_from_grid"] is True
    assert store.saved["charge_current_released"] is True


@pytest.mark.asyncio
async def test_afternoon_schedules_completion_for_active_charge() -> None:
    """An active afternoon charge creates completion even without SOC change."""
    strategy = AfternoonChargeStrategy(MagicMock(), entry_id="entry-1", margin=None)
    strategy._schedule_completion = AsyncMock()
    action = MagicMock()

    await strategy._after_charge_action(action, program_soc_changed=False)
    strategy._schedule_completion.assert_not_awaited()

    await strategy._after_charge_action(action, program_soc_changed=True)
    strategy._schedule_completion.assert_awaited_once()

    strategy._schedule_completion.reset_mock()
    action.charge_current = 8
    await strategy._after_charge_action(action, program_soc_changed=False)
    strategy._schedule_completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_afternoon_current_failure_rolls_back_program_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A charge-current failure does not leave Program 4 at a temporary target."""
    entry = _entry({})
    strategy = AfternoonChargeStrategy(MagicMock(), entry_id="entry-1", margin=None)
    strategy.entry = entry
    strategy.config = {"grid_charge_current_entity": "number.charge_current"}
    strategy.prog_soc_entity = "number.program4_soc"
    strategy.prog_soc_value = 20
    strategy.integration_context = Context()
    set_soc = AsyncMock()
    monkeypatch.setattr(charge_base, "set_program_soc", set_soc)
    monkeypatch.setattr(
        charge_base,
        "set_charge_current",
        AsyncMock(side_effect=HomeAssistantError("current write failed")),
    )

    changed = await strategy._apply_charge_action(
        MagicMock(target_soc=60, charge_current=10)
    )

    assert changed is None
    assert set_soc.await_args_list == [
        call(
            strategy.hass,
            "number.program4_soc",
            60,
            entry=entry,
            logger=ANY,
            context=strategy.integration_context,
        ),
        call(
            strategy.hass,
            "number.program4_soc",
            20,
            entry=entry,
            logger=ANY,
            context=strategy.integration_context,
        ),
    ]


@pytest.mark.asyncio
async def test_morning_completion_zeroes_charge_current_before_program_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Charge completion restores charge current to 0 A before Program 2 SOC."""
    entry = _entry(
        {
            CONF_PROG2_SOC_ENTITY: "number.program2_soc",
            CONF_GRID_CHARGE_CURRENT_ENTITY: "number.charge_current",
            CONF_MIN_SOC: 15,
        }
    )
    hass = _hass({"number.program2_soc": "60"})
    store = _completion_store("morning")
    order: list[str] = []
    set_current = AsyncMock(side_effect=lambda *args, **kwargs: order.append("current"))
    set_soc = AsyncMock(side_effect=lambda *args, **kwargs: order.append("soc"))
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", set_current)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    assert order == ["current", "soc"]
    set_current.assert_awaited_once_with(
        hass,
        "number.charge_current",
        0,
        entry=entry,
        logger=ANY,
        context=ANY,
    )
    set_soc.assert_awaited_once_with(
        hass,
        "number.program2_soc",
        15.0,
        entry=entry,
        logger=ANY,
        context=ANY,
    )
    outcome: object = log_outcome.await_args.args[2]
    assert outcome.action_type == "charge_completed"  # type: ignore[attr-defined]
    assert outcome.entities_changed == [  # type: ignore[attr-defined]
        {"entity_id": "number.charge_current", "value": 0},
        {"entity_id": "number.program2_soc", "value": 15.0},
    ]
    assert store.removed is True


@pytest.mark.asyncio
async def test_afternoon_completion_zeroes_charge_current_before_program_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Charge completion restores charge current to 0 A before Program 4 SOC."""
    entry = _entry(
        {
            CONF_PROG4_SOC_ENTITY: "number.program4_soc",
            CONF_GRID_CHARGE_CURRENT_ENTITY: "number.charge_current",
            CONF_MIN_SOC_PV: 10,
            CONF_BATTERY_SOC_SENSOR: "sensor.battery_soc",
        }
    )
    hass = _hass({"number.program4_soc": "60", "sensor.battery_soc": "55"})
    store = _completion_store("afternoon")
    order: list[str] = []
    set_current = AsyncMock(side_effect=lambda *args, **kwargs: order.append("current"))
    set_soc = AsyncMock(side_effect=lambda *args, **kwargs: order.append("soc"))
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", set_current)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "afternoon")

    assert order == ["current", "soc"]
    set_current.assert_awaited_once_with(
        hass,
        "number.charge_current",
        0,
        entry=entry,
        logger=ANY,
        context=ANY,
    )
    set_soc.assert_awaited_once_with(
        hass,
        "number.program4_soc",
        10.0,
        entry=entry,
        logger=ANY,
        context=ANY,
    )
    outcome: object = log_outcome.await_args.args[2]
    assert outcome.action_type == "charge_completed"  # type: ignore[attr-defined]
    assert outcome.entities_changed == [  # type: ignore[attr-defined]
        {"entity_id": "number.charge_current", "value": 0},
        {"entity_id": "number.program4_soc", "value": 10.0},
    ]
    assert store.removed is True


@pytest.mark.asyncio
async def test_morning_completion_no_action_writes_neither_soc_nor_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-action completion restores neither SOC nor charge current."""
    entry = _entry(
        {
            CONF_PROG2_SOC_ENTITY: "number.program2_soc",
            CONF_GRID_CHARGE_CURRENT_ENTITY: "number.charge_current",
            CONF_MIN_SOC: 15,
        }
    )
    hass = _hass({"number.program2_soc": "15"})
    store = _completion_store("morning")
    set_current = AsyncMock()
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", set_current)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    set_current.assert_not_awaited()
    set_soc.assert_not_awaited()
    outcome: object = log_outcome.await_args.args[2]
    assert outcome.action_type == "no_action"  # type: ignore[attr-defined]
    assert store.removed is True


@pytest.mark.asyncio
async def test_morning_completion_without_charge_current_entity_skips_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Charge completion never calls the current writer when no entity is set."""
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc", CONF_MIN_SOC: 15})
    hass = _hass({"number.program2_soc": "60"})
    store = _completion_store("morning")
    set_current = AsyncMock()
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "set_charge_current", set_current)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    set_current.assert_not_awaited()
    set_soc.assert_awaited_once_with(
        hass,
        "number.program2_soc",
        15.0,
        entry=entry,
        logger=ANY,
        context=ANY,
    )
    outcome: object = log_outcome.await_args.args[2]
    assert outcome.action_type == "charge_completed"  # type: ignore[attr-defined]
    assert outcome.entities_changed == [  # type: ignore[attr-defined]
        {"entity_id": "number.program2_soc", "value": 15.0}
    ]
    assert store.removed is True


@pytest.mark.asyncio
async def test_morning_completion_current_failure_keeps_and_reschedules_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A charge-current write failure keeps the plan and reschedules completion."""
    entry = _entry(
        {
            CONF_PROG2_SOC_ENTITY: "number.program2_soc",
            CONF_GRID_CHARGE_CURRENT_ENTITY: "number.charge_current",
            CONF_MIN_SOC: 15,
        }
    )
    hass = _hass({"number.program2_soc": "60"})
    now = dt_util.now()
    store = _completion_store("morning")
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    reschedule = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(
        charge_completion,
        "set_charge_current",
        AsyncMock(side_effect=HomeAssistantError("current write failed")),
    )
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(charge_completion.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        charge_completion,
        "async_schedule_charge_completion",
        reschedule,
    )

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    set_soc.assert_not_awaited()
    assert store.removed is False
    reschedule.assert_awaited_once()
    kwargs = reschedule.await_args.kwargs
    assert kwargs["charge_type"] == "morning"
    assert kwargs["complete_at"] == now + timedelta(minutes=5)
    outcome: object = log_outcome.await_args.args[2]
    assert outcome.action_type == "charge_completion_failed"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_schedule_completion_persists_and_tracks_window_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completion plan is persisted before its point-in-time listener."""
    entry = _entry({})
    hass = _hass({})
    store = _Store()
    tracked: dict[str, object] = {}
    snapshot_callback = MagicMock()
    hass.data[DOMAIN]["entry-1"]["charge_completion_snapshot_callback"] = (
        snapshot_callback
    )
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        charge_completion,
        "async_track_point_in_time",
        lambda _hass, callback, when: (
            tracked.update(
                callback=callback,
                when=when,
            )
            or (lambda: None)
        ),
    )
    start = datetime(2026, 8, 24, 2, 30, tzinfo=dt_util.UTC)
    end = start + timedelta(hours=3, minutes=30)

    await charge_completion.async_schedule_charge_completion(
        hass,
        entry,
        charge_type="morning",
        complete_at=end,
        window_start=start,
        window_end=end,
        window_source="plan",
    )

    assert store.saved["complete_at"] == end.isoformat()
    assert store.saved["window_source"] == "plan"
    assert store.saved["running_from_grid"] is False
    assert tracked["when"] == end
    snapshot_callback.assert_called_once()


@pytest.mark.asyncio
async def test_schedule_completion_persists_running_from_grid_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The active hold marker is persisted without price-derived data."""
    entry = _entry({})
    hass = _hass({})
    store = _Store()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        charge_completion, "async_track_point_in_time", lambda *_args: lambda: None
    )
    start = datetime(2026, 8, 24, 2, 30, tzinfo=dt_util.UTC)
    end = start + timedelta(hours=3, minutes=30)

    await charge_completion.async_schedule_charge_completion(
        hass,
        entry,
        charge_type="morning",
        complete_at=end,
        window_start=start,
        window_end=end,
        running_from_grid=True,
    )

    plan = charge_completion.get_charge_completion_plan(hass, entry, "morning")
    assert store.saved is not None
    assert store.saved["running_from_grid"] is True
    assert plan is not None
    assert plan["running_from_grid"] is True
    assert "average_future_buy_price" not in store.saved
    assert "demand_window_price" not in store.saved


@pytest.mark.asyncio
async def test_completion_retry_preserves_running_from_grid_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient completion failure carries the marker into its retry plan."""
    entry = _entry(
        {
            CONF_PROG2_SOC_ENTITY: "number.program2_soc",
            CONF_GRID_CHARGE_CURRENT_ENTITY: "number.charge_current",
            CONF_MIN_SOC: 15,
        }
    )
    hass = _hass({"number.program2_soc": "60"})
    now = dt_util.now()
    store = _completion_store("morning")
    store.data["running_from_grid"] = True
    reschedule = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", AsyncMock())
    monkeypatch.setattr(
        charge_completion,
        "set_charge_current",
        AsyncMock(side_effect=HomeAssistantError("current write failed")),
    )
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(charge_completion.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        charge_completion, "async_schedule_charge_completion", reschedule
    )

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    assert reschedule.await_args.kwargs["running_from_grid"] is True


def test_running_from_grid_marker_is_active_only_inside_plan_window() -> None:
    entry = _entry({})
    hass = _hass({})
    start = datetime(2026, 8, 24, 2, 30, tzinfo=dt_util.UTC)
    end = start + timedelta(hours=2)
    hass.data[DOMAIN][entry.entry_id]["charge_completion_plans"] = {
        "morning": {
            "running_from_grid": True,
            "window_start": start.isoformat(),
            "complete_at": end.isoformat(),
        }
    }

    assert (
        charge_completion.is_running_from_grid_active(
            hass, entry, start + timedelta(minutes=1)
        )
        is True
    )
    assert charge_completion.is_running_from_grid_active(hass, entry, start) is True
    assert charge_completion.is_running_from_grid_active(hass, entry, end) is False
    assert (
        charge_completion.is_running_from_grid_active(
            hass, entry, start - timedelta(seconds=1)
        )
        is False
    )


def test_program_completion_at_returns_earliest_matching_plan() -> None:
    entry = _entry({})
    hass = _hass({})
    hass.data[DOMAIN][entry.entry_id]["charge_completion_plans"] = {
        "morning": {
            "complete_at": "2026-08-24T06:00:00+00:00",
            "programs": [{"entity_id": "number.prog5", "soc": 15}],
        },
        "afternoon": {
            "complete_at": "2026-08-24T18:00:00+00:00",
            "programs": [{"entity_id": "number.prog5", "soc": 20}],
        },
    }

    assert charge_completion.program_completion_at(
        hass, entry, "number.prog5"
    ) == datetime(2026, 8, 24, 6, 0, tzinfo=dt_util.UTC)
    assert charge_completion.program_completion_at(hass, entry, "number.other") is None


def test_program_completion_at_returns_none_without_a_matching_program() -> None:
    entry = _entry({})
    hass = _hass({})
    hass.data[DOMAIN][entry.entry_id]["charge_completion_plans"] = {
        "morning": {"complete_at": "2026-08-24T06:00:00+00:00"}
    }

    assert charge_completion.program_completion_at(hass, entry, "number.prog5") is None


@pytest.mark.asyncio
async def test_completed_charge_persists_soc_ownership_before_plan_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "sell_type": "evening",
                    "prog_soc_entity": "number.prog5",
                    "prog_soc_value": 60,
                }
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    saved: list[dict] = []

    class _OwnershipStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_save(self, data: dict) -> None:
            saved.append(data)

    monkeypatch.setattr(charge_completion, "Store", _OwnershipStore)

    await charge_completion._record_sell_restore_completion_ownership(
        hass, entry, {"number.prog5"}
    )

    assert saved[-1]["completion_owns_prog_soc"] is True
    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"] == saved[-1]


@pytest.mark.asyncio
async def test_partial_program_completion_preserves_successful_sell_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful Program 5 stays owned when Program 4 is retried."""
    entry = _entry({})
    hass = _hass({"number.program5": "60", "number.program4": "60"})
    hass.data[DOMAIN][entry.entry_id]["sell_restore"] = {
        "sell_type": "evening",
        "prog_soc_entity": "number.program5",
        "prog_soc_value": 60,
    }
    now = dt_util.now()
    plan = {
        "charge_type": "morning",
        "complete_at": now.isoformat(),
        "window_start": (now - timedelta(hours=2)).isoformat(),
        "window_end": now.isoformat(),
        "programs": [
            {"entity_id": "number.program5", "soc": 15},
            {"entity_id": "number.program4", "soc": 20},
        ],
    }
    store = _Store(plan)
    reschedule = AsyncMock()
    saved: list[dict] = []
    ownership_lock_states: list[bool] = []

    class _OwnershipStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_save(self, data: dict) -> None:
            saved.append(data)
            ownership_lock_states.append(
                charge_completion.morning_charge_lock(hass, entry).locked()
            )

    set_soc = AsyncMock(
        side_effect=[None, HomeAssistantError("Program 4 write failed")]
    )
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "Store", _OwnershipStore)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(charge_completion.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        charge_completion, "async_schedule_charge_completion", reschedule
    )

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    assert saved[-1]["completion_owns_prog_soc"] is True
    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"] == saved[-1]
    assert ownership_lock_states == [True]
    reschedule.assert_awaited_once()
    assert reschedule.await_args.kwargs["restore_targets"] == {"number.program4": 20.0}
    assert reschedule.await_args.kwargs["complete_at"] == now + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_morning_completion_skips_soc_already_at_minimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Morning completion reports no-action when Program 2 is already minimum."""
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc", CONF_MIN_SOC: 15})
    hass = _hass({"number.program2_soc": "15"})
    store = _Store(
        {
            "charge_type": "morning",
            "complete_at": dt_util.now().isoformat(),
            "window_start": dt_util.now().isoformat(),
            "window_end": dt_util.now().isoformat(),
        }
    )
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    set_soc.assert_not_awaited()
    assert store.removed is True
    assert log_outcome.await_args.args[2].action_type == "no_action"


@pytest.mark.asyncio
async def test_afternoon_completion_uses_lower_battery_or_min_soc_pv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Afternoon completion caps Program 4 at current battery SOC."""
    entry = _entry(
        {
            CONF_PROG4_SOC_ENTITY: "number.program4_soc",
            CONF_BATTERY_SOC_SENSOR: "sensor.battery_soc",
            CONF_MIN_SOC_PV: 15,
        }
    )
    hass = _hass(
        {
            "number.program4_soc": "60",
            "sensor.battery_soc": "10",
        }
    )
    store = _Store(
        {
            "charge_type": "afternoon",
            "complete_at": dt_util.now().isoformat(),
            "window_start": dt_util.now().isoformat(),
            "window_end": dt_util.now().isoformat(),
        }
    )
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "afternoon")

    set_soc.assert_awaited_once()
    assert set_soc.await_args.args[2] == 10
    assert store.removed is True
    assert log_outcome.await_args.args[2].action_type == "charge_completed"


@pytest.mark.asyncio
async def test_afternoon_completion_invalid_battery_is_failure_and_clears_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid completion SOC fails explicitly without retaining a retry plan."""
    entry = _entry(
        {
            CONF_PROG4_SOC_ENTITY: "number.program4_soc",
            CONF_BATTERY_SOC_SENSOR: "sensor.battery_soc",
            CONF_MIN_SOC_PV: 15,
        }
    )
    hass = _hass(
        {
            "number.program4_soc": "60",
            "sensor.battery_soc": "unavailable",
        }
    )
    store = _Store(
        {
            "charge_type": "afternoon",
            "complete_at": dt_util.now().isoformat(),
            "window_start": dt_util.now().isoformat(),
            "window_end": dt_util.now().isoformat(),
        }
    )
    set_soc = AsyncMock()
    log_outcome = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "set_program_soc", set_soc)
    monkeypatch.setattr(charge_completion, "log_decision_unified", log_outcome)
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)

    await charge_completion.async_handle_charge_completion(hass, entry, "afternoon")

    set_soc.assert_not_awaited()
    assert store.removed is True
    outcome = log_outcome.await_args.args[2]
    assert outcome.action_type == "charge_completion_failed"
    assert outcome.reason == "Battery SOC unavailable or invalid at completion"


@pytest.mark.asyncio
async def test_completion_write_failure_keeps_and_reschedules_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient inverter failure retains the completion plan for retry."""
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc", CONF_MIN_SOC: 15})
    hass = _hass({"number.program2_soc": "60"})
    now = dt_util.now()
    store = _Store(
        {
            "charge_type": "morning",
            "complete_at": now.isoformat(),
            "window_start": (now - timedelta(hours=2)).isoformat(),
            "window_end": now.isoformat(),
            "window_source": "plan",
        }
    )
    reschedule = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(
        charge_completion,
        "set_program_soc",
        AsyncMock(side_effect=HomeAssistantError("inverter unavailable")),
    )
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(
        charge_completion,
        "async_schedule_charge_completion",
        reschedule,
    )

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    assert store.removed is False
    reschedule.assert_awaited_once()
    assert reschedule.await_args.kwargs["charge_type"] == "morning"
    assert reschedule.await_args.kwargs["window_source"] == "plan"


@pytest.mark.asyncio
async def test_program_soc_unavailable_completion_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient Program SOC read failure retains and reschedules the plan."""
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc", CONF_MIN_SOC: 15})
    hass = _hass({})
    now = dt_util.now()
    store = _Store(
        {
            "charge_type": "morning",
            "complete_at": now.isoformat(),
            "window_start": (now - timedelta(hours=2)).isoformat(),
            "window_end": now.isoformat(),
        }
    )
    reschedule = AsyncMock()
    monkeypatch.setattr(charge_completion, "_store", lambda *_args: store)
    monkeypatch.setattr(charge_completion, "log_decision_unified", AsyncMock())
    monkeypatch.setattr(charge_completion, "active_decision_audit", _audit)
    monkeypatch.setattr(
        charge_completion,
        "async_schedule_charge_completion",
        reschedule,
    )

    await charge_completion.async_handle_charge_completion(hass, entry, "morning")

    assert store.removed is False
    reschedule.assert_awaited_once()


@pytest.mark.asyncio
async def test_overdue_completion_runs_during_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup recovery immediately executes an overdue completion."""
    now = dt_util.now()
    entry = _entry({CONF_PROG2_SOC_ENTITY: "number.program2_soc", CONF_MIN_SOC: 15})
    hass = _hass({"number.program2_soc": "60"})
    stores = {
        "morning": _Store(
            {
                "charge_type": "morning",
                "complete_at": (now - timedelta(minutes=1)).isoformat(),
                "window_start": (now - timedelta(hours=2)).isoformat(),
                "window_end": (now - timedelta(minutes=1)).isoformat(),
            }
        ),
        "afternoon": _Store(),
    }
    handle = AsyncMock()
    monkeypatch.setattr(
        charge_completion,
        "_store",
        lambda _hass, _entry, charge_type: stores[charge_type],
    )
    monkeypatch.setattr(charge_completion, "_async_handle_charge_completion", handle)
    monkeypatch.setattr(charge_completion.dt_util, "now", lambda: now)

    await charge_completion.async_restore_charge_completions(hass, entry)

    handle.assert_awaited_once_with(hass, entry, "morning")


@pytest.mark.asyncio
async def test_restore_keeps_the_planned_window_source_and_loads_old_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restored plan keeps its source; a plan stored before the field existed still loads."""
    now = dt_util.now()
    entry = _entry({})
    hass = _hass({})
    base = {
        "complete_at": (now + timedelta(hours=1)).isoformat(),
        "window_start": (now - timedelta(hours=2)).isoformat(),
        "window_end": (now + timedelta(hours=1)).isoformat(),
    }
    stores = {
        "morning": _Store(
            {
                "charge_type": "morning",
                **base,
                "window_source": "plan",
                "running_from_grid": True,
            }
        ),
        "afternoon": _Store({"charge_type": "afternoon", **base}),
    }
    schedule = AsyncMock()
    monkeypatch.setattr(
        charge_completion,
        "_store",
        lambda _hass, _entry, charge_type: stores[charge_type],
    )
    monkeypatch.setattr(charge_completion, "async_schedule_charge_completion", schedule)

    await charge_completion.async_restore_charge_completions(hass, entry)

    sources = {
        c.kwargs["charge_type"]: c.kwargs["window_source"]
        for c in schedule.await_args_list
    }
    assert sources == {"morning": "plan", "afternoon": None}
    assert all(
        call.kwargs["running_from_grid"] is (call.kwargs["charge_type"] == "morning")
        for call in schedule.await_args_list
    )

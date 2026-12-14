"""Tests for sell restore persistence and callbacks."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistantError

from custom_components.energy_optimizer.const import DOMAIN
from custom_components.energy_optimizer.decision_engine.sell_base import (
    BaseSellStrategy,
    SellRequest,
)
from custom_components.energy_optimizer.market_windows import (
    MarketWindowSource,
    RankedMarketWindow,
    ResolvedMarketWindow,
    StaticMarketWindowResolver,
)
from custom_components.energy_optimizer.scheduler.action_scheduler import (
    ActionScheduler,
)
from custom_components.energy_optimizer.service_handlers import (
    charge_completion,
    sell_restore,
)
from custom_components.energy_optimizer.service_handlers.sell_restore import (
    async_check_pending_sell_restore,
    async_handle_sell_restore,
)
from tests.conftest import market_windows


def test_restore_end_uses_executing_window_not_ranked_final_restore_hour() -> None:
    hass = MagicMock()
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy._current_window = ResolvedMarketWindow(
        start=datetime(2026, 2, 27, 17, tzinfo=UTC),
        end=datetime(2026, 2, 27, 18, tzinfo=UTC),
        price=1.0,
        source=MarketWindowSource.PRICES,
    )
    strategy._resolve_sell_hour = lambda: 20

    assert strategy._resolve_sell_hour() == 20
    assert strategy._executing_sell_window_end() == datetime(
        2026, 2, 27, 18, tzinfo=UTC
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("later_start_hour", "expected_restore_at"),
    [
        (20, datetime(2026, 2, 27, 18, 0, 1, tzinfo=UTC)),
        (18, datetime(2026, 2, 27, 19, 0, 1, tzinfo=UTC)),
    ],
    ids=("gap-restores-after-current-hour", "adjacent-hours-restore-after-block"),
)
async def test_run_checkpoints_after_current_hour_or_adjacent_block(
    monkeypatch: pytest.MonkeyPatch,
    later_start_hour: int,
    expected_restore_at: datetime,
) -> None:
    current_window = ResolvedMarketWindow(
        start=datetime(2026, 2, 27, 17, tzinfo=UTC),
        end=datetime(2026, 2, 27, 18, tzinfo=UTC),
        price=1.5,
        source=MarketWindowSource.PRICES,
    )
    later_window = ResolvedMarketWindow(
        start=datetime(2026, 2, 27, later_start_hour, tzinfo=UTC),
        end=datetime(2026, 2, 27, later_start_hour + 1, tzinfo=UTC),
        price=1.0,
        source=MarketWindowSource.PRICES,
    )
    resolver = StaticMarketWindowResolver(
        market_windows(evening_sell=RankedMarketWindow(current_window, later_window))
    )
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {}
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.resolve_entry",
        lambda *_args: entry,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.get_required_current_soc_state",
        lambda *_args: ("sensor.battery_soc", 80.0),
    )
    strategy = _TestSellStrategy(
        hass, entry_id="entry-1", margin=1.0, resolver=resolver
    )
    strategy._current_window = current_window
    strategy._resolve_sell_hour = lambda: later_start_hour
    strategy._get_prog_soc_state = lambda: ("number.prog5_soc", 50.0)

    await strategy.run()

    assert strategy._sell_window_end == datetime(2026, 2, 27, 18, tzinfo=UTC)
    assert strategy._restore_at == expected_restore_at


class _TestSellStrategy(BaseSellStrategy):
    @property
    def scenario_name(self) -> str:
        return "Evening Peak Sell"

    @property
    def sell_type(self) -> str:
        return "evening"

    @property
    def arbitrage_buy_reference(self) -> ResolvedMarketWindow:
        return market_windows().night_buy

    def _get_prog_soc_state(self) -> tuple[str, float] | None:
        entity_id = getattr(self, "prog_soc_entity", None)
        value = getattr(self, "original_prog_soc", None)
        if entity_id is None or value is None:
            return None
        return str(entity_id), float(value)

    def _get_price(self) -> float | None:
        return None

    def _resolve_sell_hour(self) -> int:
        return 17

    async def _evaluate_sell(self):
        raise NotImplementedError


class _FakeStore:
    """Simple async Store test double."""

    saved_data: dict | None = None
    load_data: dict | None = None
    removed: bool = False
    save_calls: int = 0

    def __init__(self, hass, version, key):
        self.hass = hass
        self.version = version
        self.key = key

    async def async_save(self, data: dict) -> None:
        self.__class__.saved_data = data
        self.__class__.save_calls += 1

    async def async_load(self):
        return self.__class__.load_data

    async def async_remove(self) -> None:
        self.__class__.removed = True


@pytest.mark.asyncio
async def test_execute_sell_no_action_when_floored_raw_target_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #57: a raw target SOC below the Safety SOC Floor must not sell."""
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {}
    strategy.battery_config = SimpleNamespace(
        min_soc=18.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=0.9,
    )
    strategy.current_soc = 19.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 19.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    saved: list[dict] = []

    class _RecordingStore:
        def __init__(self, *args, **kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data: dict) -> None:
            saved.append(data)

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()
    set_discharge_current = AsyncMock()
    outcomes: list = []

    async def _capture_log(_hass, _entry, outcome, **_kwargs) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _RecordingStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        set_work_mode,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        set_program_soc,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        set_export_power,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base."
        "set_discharge_current",
        set_discharge_current,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base."
        "log_decision_unified",
        _capture_log,
    )

    outcome = SimpleNamespace(action_type="no_action", details={}, entities_changed=[])
    # Surplus sized so the raw target SOC lands just below the 18% floor
    # (raw target ~15.7%), while the current SOC sits only 1 point above it.
    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=0.7032,
            required_kwh=0.0,
            build_outcome_fn=lambda *args: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == "insufficient battery energy above minimum SOC"
    assert outcomes[-1].details["safety_soc_floor"] == 18.0
    assert outcomes[-1].details["floored_raw_target_soc"] == 15.0
    assert set_work_mode.await_count == 0
    assert set_program_soc.await_count == 0
    assert set_export_power.await_count == 0
    assert set_discharge_current.await_count == 0
    assert saved == []
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_execute_sell_sells_when_floored_raw_target_reaches_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A floored raw target at the floor is eligible and sells down to it."""
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {}
    strategy.battery_config = SimpleNamespace(
        min_soc=20.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=0.9,
    )
    strategy.current_soc = 23.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 23.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()

    async def _capture_log(_hass, _entry, outcome, **_kwargs) -> None:
        pass

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        set_work_mode,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        set_program_soc,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        set_export_power,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base."
        "log_decision_unified",
        _capture_log,
    )

    outcome = SimpleNamespace(action_type="sell", details={}, entities_changed=[])
    captured: dict[str, float] = {}

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=0.554112,
            required_kwh=0.0,
            build_outcome_fn=lambda target, _surplus, _export: (
                captured.update(target=target) or outcome
            ),
            build_no_action_fn=lambda _surplus: SimpleNamespace(
                action_type="no_action", details={}, entities_changed=[]
            ),
        ),
        skip_restore=True,
    )

    # Raw target 20.4 floors to 20, exactly the floor: the sell is eligible
    # and the written Program SOC lands on the floor.
    assert captured["target"] == 20.0
    assert outcome.details["floored_raw_target_soc"] == 20.0
    assert outcome.details["safety_soc_floor"] == 20.0
    assert set_program_soc.await_count == 1
    assert set_work_mode.await_count == 1
    assert set_export_power.await_count == 1


@pytest.mark.asyncio
async def test_execute_sell_no_action_when_floored_raw_target_just_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raw target just below the next whole point is infeasible (no sell)."""
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {}
    strategy.battery_config = SimpleNamespace(
        min_soc=20.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=0.9,
    )
    strategy.current_soc = 23.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 23.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    set_work_mode = AsyncMock()
    set_program_soc = AsyncMock()
    set_export_power = AsyncMock()
    outcomes: list = []

    async def _capture_log(_hass, _entry, outcome, **_kwargs) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        set_work_mode,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        set_program_soc,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        set_export_power,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base."
        "log_decision_unified",
        _capture_log,
    )

    # Raw target 19.6 floors to 19, one point below the 20 floor.
    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=0.724608,
            required_kwh=0.0,
            build_outcome_fn=lambda *args: SimpleNamespace(
                action_type="sell", details={}, entities_changed=[]
            ),
            build_no_action_fn=lambda _surplus: SimpleNamespace(
                action_type="no_action", details={}, entities_changed=[]
            ),
        ),
        skip_restore=True,
    )

    assert outcomes
    assert outcomes[-1].action_type == "no_action"
    assert outcomes[-1].reason == "insufficient battery energy above minimum SOC"
    assert outcomes[-1].details["floored_raw_target_soc"] == 19.0
    assert set_work_mode.await_count == 0
    assert set_program_soc.await_count == 0
    assert set_export_power.await_count == 0
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_execute_sell_uses_ac_export_and_consumption_for_dc_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convert the planned AC export and load to DC energy exactly once."""
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {"max_export_power": 12000}
    strategy.battery_config = SimpleNamespace(
        min_soc=20.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=0.9,
    )
    strategy.current_soc = 98.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 98.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    outcome = SimpleNamespace(details={}, entities_changed=[])
    captured: dict[str, float] = {}
    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=9.91,
            required_kwh=0.0,
            sell_window_consumption_kwh=0.4,
            build_outcome_fn=lambda target, surplus, export: (
                captured.update(
                    target=target,
                    surplus=surplus,
                    export=export,
                )
                or outcome
            ),
            build_no_action_fn=lambda _surplus: outcome,
        ),
        skip_restore=True,
    )

    assert captured == {"target": 49.0, "surplus": 9.91, "export": 9910.0}
    assert outcome.details["required_battery_energy_dc_kwh"] == pytest.approx(11.456)
    assert outcome.details["sell_window_consumption_ac_kwh"] == 0.4
    assert (
        outcome.details["export_power_basis"]
        == "executable_export_ac_kwh / duration_hours"
    )


@pytest.mark.asyncio
async def test_execute_sell_saves_restore_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """Save restore payload after successful sell writes."""
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Zero Export to Load"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {}}}

    entry = MagicMock()
    entry.entry_id = "entry-1"

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    _FakeStore.saved_data = None
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    _FakeStore.save_calls = 0

    outcome = SimpleNamespace(details={}, entities_changed=[])
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 70.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    restore = hass.data[DOMAIN]["entry-1"].get("sell_restore")
    assert restore is not None
    assert restore["work_mode"] == "Zero Export to Load"
    assert restore["prog_soc_entity"] == "number.prog5_soc"
    assert restore["prog_soc_value"] == pytest.approx(70.0)
    assert restore["restore_hour"] == 18
    assert restore["sell_type"] == "evening"
    assert _FakeStore.saved_data == restore
    assert _FakeStore.save_calls == 1


@pytest.mark.asyncio
async def test_execute_sell_preserves_existing_restore_baseline_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not overwrite an existing same-type restore baseline already in memory."""
    existing_restore = {
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "restore_hour": 20,
        "sell_type": "evening",
        "timestamp": "2026-03-12T18:00:00+00:00",
    }
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Export First"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(existing_restore)}}}

    entry = MagicMock()
    entry.entry_id = "entry-1"

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    _FakeStore.saved_data = None
    _FakeStore.load_data = None
    _FakeStore.removed = False
    _FakeStore.save_calls = 0

    outcome = SimpleNamespace(details={}, entities_changed=[])
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 40.0
    strategy.restore_hour = 21
    strategy.integration_context = SimpleNamespace()

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert hass.data[DOMAIN]["entry-1"]["sell_restore"] == existing_restore
    assert _FakeStore.saved_data is None
    assert _FakeStore.save_calls == 0


@pytest.mark.asyncio
async def test_execute_sell_rebases_completed_soc_ownership_before_new_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_restore = {
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "completion_owns_prog_soc": True,
        "restore_hour": 18,
        "sell_type": "evening",
        "timestamp": "2026-03-12T17:00:00+00:00",
    }
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Export First"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(existing_restore)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}

    @asynccontextmanager
    async def audit(*_args, **_kwargs):
        yield {}

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )
    restored_soc = AsyncMock()
    monkeypatch.setattr(sell_restore, "set_program_soc", restored_soc)
    monkeypatch.setattr(sell_restore, "set_work_mode", AsyncMock())
    monkeypatch.setattr(sell_restore, "set_export_power", AsyncMock())
    monkeypatch.setattr(sell_restore, "active_decision_audit", audit)
    monkeypatch.setattr(sell_restore, "emit_decision_dump", MagicMock())
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    outcome = SimpleNamespace(details={}, entities_changed=[])
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 70.0
    strategy.restore_hour = 19
    strategy._sell_window_end = datetime(2026, 3, 12, 18, tzinfo=UTC)
    strategy._restore_at = datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC)
    strategy.integration_context = SimpleNamespace()

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    restore = hass.data[DOMAIN]["entry-1"]["sell_restore"]
    assert restore["prog_soc_value"] == pytest.approx(70.0)
    assert "completion_owns_prog_soc" not in restore

    await async_handle_sell_restore(hass, entry, "evening")

    restored_soc.assert_awaited_once()
    assert restored_soc.await_args.args[1:3] == ("number.prog5_soc", 70.0)


@pytest.mark.asyncio
async def test_execute_sell_restores_previous_program_when_selected_program_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_restore = {
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog3_soc",
        "prog_soc_value": 43.0,
        "sell_window_end": "2026-03-12T13:00:00+00:00",
        "restore_at": "2026-03-12T14:00:01+00:00",
        "restore_hour": 14,
        "sell_type": "evening",
        "timestamp": "2026-03-12T12:00:00+00:00",
    }
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Export First"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(existing_restore)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    set_program_soc = AsyncMock()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        set_program_soc,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog4_soc"
    strategy.original_prog_soc = 47.0
    strategy.restore_hour = 14
    strategy._sell_window_end = datetime(2026, 3, 12, 14, tzinfo=UTC)
    strategy._restore_at = datetime(2026, 3, 12, 14, 0, 1, tzinfo=UTC)
    strategy.integration_context = SimpleNamespace()
    outcome = SimpleNamespace(details={}, entities_changed=[])

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert set_program_soc.await_args_list[0].args[1:3] == (
        "number.prog3_soc",
        43.0,
    )
    assert set_program_soc.await_args_list[-1].args[1] == "number.prog4_soc"
    updated_restore = hass.data[DOMAIN][entry.entry_id]["sell_restore"]
    assert updated_restore["prog_soc_entity"] == "number.prog4_soc"
    assert updated_restore["prog_soc_value"] == pytest.approx(47.0)


@pytest.mark.asyncio
async def test_execute_sell_preserves_existing_restore_baseline_from_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not overwrite same-type restore baseline loaded from persisted storage."""
    stored_restore = {
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 60.0,
        "restore_hour": 20,
        "sell_type": "evening",
        "timestamp": "2026-03-12T18:00:00+00:00",
    }
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Export First"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {}}}

    entry = MagicMock()
    entry.entry_id = "entry-1"

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    _FakeStore.saved_data = None
    _FakeStore.load_data = dict(stored_restore)
    _FakeStore.removed = False
    _FakeStore.save_calls = 0

    outcome = SimpleNamespace(details={}, entities_changed=[])
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 35.0
    strategy.restore_hour = 22
    strategy.integration_context = SimpleNamespace()

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert hass.data[DOMAIN]["entry-1"]["sell_restore"] == stored_restore
    assert _FakeStore.saved_data is None
    assert _FakeStore.save_calls == 0


@pytest.mark.asyncio
async def test_restore_callback_restores_work_mode_and_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore callback restores work mode, SOC and export power then clears payload."""
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "work_mode": "Zero Export to Load",
                    "prog_soc_entity": "number.prog5_soc",
                    "prog_soc_value": 65.0,
                    "restore_hour": 18,
                    "sell_type": "evening",
                    "timestamp": "2026-02-27T17:00:00+00:00",
                }
            }
        }
    }

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
        "max_export_power": 15000,
    }

    scheduler = ActionScheduler(hass, entry)
    set_work_mode_mock = AsyncMock()
    set_program_soc_mock = AsyncMock()
    set_export_power_mock = AsyncMock()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_work_mode",
        set_work_mode_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_program_soc",
        set_program_soc_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_export_power",
        set_export_power_mock,
    )

    _FakeStore.saved_data = None
    _FakeStore.load_data = None
    _FakeStore.removed = False
    _FakeStore.save_calls = 0

    await scheduler._handle_evening_restore(datetime(2026, 2, 27, 18, 0, 1))

    assert set_work_mode_mock.await_count == 1
    assert set_program_soc_mock.await_count == 1
    assert set_export_power_mock.await_count == 1
    assert set_export_power_mock.await_args.args[2] == pytest.approx(15000.0)
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]
    assert _FakeStore.removed is True


@pytest.mark.asyncio
async def test_restore_callback_restores_previous_discharge_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Morning restore returns the changed discharge-current limit to its baseline."""
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "work_mode": "Zero Export to Load",
                    "prog_soc_entity": "number.prog3_soc",
                    "prog_soc_value": 65.0,
                    "restore_hour": 8,
                    "sell_type": "morning",
                    "timestamp": "2026-02-27T07:00:00+00:00",
                    "regulator": {
                        "kind": "discharge_current",
                        "entity_id": "number.discharge_current",
                        "value": 12.0,
                    },
                }
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    set_discharge_current_mock = AsyncMock()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_discharge_current",
        set_discharge_current_mock,
    )

    _FakeStore.load_data = None
    _FakeStore.removed = False

    await async_handle_sell_restore(hass, entry, "morning")

    assert set_discharge_current_mock.await_args.args[1:] == (
        "number.discharge_current",
        12.0,
    )
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_restore_callback_restores_previous_export_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore a saved export-power regulator instead of using the legacy cap."""
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "work_mode": "Zero Export to Load",
                    "prog_soc_entity": "number.prog5_soc",
                    "prog_soc_value": 65.0,
                    "restore_hour": 18,
                    "sell_type": "evening",
                    "timestamp": "2026-02-27T17:00:00+00:00",
                    "regulator": {
                        "kind": "export_power",
                        "entity_id": "number.export_power",
                        "value": 4200.0,
                    },
                }
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    set_export_power_mock = AsyncMock()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.set_export_power",
        set_export_power_mock,
    )
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)

    await async_handle_sell_restore(hass, entry, "evening")

    assert set_export_power_mock.await_args.args[1:] == (
        "number.export_power",
        4200.0,
    )
    assert "sell_restore" not in hass.data[DOMAIN]["entry-1"]


@pytest.mark.asyncio
async def test_execute_sell_logs_failure_after_work_mode_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A work-mode write error is logged as sell_failed after rollback attempts."""
    hass = MagicMock()
    work_mode_state = MagicMock()
    work_mode_state.state = "Zero Export to Load"
    hass.states.get.return_value = work_mode_state
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    outcomes = []
    set_work_mode_mock = AsyncMock(side_effect=HomeAssistantError("write failed"))
    set_program_soc_mock = AsyncMock()
    set_export_power_mock = AsyncMock()

    async def _capture_log(_hass, _entry, outcome, **_kwargs) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        set_work_mode_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        set_program_soc_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        set_export_power_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        _capture_log,
    )

    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0, capacity_ah=37.0, voltage=640.0, efficiency=95.0
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 70.0
    strategy.restore_hour = 18
    strategy.integration_context = SimpleNamespace()

    outcome = SimpleNamespace(details={}, entities_changed=[])
    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert outcomes[-1].action_type == "sell_failed"
    assert set_work_mode_mock.await_count == 2
    assert set_program_soc_mock.await_count == 1


@pytest.mark.asyncio
async def test_startup_recovery_restores_immediately_when_overdue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When startup is after restore hour, overdue restore runs immediately."""
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {}

    ActionScheduler(hass, entry)
    restore_mock = AsyncMock()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore._async_handle_sell_restore_locked",
        restore_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.dt_util.utcnow",
        lambda: datetime(2026, 2, 27, 12, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.dt_util.as_local",
        lambda value: value,
    )

    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(
        _FakeStore,
        "load_data",
        {
            "work_mode": "Zero Export to Load",
            "prog_soc_entity": "number.prog3_soc",
            "prog_soc_value": 70.0,
            "restore_hour": 8,
            "sell_type": "morning",
            "timestamp": "2026-02-27T07:00:00+00:00",
        },
    )
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    await async_check_pending_sell_restore(hass, entry)

    assert restore_mock.await_count == 1
    assert restore_mock.await_args.args[2] == "morning"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["restore_at", "restore_hour"])
async def test_startup_recovery_uses_restore_checkpoint_and_legacy_hour(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {}
    restore_mock = AsyncMock()
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore._async_handle_sell_restore_locked",
        restore_mock,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.dt_util.utcnow",
        lambda: datetime(2026, 2, 27, 18, 30, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.dt_util.as_local",
        lambda value: value,
    )
    payload = {
        "sell_type": "evening",
        "timestamp": "2026-02-27T17:00:00+00:00",
    }
    payload[field] = "2026-02-27T18:00:01+00:00" if field == "restore_at" else 18
    monkeypatch.setattr(_FakeStore, "load_data", payload)

    await async_check_pending_sell_restore(hass, entry)

    restore_mock.assert_awaited_once_with(hass, entry, "evening")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "restore_hour", "expected"),
    [
        (datetime(2026, 2, 27, 17, 30, tzinfo=UTC), 18, "2026-02-27T18:00:01+00:00"),
        (datetime(2026, 2, 27, 23, 0, tzinfo=UTC), 2, "2026-02-28T02:00:01+00:00"),
    ],
)
async def test_future_legacy_restore_is_dated_and_persisted(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    restore_hour: int,
    expected: str,
) -> None:
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {}
    payload = {
        "sell_type": "evening",
        "timestamp": "2026-02-27T17:00:00+00:00",
        "restore_hour": restore_hour,
    }
    monkeypatch.setattr(_FakeStore, "load_data", payload)
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    restore_mock = AsyncMock()
    monkeypatch.setattr(sell_restore, "Store", _FakeStore)
    monkeypatch.setattr(sell_restore, "_async_handle_sell_restore_locked", restore_mock)
    monkeypatch.setattr(sell_restore.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(sell_restore.dt_util, "as_local", lambda value: value)

    await async_check_pending_sell_restore(hass, entry)

    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"]["restore_at"] == expected
    assert _FakeStore.saved_data["restore_at"] == expected
    restore_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_completion_owns_soc_before_overdue_sell_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 2, 27, 18, 1, tzinfo=UTC)
    restore_payload = {
        "sell_type": "evening",
        "work_mode": "baseline",
        "prog_soc_entity": "number.prog5",
        "prog_soc_value": 65.0,
        "skip_prog_soc": True,
        "restore_at": "2026-02-27T18:00:01+00:00",
        "restore_hour": 18,
        "timestamp": "2026-02-27T17:00:00+00:00",
    }
    completion_plan = {
        "charge_type": "morning",
        "complete_at": "2026-02-27T18:00:00+00:00",
        "window_start": "2026-02-27T16:00:00+00:00",
        "window_end": "2026-02-27T18:00:00+00:00",
        "programs": [{"entity_id": "number.prog5", "soc": 15.0}],
    }

    class _StartupStore:
        def __init__(self, _hass, _version, key):
            self.key = key

        async def async_load(self):
            if self.key.endswith("charge_completion.entry-1.morning"):
                return completion_plan
            if self.key.endswith("sell_restore.entry-1"):
                return restore_payload
            return None

        async def async_save(self, _data) -> None:
            return None

        async def async_remove(self) -> None:
            return None

    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    completion_soc_write = AsyncMock()
    sell_restore_soc_write = AsyncMock()

    async def complete_loaded_plan(hass, entry, charge_type) -> None:
        await completion_soc_write("number.prog5", 15.0)
        charge_completion._plans(hass, entry).pop(charge_type, None)

    @asynccontextmanager
    async def audit(*_args, **_kwargs):
        yield {}

    monkeypatch.setattr(charge_completion, "Store", _StartupStore)
    monkeypatch.setattr(sell_restore, "Store", _StartupStore)
    monkeypatch.setattr(
        charge_completion, "_async_handle_charge_completion", complete_loaded_plan
    )
    monkeypatch.setattr(charge_completion.dt_util, "now", lambda: now)
    monkeypatch.setattr(sell_restore.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(sell_restore.dt_util, "as_local", lambda value: value)
    monkeypatch.setattr(sell_restore, "active_decision_audit", audit)
    monkeypatch.setattr(sell_restore, "set_work_mode", AsyncMock())
    monkeypatch.setattr(sell_restore, "set_program_soc", sell_restore_soc_write)
    monkeypatch.setattr(sell_restore, "set_export_power", AsyncMock())
    monkeypatch.setattr(sell_restore, "emit_decision_dump", MagicMock())
    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.async_track_time_change",
        lambda *_args, **_kwargs: lambda: None,
    )

    scheduler = ActionScheduler(
        hass,
        entry,
        resolver=StaticMarketWindowResolver(market_windows()),
    )
    scheduler._reschedule_changed_windows = MagicMock()

    await scheduler._restore_completions_then_schedule_morning_charge()

    completion_soc_write.assert_awaited_once_with("number.prog5", 15.0)
    sell_restore_soc_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_update_preserves_sell_restore_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = {
        "sell_type": "evening",
        "work_mode": "baseline",
        "prog_soc_value": 63,
        "sell_window_end": "2026-02-27T18:00:00+00:00",
        "restore_at": "2026-02-27T18:00:01+00:00",
    }
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(baseline)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    monkeypatch.setattr(
        "custom_components.energy_optimizer.service_handlers.sell_restore.Store",
        _FakeStore,
    )
    monkeypatch.setattr(_FakeStore, "saved_data", None)

    checkpoint = datetime(2026, 2, 27, 21, 0, 1, tzinfo=UTC)
    await sell_restore.async_update_sell_restore_checkpoint(
        hass, entry, restore_at=checkpoint
    )

    updated = hass.data[DOMAIN]["entry-1"]["sell_restore"]
    assert updated["work_mode"] == "baseline"
    assert updated["prog_soc_value"] == 63
    assert updated["sell_window_end"] == baseline["sell_window_end"]
    assert updated["restore_at"] == checkpoint.isoformat()
    assert _FakeStore.saved_data == updated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("complete_at", "restored_at", "should_restore"),
    [
        ("2026-02-27T18:30:00+00:00", "2026-02-27T18:00:01+00:00", True),
        ("2026-02-27T18:00:00+00:00", "2026-02-27T18:00:01+00:00", False),
        ("2026-02-27T18:30:00+00:00", "2026-02-27T18:30:00+00:00", False),
    ],
)
async def test_evening_restore_respects_completion_checkpoint_ownership(
    monkeypatch: pytest.MonkeyPatch,
    complete_at: str,
    restored_at: str,
    should_restore: bool,
) -> None:
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "sell_type": "evening",
                    "work_mode": "baseline",
                    "prog_soc_entity": "number.prog5",
                    "prog_soc_value": 61,
                    "sell_window_end": "2026-02-27T18:00:00+00:00",
                    "restore_at": "2026-02-27T18:00:01+00:00",
                },
                "charge_completion_plans": {
                    "afternoon": {
                        "complete_at": complete_at,
                        "programs": [{"entity_id": "number.prog5", "soc": 15}],
                    }
                },
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    set_soc = AsyncMock()

    @asynccontextmanager
    async def audit(*_args, **_kwargs):
        yield {}

    monkeypatch.setattr(sell_restore, "Store", _FakeStore)
    monkeypatch.setattr(
        sell_restore.dt_util, "now", lambda: datetime.fromisoformat(restored_at)
    )
    monkeypatch.setattr(sell_restore, "set_work_mode", AsyncMock())
    monkeypatch.setattr(sell_restore, "set_program_soc", set_soc)
    monkeypatch.setattr(sell_restore, "set_export_power", AsyncMock())
    monkeypatch.setattr(sell_restore, "active_decision_audit", audit)
    monkeypatch.setattr(sell_restore, "emit_decision_dump", MagicMock())

    await sell_restore.async_handle_sell_restore(hass, entry, "evening")

    assert set_soc.await_count == int(should_restore)


@pytest.mark.asyncio
async def test_updating_evening_restore_removes_legacy_skip_prog_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebased Evening Sell records drop legacy SOC skipping but preserve the hold."""
    hass = MagicMock()
    hass.states.get.return_value = MagicMock(state="Zero Export to Load")
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "sell_type": "evening",
                    "work_mode": "saved baseline",
                    "prog_soc_entity": "number.prog5_soc",
                    "prog_soc_value": 50.0,
                    "skip_prog_soc": True,
                    "sell_window_end": "2026-02-27T17:00:00+00:00",
                    "restore_at": "2026-02-27T17:00:01+00:00",
                },
                "charge_completion_plans": {
                    "afternoon": {
                        "programs": [{"entity_id": "number.prog5_soc", "soc": 12}]
                    }
                },
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    module = "custom_components.energy_optimizer.decision_engine.sell_base"
    monkeypatch.setattr(f"{module}.Store", _FakeStore)
    for name in (
        "set_work_mode",
        "set_program_soc",
        "set_export_power",
        "log_decision_unified",
    ):
        monkeypatch.setattr(f"{module}.{name}", AsyncMock())
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    outcome = SimpleNamespace(details={}, entities_changed=[])
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0, capacity_ah=37.0, voltage=640.0, efficiency=90.0
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 50.0
    strategy.restore_hour = 22
    strategy._sell_window_end = datetime(2026, 2, 27, 18, tzinfo=UTC)
    strategy._restore_at = datetime(2026, 2, 27, 18, 0, 1, tzinfo=UTC)
    strategy.integration_context = SimpleNamespace()

    await strategy._execute_sell(
        SellRequest(
            surplus_kwh=3.0,
            required_kwh=0.0,
            build_outcome_fn=lambda _target, _surplus, _export: outcome,
            build_no_action_fn=lambda _surplus: outcome,
        )
    )

    assert "skip_prog_soc" not in hass.data[DOMAIN]["entry-1"]["sell_restore"]
    assert hass.data[DOMAIN]["entry-1"]["sell_restore"]["work_mode"] == "saved baseline"
    assert hass.data[DOMAIN]["entry-1"]["sell_restore"]["sell_window_end"] == (
        "2026-02-27T18:00:00+00:00"
    )


@pytest.mark.asyncio
async def test_restore_callback_skips_a_held_program_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": {
                    "work_mode": "Zero Export to Load",
                    "prog_soc_entity": "number.prog5_soc",
                    "prog_soc_value": 50.0,
                    "skip_prog_soc": True,
                    "restore_at": "2026-02-27T22:00:01+00:00",
                    "restore_hour": 22,
                    "sell_type": "evening",
                    "timestamp": "2026-02-27T21:00:00+00:00",
                }
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    module = "custom_components.energy_optimizer.service_handlers.sell_restore"
    set_work_mode_mock = AsyncMock()
    set_program_soc_mock = AsyncMock()
    monkeypatch.setattr(f"{module}.Store", _FakeStore)
    monkeypatch.setattr(f"{module}.set_work_mode", set_work_mode_mock)
    monkeypatch.setattr(f"{module}.set_program_soc", set_program_soc_mock)
    monkeypatch.setattr(f"{module}.set_export_power", AsyncMock())
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    await ActionScheduler(hass, entry)._handle_evening_restore(
        datetime(2026, 2, 27, 22, 0, 1)
    )

    assert set_work_mode_mock.await_count == 1
    set_program_soc_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_sell_restore_lock_serializes_checkpoint_update_with_restore_consumption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 3, 12, 18, 0, tzinfo=UTC)
    initial_restore = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "restore_at": "2026-03-12T19:00:01+00:00",
        "restore_hour": 19,
    }
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(initial_restore)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    save_started = asyncio.Event()
    allow_save = asyncio.Event()
    restore_started = asyncio.Event()
    storage = {"restore": dict(initial_restore)}
    events: list[str] = []

    class _RaceStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_load(self) -> dict | None:
            return storage["restore"]

        async def async_save(self, data: dict) -> None:
            events.append("save_started")
            save_started.set()
            await allow_save.wait()
            storage["restore"] = dict(data)
            events.append("save_finished")

        async def async_remove(self) -> None:
            storage["restore"] = None
            events.append("removed")

    @asynccontextmanager
    async def audit(*_args, **_kwargs):
        yield {}

    async def set_work_mode(*_args, **_kwargs) -> None:
        events.append("restore_started")
        restore_started.set()

    monkeypatch.setattr(sell_restore, "Store", _RaceStore)
    monkeypatch.setattr(sell_restore, "active_decision_audit", audit)
    monkeypatch.setattr(sell_restore, "set_work_mode", set_work_mode)
    monkeypatch.setattr(sell_restore, "set_program_soc", AsyncMock())
    monkeypatch.setattr(sell_restore, "set_export_power", AsyncMock())
    monkeypatch.setattr(sell_restore, "emit_decision_dump", MagicMock())
    monkeypatch.setattr(sell_restore.dt_util, "now", lambda: now)

    checkpoint_task = asyncio.create_task(
        sell_restore.async_update_sell_restore_checkpoint(
            hass,
            entry,
            restore_at=datetime(2026, 3, 12, 20, 0, 1, tzinfo=UTC),
        )
    )
    await save_started.wait()
    restore_task = asyncio.create_task(
        async_handle_sell_restore(hass, entry, "evening")
    )
    await asyncio.sleep(0)
    restore_started_during_save = restore_started.is_set()

    allow_save.set()
    await asyncio.gather(checkpoint_task, restore_task)

    assert not restore_started_during_save
    assert events == ["save_started", "save_finished", "restore_started", "removed"]
    assert storage["restore"] is None
    assert "sell_restore" not in hass.data[DOMAIN][entry.entry_id]


@pytest.mark.asyncio
async def test_expiry_restore_does_not_consume_session_advanced_while_waiting_for_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expiry queued for an old hour cannot consume an advanced session."""
    old_end = datetime(2026, 3, 12, 18, tzinfo=UTC)
    new_end = datetime(2026, 3, 12, 19, tzinfo=UTC)
    restore_record = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "sell_window_end": old_end.isoformat(),
        "restore_at": "2026-03-12T19:00:01+00:00",
    }
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": restore_record}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    restore = AsyncMock(return_value=True)
    monkeypatch.setattr(sell_restore, "_async_handle_sell_restore_locked", restore)
    monkeypatch.setattr(
        sell_restore.dt_util,
        "now",
        lambda: datetime(2026, 3, 12, 19, 0, 2, tzinfo=UTC),
    )
    lock = charge_completion.morning_charge_lock(hass, entry)
    await lock.acquire()

    queued_restore = asyncio.create_task(
        async_handle_sell_restore(
            hass,
            entry,
            "evening",
            expected_sell_window_end=old_end,
        )
    )
    await asyncio.sleep(0)
    restore_record["sell_window_end"] = new_end.isoformat()
    lock.release()

    restored = await queued_restore

    assert restored is False
    restore.assert_not_awaited()
    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"] is restore_record


@pytest.mark.asyncio
async def test_sell_restore_lock_serializes_new_sell_with_completion_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = MagicMock()
    initial_restore = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 70.0,
        "sell_window_end": "2026-03-12T18:00:00+00:00",
        "restore_at": "2026-03-12T18:00:01+00:00",
    }
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(initial_restore)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    save_started = asyncio.Event()
    allow_save = asyncio.Event()
    sell_write_started = asyncio.Event()
    lock_was_held_during_ownership_save: list[bool] = []
    ownership_payloads: list[dict] = []

    class _OwnershipStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_save(self, data: dict) -> None:
            lock_was_held_during_ownership_save.append(
                charge_completion.morning_charge_lock(hass, entry).locked()
            )
            ownership_payloads.append(dict(data))
            save_started.set()
            await allow_save.wait()

    async def complete_target(_hass, _entry, _charge_type) -> None:
        await charge_completion._record_sell_restore_completion_ownership(
            _hass, _entry, {"number.prog5_soc"}
        )

    async def set_sell_work_mode(*_args, **_kwargs) -> None:
        sell_write_started.set()

    monkeypatch.setattr(charge_completion, "Store", _OwnershipStore)
    monkeypatch.setattr(
        charge_completion, "_async_handle_charge_completion", complete_target
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        set_sell_work_mode,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    completion_task = asyncio.create_task(
        charge_completion.async_handle_charge_completion(hass, entry, "morning")
    )
    await save_started.wait()

    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog4_soc"
    strategy.original_prog_soc = 60.0
    strategy._get_prog_soc_state = lambda: ("number.prog4_soc", 42.0)
    strategy.restore_hour = 19
    strategy._sell_window_end = datetime(2026, 3, 12, 19, tzinfo=UTC)
    strategy._restore_at = datetime(2026, 3, 12, 19, 0, 1, tzinfo=UTC)
    strategy.integration_context = SimpleNamespace()
    sell_task = asyncio.create_task(
        strategy._execute_sell(
            SellRequest(
                surplus_kwh=3.0,
                required_kwh=0.0,
                build_outcome_fn=lambda _target, _surplus, _export: SimpleNamespace(
                    details={}, entities_changed=[]
                ),
                build_no_action_fn=lambda _surplus: SimpleNamespace(
                    details={}, entities_changed=[]
                ),
            )
        )
    )
    await asyncio.sleep(0)
    sell_started_during_ownership_save = sell_write_started.is_set()

    allow_save.set()
    await asyncio.gather(completion_task, sell_task)

    assert lock_was_held_during_ownership_save == [True]
    assert ownership_payloads[-1]["completion_owns_prog_soc"] is True
    assert not sell_started_during_ownership_save
    updated_restore = hass.data[DOMAIN][entry.entry_id]["sell_restore"]
    assert updated_restore["prog_soc_entity"] == "number.prog4_soc"
    assert updated_restore["prog_soc_value"] == pytest.approx(42.0)
    assert "completion_owns_prog_soc" not in updated_restore


@pytest.mark.asyncio
async def test_reconcile_overdue_sell_restore_checkpoint_persists_before_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 3, 12, 18, 1, tzinfo=UTC)
    restore_at = datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC)
    storage = {
        "restore": {
            "sell_type": "evening",
            "work_mode": "Zero Export to Load",
            "prog_soc_entity": "number.prog5_soc",
            "prog_soc_value": 65.0,
            "restore_at": "2026-03-12T19:00:01+00:00",
            "restore_hour": 19,
        }
    }
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(storage["restore"])}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    events: list[str] = []

    class _OrderStore:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def async_load(self) -> dict | None:
            return storage["restore"]

        async def async_save(self, data: dict) -> None:
            storage["restore"] = dict(data)
            events.append("checkpoint_saved")

        async def async_remove(self) -> None:
            storage["restore"] = None
            events.append("restore_consumed")

    @asynccontextmanager
    async def audit(*_args, **_kwargs):
        yield {}

    async def set_work_mode(*_args, **_kwargs) -> None:
        events.append("restore_started")

    monkeypatch.setattr(sell_restore, "Store", _OrderStore)
    monkeypatch.setattr(sell_restore, "active_decision_audit", audit)
    monkeypatch.setattr(sell_restore, "set_work_mode", set_work_mode)
    monkeypatch.setattr(sell_restore, "set_program_soc", AsyncMock())
    monkeypatch.setattr(sell_restore, "set_export_power", AsyncMock())
    monkeypatch.setattr(sell_restore, "emit_decision_dump", MagicMock())
    monkeypatch.setattr(sell_restore.dt_util, "now", lambda: now)

    reconcile = getattr(sell_restore, "async_reconcile_sell_restore_checkpoint", None)
    assert callable(reconcile), "overdue checkpoint reconciliation is not available"
    restored = await reconcile(hass, entry, restore_at=restore_at)

    assert restored is True
    assert events == ["checkpoint_saved", "restore_started", "restore_consumed"]
    assert storage["restore"] is None


def _manual_sell_with_checkpoint(
    hass: MagicMock, entry: MagicMock, restore_at: datetime
) -> tuple[_TestSellStrategy, SellRequest]:
    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 50.0
    strategy.restore_hour = restore_at.hour
    strategy._sell_window_end = restore_at.replace(second=0, microsecond=0)
    strategy._restore_at = restore_at
    strategy.integration_context = SimpleNamespace()
    outcome = SimpleNamespace(details={}, entities_changed=[])
    request = SellRequest(
        surplus_kwh=3.0,
        required_kwh=0.0,
        build_outcome_fn=lambda _target, _surplus, _export: outcome,
        build_no_action_fn=lambda _surplus: outcome,
    )
    return strategy, request


@pytest.mark.asyncio
async def test_successful_sell_reconciles_overdue_restore_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 3, 12, 19, 0, tzinfo=UTC)
    restore_at = datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC)
    hass = MagicMock()
    hass.states.get.return_value = SimpleNamespace(state="Export First")
    hass.data = {DOMAIN: {"entry-1": {}}}
    hass.async_create_task.side_effect = asyncio.create_task
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    sell_window = ResolvedMarketWindow(
        start=datetime(2026, 3, 12, 17, tzinfo=UTC),
        end=datetime(2026, 3, 12, 18, tzinfo=UTC),
        price=500.0,
        source=MarketWindowSource.PRICES,
    )
    scheduler = ActionScheduler(
        hass,
        entry,
        resolver=StaticMarketWindowResolver(
            market_windows(evening_sell=RankedMarketWindow(sell_window, secondary=None))
        ),
    )
    scheduler._publish_schedule_snapshot = MagicMock()
    hass.data[DOMAIN][entry.entry_id]["sell_restore_schedule_callback"] = (
        scheduler._schedule_sell_restores
    )
    time_listeners: list[dict] = []
    reconciled: list[datetime] = []

    def track_time_change(_hass, callback, **when):
        time_listeners.append({"callback": callback, "when": when})
        return lambda: None

    async def reconcile(_hass, _entry, *, restore_at, **_kwargs):
        reconciled.append(restore_at)
        return True

    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.async_track_time_change",
        track_time_change,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.async_reconcile_sell_restore_checkpoint",
        reconcile,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.dt_util.now",
        lambda: now,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    strategy, request = _manual_sell_with_checkpoint(hass, entry, restore_at)
    await strategy._execute_sell(request)
    await asyncio.gather(*tuple(scheduler._tasks))

    assert reconciled == [restore_at]
    assert not [
        listener
        for listener in time_listeners
        if listener["callback"] == scheduler._handle_evening_restore
    ]


@pytest.mark.asyncio
async def test_successful_sell_rearms_future_restore_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 3, 12, 16, 0, tzinfo=UTC)
    restore_at = datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC)
    hass = MagicMock()
    hass.states.get.return_value = SimpleNamespace(state="Export First")
    hass.data = {DOMAIN: {"entry-1": {}}}
    hass.async_create_task.side_effect = asyncio.create_task
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    sell_window = ResolvedMarketWindow(
        start=datetime(2026, 3, 12, 17, tzinfo=UTC),
        end=datetime(2026, 3, 12, 18, tzinfo=UTC),
        price=500.0,
        source=MarketWindowSource.PRICES,
    )
    scheduler = ActionScheduler(
        hass,
        entry,
        resolver=StaticMarketWindowResolver(
            market_windows(evening_sell=RankedMarketWindow(sell_window, secondary=None))
        ),
    )
    scheduler._publish_schedule_snapshot = MagicMock()
    hass.data[DOMAIN][entry.entry_id]["sell_restore_schedule_callback"] = (
        scheduler._schedule_sell_restores
    )
    time_listeners: list[dict] = []
    reconciled: list[datetime] = []

    def track_time_change(_hass, callback, **when):
        time_listeners.append({"callback": callback, "when": when})
        return lambda: None

    async def reconcile(_hass, _entry, *, restore_at, **_kwargs):
        reconciled.append(restore_at)
        return False

    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.async_track_time_change",
        track_time_change,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.async_reconcile_sell_restore_checkpoint",
        reconcile,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.scheduler.action_scheduler.dt_util.now",
        lambda: now,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )

    strategy, request = _manual_sell_with_checkpoint(hass, entry, restore_at)
    await strategy._execute_sell(request)
    await asyncio.gather(*tuple(scheduler._tasks))

    assert reconciled == [restore_at]
    assert {"hour": 18, "minute": 0, "second": 1} in [
        listener["when"]
        for listener in time_listeners
        if listener["callback"] == scheduler._handle_evening_restore
    ]


@pytest.mark.asyncio
async def test_new_sell_refreshes_restore_baseline_after_charge_completion_wins_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = MagicMock()
    hass.states.get.return_value = SimpleNamespace(state="Export First")
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    current_program_soc = [55.0]
    lock = charge_completion.morning_charge_lock(hass, entry)
    await lock.acquire()

    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.Store",
        _FakeStore,
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_work_mode",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_program_soc",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.set_export_power",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.energy_optimizer.decision_engine.sell_base.log_decision_unified",
        AsyncMock(),
    )
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "load_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "save_calls", 0)

    strategy = _TestSellStrategy(hass, entry_id="entry-1", margin=1.0)
    strategy.entry = entry
    strategy.config = {
        "work_mode_entity": "select.work_mode",
        "export_power_entity": "number.export_power",
    }
    strategy.battery_config = SimpleNamespace(
        min_soc=15.0,
        capacity_ah=37.0,
        voltage=640.0,
        efficiency=90.0,
    )
    strategy.current_soc = 90.0
    strategy.prog_soc_entity = "number.prog5_soc"
    strategy.original_prog_soc = 40.0
    strategy._get_prog_soc_state = lambda: (
        "number.prog5_soc",
        current_program_soc[0],
    )
    strategy.restore_hour = 19
    strategy._sell_window_end = datetime(2026, 3, 12, 18, tzinfo=UTC)
    strategy._restore_at = datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC)
    strategy.integration_context = SimpleNamespace()
    outcome = SimpleNamespace(details={}, entities_changed=[])
    sell_task = asyncio.create_task(
        strategy._execute_sell(
            SellRequest(
                surplus_kwh=3.0,
                required_kwh=0.0,
                build_outcome_fn=lambda _target, _surplus, _export: outcome,
                build_no_action_fn=lambda _surplus: outcome,
            )
        )
    )
    await asyncio.sleep(0)
    current_program_soc[0] = 55.0
    lock.release()
    await sell_task

    assert _FakeStore.saved_data["prog_soc_value"] == pytest.approx(55.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "current_end_hour",
        "expected_end_hour",
        "current_generation",
        "expected_generation",
    ),
    [(19, 18, 4, 4), (19, 19, 4, 3)],
)
async def test_reconcile_ignores_stale_checkpoint_after_newer_sell(
    monkeypatch: pytest.MonkeyPatch,
    current_end_hour: int,
    expected_end_hour: int,
    current_generation: int,
    expected_generation: int,
) -> None:
    now = datetime(2026, 3, 12, 19, 0, tzinfo=UTC)
    current_restore = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog4_soc",
        "prog_soc_value": 47.0,
        "sell_window_end": f"2026-03-12T{current_end_hour}:00:00+00:00",
        "restore_at": "2026-03-12T20:00:01+00:00",
        "restore_hour": 20,
    }
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry-1": {
                "sell_restore": dict(current_restore),
                "sell_restore_schedule_generation": current_generation,
            }
        }
    }
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    restore = AsyncMock()
    monkeypatch.setattr(sell_restore, "Store", _FakeStore)
    monkeypatch.setattr(sell_restore, "_async_handle_sell_restore_locked", restore)
    monkeypatch.setattr(sell_restore.dt_util, "now", lambda: now)
    monkeypatch.setattr(_FakeStore, "saved_data", None)
    monkeypatch.setattr(_FakeStore, "removed", False)

    reconciled = await sell_restore.async_reconcile_sell_restore_checkpoint(
        hass,
        entry,
        restore_at=datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC),
        expected_sell_window_end=datetime(2026, 3, 12, expected_end_hour, tzinfo=UTC),
        expected_generation=expected_generation,
    )

    assert reconciled is False
    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"] == current_restore
    assert _FakeStore.saved_data is None
    restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_restore_listener_ignores_later_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = MagicMock()
    current_restore = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog4_soc",
        "prog_soc_value": 47.0,
        "restore_at": "2026-03-12T19:00:01+00:00",
        "restore_hour": 19,
    }
    hass.data = {DOMAIN: {"entry-1": {"sell_restore": dict(current_restore)}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"work_mode_entity": "select.work_mode"}
    set_work_mode = AsyncMock()
    monkeypatch.setattr(sell_restore, "Store", _FakeStore)
    monkeypatch.setattr(sell_restore, "set_work_mode", set_work_mode)
    monkeypatch.setattr(_FakeStore, "removed", False)
    monkeypatch.setattr(_FakeStore, "load_data", None)

    await async_handle_sell_restore(
        hass,
        entry,
        "evening",
        only_if_due_at=datetime(2026, 3, 12, 18, 0, 1, tzinfo=UTC),
    )

    set_work_mode.assert_not_awaited()
    assert hass.data[DOMAIN][entry.entry_id]["sell_restore"] == current_restore
    assert _FakeStore.removed is False


@pytest.mark.asyncio
async def test_startup_overdue_legacy_manual_restore_is_not_moved_to_tomorrow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 3, 12, 20, 30, tzinfo=UTC)
    legacy_restore = {
        "sell_type": "evening",
        "work_mode": "Zero Export to Load",
        "prog_soc_entity": "number.prog5_soc",
        "prog_soc_value": 65.0,
        "timestamp": "2026-03-12T20:00:00+00:00",
        "restore_hour": 18,
    }
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {}}}
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {}
    restore = AsyncMock()
    monkeypatch.setattr(sell_restore, "Store", _FakeStore)
    monkeypatch.setattr(sell_restore, "_async_handle_sell_restore_locked", restore)
    monkeypatch.setattr(sell_restore.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(sell_restore.dt_util, "as_local", lambda value: value)
    monkeypatch.setattr(_FakeStore, "load_data", legacy_restore)
    monkeypatch.setattr(_FakeStore, "saved_data", None)

    await async_check_pending_sell_restore(hass, entry)

    assert _FakeStore.saved_data["restore_at"] == "2026-03-12T18:00:01+00:00"
    restore.assert_awaited_once_with(hass, entry, "evening")

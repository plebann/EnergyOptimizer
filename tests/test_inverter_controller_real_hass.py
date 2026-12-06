"""Inverter controller adapters on a real Home Assistant."""

from __future__ import annotations

import logging

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.energy_optimizer.const import CONF_TEST_MODE, DOMAIN
from custom_components.energy_optimizer.controllers.inverter import (
    set_work_mode,
    turn_on_switch,
)

MODE = "select.inverter_work_mode"
OPTION = "Export First"


@pytest.fixture
def selected(hass: HomeAssistant) -> list[str]:
    """Record the options a stub ``select.select_option`` service receives."""
    options: list[str] = []

    async def _select_option(call: ServiceCall) -> None:
        options.append(call.data["option"])
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    hass.services.async_register("select", "select_option", _select_option)
    return options


def _entry(hass: HomeAssistant, *, test_mode: bool) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TEST_MODE: test_mode})
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("logger", [None, logging.getLogger(__name__)])
async def test_set_work_mode_skips_when_test_mode_enabled(
    hass: HomeAssistant, selected: list[str], logger: logging.Logger | None
) -> None:
    hass.states.async_set(MODE, "Battery First")

    await set_work_mode(
        hass, MODE, OPTION, entry=_entry(hass, test_mode=True), logger=logger
    )

    assert selected == []
    assert hass.states.get(MODE).state == "Battery First"


@pytest.mark.parametrize("logger", [None, logging.getLogger(__name__)])
async def test_set_work_mode_selects_option(
    hass: HomeAssistant, selected: list[str], logger: logging.Logger | None
) -> None:
    hass.states.async_set(MODE, "Battery First")

    await set_work_mode(hass, MODE, OPTION, logger=logger)

    assert selected == [OPTION]
    assert hass.states.get(MODE).state == OPTION


async def test_turn_on_switch_without_entity_calls_nothing(
    hass: HomeAssistant,
) -> None:
    calls: list[ServiceCall] = []

    async def _turn_on(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("switch", "turn_on", _turn_on)

    await turn_on_switch(hass, None)

    assert calls == []

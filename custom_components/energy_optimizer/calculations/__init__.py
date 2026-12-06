"""Calculation library for Energy Optimizer."""

from __future__ import annotations

from .battery import (
    calculate_battery_reserve,
    calculate_battery_space,
    calculate_hourly_charge_capacity,
    calculate_total_capacity,
    calculate_usable_capacity,
    kwh_to_soc,
    soc_to_kwh,
)
from .energy import (
    calculate_required_energy,
    calculate_surplus_energy,
)
from .price_windows import (
    ConsumeWindowResult,
    QuarterHourPricePoint,
    build_consume_window_result,
    expand_hourly_sell_prices,
    find_cheapest_consume_window,
    format_consume_window,
    select_consume_window,
)
from .utils import clamp, interpolate, is_valid_percentage, safe_float

__all__ = [
    "ConsumeWindowResult",
    "QuarterHourPricePoint",
    "build_consume_window_result",
    "calculate_battery_reserve",
    "calculate_battery_space",
    "calculate_hourly_charge_capacity",
    "calculate_required_energy",
    "calculate_surplus_energy",
    "calculate_total_capacity",
    "calculate_usable_capacity",
    "clamp",
    "expand_hourly_sell_prices",
    "find_cheapest_consume_window",
    "format_consume_window",
    "interpolate",
    "is_valid_percentage",
    "kwh_to_soc",
    "safe_float",
    "select_consume_window",
    "soc_to_kwh",
]

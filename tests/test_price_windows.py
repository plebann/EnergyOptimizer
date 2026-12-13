"""Tests for quarter-hour sell-price window calculations."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from custom_components.energy_optimizer.calculations.price_windows import (
    WINDOW_SLOTS,
    BuyWindowResult,
    ConsumeWindowResult,
    QuarterHourPricePoint,
    build_best_buy_window_result,
    build_consume_window_result,
    build_ranked_sell_window_result,
    expand_hourly_sell_prices,
    find_first_arbitrage_buy_hour,
    format_consume_window,
    select_consume_window,
)

TZ = timezone(timedelta(hours=2))
TODAY = date(2026, 5, 8)
TOMORROW = date(2026, 5, 9)
ENTITY_ID = "sensor.sell_price"


def _hourly_entry(
    hour: int,
    price: float | str,
    *,
    day: date = TODAY,
) -> dict[str, object]:
    """Create one hourly source entry using the feature contract shape."""
    dt = datetime(day.year, day.month, day.day, hour, 0, tzinfo=TZ)
    return {"time": dt.isoformat(), "price": price}


def _full_day_entries(
    low_start_hour: int = 10,
    low_hours: int = 2,
    *,
    day: date = TODAY,
) -> list[dict[str, object]]:
    """Create a full 08:00-16:00 hourly day where a contiguous range is cheapest."""
    entries: list[dict[str, object]] = []
    for hour in range(8, 16):
        is_low = low_start_hour <= hour < low_start_hour + low_hours
        entries.append(_hourly_entry(hour, 0.5 if is_low else 1.0, day=day))
    return entries


def _buy_payload_for_hours(
    prices_by_hour: dict[int, float | str],
    *,
    day: date = TODAY,
) -> list[dict[str, object]]:
    """Create hourly buy-price payload entries for one evaluated day."""
    return [
        _hourly_entry(hour, price, day=day)
        for hour, price in sorted(prices_by_hour.items())
    ]


def _point_at(hour: int, minute: int, price: float) -> QuarterHourPricePoint:
    """Create one normalized quarter-hour point."""
    start = datetime(2026, 5, 8, hour, minute, tzinfo=TZ)
    return QuarterHourPricePoint(
        start_local=start,
        end_local=start + timedelta(minutes=15),
        business_date=TODAY,
        sell_price_value=price,
        source_period=f"{start:%H:%M}-{(start + timedelta(minutes=15)):%H:%M}",
        source_entity_id=ENTITY_ID,
    )


@pytest.mark.unit
def test_expand_hourly_sell_prices_creates_four_quarters_per_hour() -> None:
    points = expand_hourly_sell_prices([_hourly_entry(10, 0.42)], ENTITY_ID, TODAY, TZ)

    assert len(points) == 4
    assert [point.start_local.minute for point in points] == [0, 15, 30, 45]
    assert all(point.sell_price_value == pytest.approx(0.42) for point in points)


@pytest.mark.unit
def test_find_first_arbitrage_buy_hour_uses_first_hour_below_strict_margin() -> None:
    result = find_first_arbitrage_buy_hour(
        [
            _hourly_entry(8, 0.8),
            _hourly_entry(9, 0.7),
            _hourly_entry(10, 0.69),
        ],
        ENTITY_ID,
        start_local=datetime(2026, 5, 8, 8, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 11, 0, tzinfo=TZ),
        sell_price=1.0,
        min_arbitrage_margin=0.3,
    )

    assert result.reason == "enabled"
    assert result.start_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.69)
    assert result.arbitrage_margin == pytest.approx(0.31)


@pytest.mark.unit
def test_find_first_arbitrage_buy_hour_skips_hours_above_reference_limit() -> None:
    result = find_first_arbitrage_buy_hour(
        [
            _hourly_entry(8, 0.60),
            _hourly_entry(9, 0.55),
            _hourly_entry(10, 0.40),
        ],
        ENTITY_ID,
        start_local=datetime(2026, 5, 8, 8, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 11, 0, tzinfo=TZ),
        sell_price=1.0,
        min_arbitrage_margin=0.3,
        max_buy_price=0.55,
    )

    assert result.reason == "enabled"
    assert result.start_local == datetime(2026, 5, 8, 9, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.55)


@pytest.mark.unit
def test_find_first_arbitrage_buy_hour_reports_reference_limit_rejection() -> None:
    result = find_first_arbitrage_buy_hour(
        [_hourly_entry(8, 0.60), _hourly_entry(9, 0.65)],
        ENTITY_ID,
        start_local=datetime(2026, 5, 8, 8, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 10, 0, tzinfo=TZ),
        sell_price=1.0,
        min_arbitrage_margin=0.3,
        max_buy_price=0.55,
    )

    assert result.reason == "buy_price_above_reference_limit"
    assert result.start_local is None


@pytest.mark.unit
def test_find_first_arbitrage_buy_hour_fails_closed_when_a_hour_is_missing() -> None:
    result = find_first_arbitrage_buy_hour(
        [_hourly_entry(8, 0.8), _hourly_entry(10, 0.6)],
        ENTITY_ID,
        start_local=datetime(2026, 5, 8, 8, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 11, 0, tzinfo=TZ),
        sell_price=1.0,
        min_arbitrage_margin=0.3,
    )

    assert result.reason == "missing_buy_price"
    assert result.start_local is None


@pytest.mark.unit
def test_expand_hourly_sell_prices_filters_out_other_days() -> None:
    points = expand_hourly_sell_prices(
        [_hourly_entry(10, 0.42), _hourly_entry(10, 0.11, day=TOMORROW)],
        ENTITY_ID,
        TODAY,
        TZ,
    )

    assert len(points) == 4
    assert all(point.business_date == TODAY for point in points)


@pytest.mark.unit
def test_expand_hourly_sell_prices_skips_invalid_entries() -> None:
    points = expand_hourly_sell_prices(
        [
            _hourly_entry(10, 0.42),
            {"time": datetime(2026, 5, 8, 11, 0, tzinfo=TZ).isoformat()},
            {"price": 0.5},
            _hourly_entry(12, "bad"),
        ],
        ENTITY_ID,
        TODAY,
        TZ,
    )

    assert len(points) == 4
    assert points[0].start_local.hour == 10


@pytest.mark.unit
def test_select_consume_window_picks_cheapest_contiguous_eight_quarters() -> None:
    points = expand_hourly_sell_prices(
        _full_day_entries(low_start_hour=10), ENTITY_ID, TODAY, TZ
    )

    result = select_consume_window(points)

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 12, 0, tzinfo=TZ)
    assert result.slot_count == WINDOW_SLOTS
    assert result.total_cost == pytest.approx(4.0)
    assert result.average_price == pytest.approx(0.5)


@pytest.mark.unit
def test_select_consume_window_breaks_ties_by_earliest_start() -> None:
    points = expand_hourly_sell_prices(
        _full_day_entries(low_start_hour=8, low_hours=8), ENTITY_ID, TODAY, TZ
    )

    result = select_consume_window(points)

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 8, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)


@pytest.mark.unit
def test_select_consume_window_returns_none_when_less_than_eight_contiguous_quarters() -> (
    None
):
    points = expand_hourly_sell_prices([_hourly_entry(8, 0.4)], ENTITY_ID, TODAY, TZ)

    assert select_consume_window(points) is None


@pytest.mark.unit
def test_select_consume_window_returns_none_for_gap_in_required_window() -> None:
    points = [
        _point_at(8, 0, 1.0),
        _point_at(8, 15, 1.0),
        _point_at(8, 30, 1.0),
        _point_at(8, 45, 1.0),
        _point_at(9, 0, 1.0),
        _point_at(9, 15, 1.0),
        _point_at(9, 30, 1.0),
        _point_at(10, 0, 1.0),
    ]

    assert select_consume_window(points) is None


@pytest.mark.unit
def test_build_consume_window_result_ignores_tomorrow_even_when_cheaper() -> None:
    result = build_consume_window_result(
        [
            _hourly_entry(8, 1.0),
            _hourly_entry(9, 1.0),
            *_full_day_entries(low_start_hour=12),
            _hourly_entry(8, 0.1, day=TOMORROW),
            _hourly_entry(9, 0.1, day=TOMORROW),
        ],
        ENTITY_ID,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local.date() == TODAY
    assert result.average_price == pytest.approx(0.5)


@pytest.mark.unit
def test_build_consume_window_result_selects_tomorrow_payload_when_evaluating_tomorrow() -> (
    None
):
    result = build_consume_window_result(
        _full_day_entries(low_start_hour=11, day=TOMORROW),
        ENTITY_ID,
        now_local=datetime(2026, 5, 9, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 9, 11, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 9, 13, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.5)


@pytest.mark.unit
def test_build_consume_window_result_returns_none_when_data_missing() -> None:
    result = build_consume_window_result(
        [_hourly_entry(7, 1.0), _hourly_entry(8, 1.0)],
        ENTITY_ID,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_consume_window_result_skips_invalid_hour_and_selects_other_window() -> (
    None
):
    entries = _full_day_entries(low_start_hour=10)
    entries[2] = _hourly_entry(10, "bad")

    result = build_consume_window_result(
        entries,
        ENTITY_ID,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local != datetime(2026, 5, 8, 10, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_consume_window_result_treats_prices_below_threshold_as_zero() -> None:
    result = build_consume_window_result(
        [
            _hourly_entry(8, 1.0),
            _hourly_entry(9, 1.0),
            _hourly_entry(10, 0.049),
            _hourly_entry(11, 0.049),
            _hourly_entry(12, 1.0),
            _hourly_entry(13, 1.0),
        ],
        ENTITY_ID,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 12, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.0)


@pytest.mark.unit
def test_build_consume_window_result_extends_window_when_more_than_two_zero_hours() -> (
    None
):
    result = build_consume_window_result(
        [
            _hourly_entry(8, 1.0),
            _hourly_entry(9, 0.0),
            _hourly_entry(10, 0.8),
            _hourly_entry(11, 0.0),
            _hourly_entry(12, 0.9),
            _hourly_entry(13, 0.0),
            _hourly_entry(14, 1.0),
            _hourly_entry(15, 1.0),
        ],
        ENTITY_ID,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 9, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 14, 0, tzinfo=TZ)
    assert result.slot_count == 20
    assert result.average_price == pytest.approx(0.34)


@pytest.mark.unit
def test_format_consume_window_uses_hhmm_hhmm_format() -> None:
    result = ConsumeWindowResult(
        start_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 14, 0, tzinfo=TZ),
        total_cost=4.0,
        average_price=0.5,
    )

    assert format_consume_window(result) == "12:00-14:00"


@pytest.mark.unit
def test_build_ranked_sell_window_result_selects_best_and_second_best_for_today_morning() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.40),
            _hourly_entry(5, 0.85),
            _hourly_entry(6, 0.72),
            _hourly_entry(7, 0.91),
            _hourly_entry(8, 0.55),
            _hourly_entry(9, 0.60),
            _hourly_entry(10, 0.99),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 8, 7, 0, tzinfo=TZ)
    assert result.best_price == pytest.approx(0.91)
    assert result.second_best_start_local == datetime(2026, 5, 8, 5, 0, tzinfo=TZ)
    assert result.second_best_price == pytest.approx(0.85)
    assert result.second_window_gap_pct == pytest.approx(6.5934065934)


@pytest.mark.unit
def test_build_ranked_sell_window_result_breaks_ties_by_earliest_start() -> None:
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.20),
            _hourly_entry(5, 0.90),
            _hourly_entry(6, 0.90),
            _hourly_entry(7, 0.80),
            _hourly_entry(8, 0.70),
            _hourly_entry(9, 0.60),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 8, 5, 0, tzinfo=TZ)
    assert result.second_best_start_local == datetime(2026, 5, 8, 6, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_ranked_sell_window_result_requires_full_hour_candidates() -> None:
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.50),
            {"time": datetime(2026, 5, 8, 5, 30, tzinfo=TZ).isoformat(), "price": 0.95},
            _hourly_entry(6, 0.70),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 8, 6, 0, tzinfo=TZ)
    assert result.second_best_start_local == datetime(2026, 5, 8, 4, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_ranked_sell_window_result_ignores_out_of_range_hours() -> None:
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(3, 1.20),
            _hourly_entry(4, 0.50),
            _hourly_entry(5, 0.70),
            _hourly_entry(10, 1.10),
            _hourly_entry(11, 0.95),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 8, 5, 0, tzinfo=TZ)
    assert result.second_best_start_local == datetime(2026, 5, 8, 4, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_ranked_sell_window_result_excludes_wraparound_late_hour_candidate() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.625),
            _hourly_entry(5, 0.619),
            _hourly_entry(6, 0.652),
            _hourly_entry(7, 0.677),
            _hourly_entry(23, 0.738),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 8, 7, 0, tzinfo=TZ)
    assert result.second_best_start_local == datetime(2026, 5, 8, 6, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_ranked_sell_window_result_returns_none_when_fewer_than_two_valid_candidates() -> (
    None
):
    result = build_ranked_sell_window_result(
        [_hourly_entry(5, 0.80)],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_returns_primary_only_when_enabled() -> None:
    result = build_ranked_sell_window_result(
        [_hourly_entry(18, 0.80)],
        ENTITY_ID,
        range_start_hour=12,
        range_end_hour=22,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
        allow_single_candidate=True,
    )

    assert result is not None
    assert result.best_start_local.hour == 18
    assert result.best_price == pytest.approx(0.80)
    assert result.second_best_start_local is None
    assert result.second_best_price is None
    assert result.second_window_gap_pct is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_excludes_candidates_overlapping_window() -> (
    None
):
    result = build_ranked_sell_window_result(
        [_hourly_entry(17, 0.99), _hourly_entry(18, 0.80)],
        ENTITY_ID,
        range_start_hour=12,
        range_end_hour=22,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
        allow_single_candidate=True,
        excluded_window=(
            datetime(2026, 5, 8, 16, 30, tzinfo=TZ),
            datetime(2026, 5, 8, 17, 30, tzinfo=TZ),
        ),
    )

    assert result is not None
    assert result.best_start_local.hour == 18
    assert result.best_price == pytest.approx(0.80)
    assert result.second_best_start_local is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_still_requires_two_by_default() -> None:
    result = build_ranked_sell_window_result(
        [_hourly_entry(18, 0.80)],
        ENTITY_ID,
        range_start_hour=12,
        range_end_hour=22,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_omits_gap_when_best_price_is_zero() -> None:
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.0),
            _hourly_entry(5, -0.1),
            _hourly_entry(6, -0.2),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_price == pytest.approx(0.0)
    assert result.second_best_price == pytest.approx(-0.1)
    assert result.second_window_gap_pct is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_keeps_internal_gap_precision_unrounded() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.9999),
            _hourly_entry(5, 0.6666),
            _hourly_entry(6, 0.5),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.second_window_gap_pct == pytest.approx(33.3333333333)


@pytest.mark.unit
def test_build_ranked_sell_window_result_returns_none_for_duplicate_hour_entries() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.50),
            _hourly_entry(5, 0.70),
            _hourly_entry(5, 0.90),
            _hourly_entry(6, 0.80),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_returns_none_when_invalid_time_removes_required_candidate() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            {"time": "not-a-timestamp", "price": 0.95},
            _hourly_entry(5, 0.70),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_ranked_sell_window_result_isolates_requested_day() -> None:
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.50),
            _hourly_entry(5, 0.70),
            _hourly_entry(4, 1.20, day=TOMORROW),
            _hourly_entry(5, 1.10, day=TOMORROW),
        ],
        ENTITY_ID,
        range_start_hour=4,
        range_end_hour=10,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local.date() == TODAY
    assert result.second_best_start_local.date() == TODAY


@pytest.mark.unit
def test_build_ranked_sell_window_result_selects_tomorrow_candidates_when_evaluating_tomorrow() -> (
    None
):
    result = build_ranked_sell_window_result(
        [
            _hourly_entry(4, 0.50),
            _hourly_entry(5, 0.70),
            _hourly_entry(16, 0.20, day=TOMORROW),
            _hourly_entry(17, 0.95, day=TOMORROW),
            _hourly_entry(18, 0.82, day=TOMORROW),
            _hourly_entry(19, 0.88, day=TOMORROW),
        ],
        ENTITY_ID,
        range_start_hour=16,
        range_end_hour=22,
        now_local=datetime(2026, 5, 9, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.best_start_local == datetime(2026, 5, 9, 17, 0, tzinfo=TZ)
    assert result.second_best_start_local == datetime(2026, 5, 9, 19, 0, tzinfo=TZ)


@pytest.mark.unit
def test_build_best_buy_window_result_selects_today_night_window() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.40,
                1: 0.20,
                2: 0.10,
                3: 0.30,
                4: 0.80,
                5: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 1, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 3, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_excludes_wraparound_late_window() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                1: 0.20,
                2: 0.10,
                3: 0.50,
                22: 0.01,
                23: 0.01,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 1, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 3, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_selects_today_day_window() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                10: 0.60,
                11: 0.30,
                12: 0.20,
                13: 0.70,
                14: 0.90,
                15: 0.95,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 11, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 13, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.25)


@pytest.mark.unit
def test_build_best_buy_window_result_breaks_night_ties_by_latest_end() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.90,
                1: 0.80,
                2: 0.20,
                3: 0.80,
                4: 0.90,
                5: 0.95,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 2, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.5)


@pytest.mark.unit
def test_build_best_buy_window_result_night_seed_only_when_neighbors_fail_threshold() -> (
    None
):
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.90,
                1: 0.20,
                2: 0.10,
                3: 0.60,
                4: 0.80,
                5: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 1, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 3, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_expands_from_cheapest_pair_at_fixed_threshold() -> (
    None
):
    """Expand only adjacent hours at or below 102% of the cheapest pair average."""
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.987,
                1: 0.950,
                2: 0.920,
                3: 0.919,
                4: 0.919,
                5: 0.957,
            },
            day=date(2026, 8, 3),
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 8, 3, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 8, 3, 2, 0, tzinfo=TZ),
        end_local=datetime(2026, 8, 3, 5, 0, tzinfo=TZ),
        average_price=pytest.approx(0.9193333333),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_day_expands_within_nine_to_seventeen() -> None:
    """Expand day windows from the cheapest pair without exceeding 17:00."""
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                9: 0.90,
                10: 0.20,
                11: 0.20,
                12: 0.202,
                13: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=9,
        range_end_hour=17,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 10, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 13, 0, tzinfo=TZ),
        average_price=pytest.approx(0.2006666667),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_expands_left_only() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.15,
                1: 0.20,
                2: 0.10,
                3: 0.50,
                4: 0.90,
                5: 1.00,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 0, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 3, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_expands_both_sides_in_same_iteration() -> (
    None
):
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.90,
                1: 0.16,
                2: 0.14,
                3: 0.16,
                4: 0.165,
                5: 0.95,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 2, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 4, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_stops_at_range_boundaries() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.10,
                1: 0.11,
                2: 0.115,
                3: 0.13,
                4: 0.50,
                5: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 0, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 2, 0, tzinfo=TZ),
        average_price=pytest.approx(0.105),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_can_expand_to_full_six_hours() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.115,
                1: 0.11,
                2: 0.10,
                3: 0.10,
                4: 0.11,
                5: 0.115,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 2, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 4, 0, tzinfo=TZ),
        average_price=pytest.approx(0.1),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_night_stops_on_missing_boundary_hour() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                0: 0.90,
                1: 0.20,
                2: 0.10,
                4: 0.14,
                5: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result == BuyWindowResult(
        start_local=datetime(2026, 5, 8, 1, 0, tzinfo=TZ),
        end_local=datetime(2026, 5, 8, 3, 0, tzinfo=TZ),
        average_price=pytest.approx(0.15),
    )


@pytest.mark.unit
def test_build_best_buy_window_result_breaks_day_ties_by_earlier_start() -> None:
    # 10:00-12:00 and 13:00-15:00 both average 0.50; the former closest-to-13:00
    # rule picked 13:00, the earlier-start rule picks 10:00.
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                10: 0.40,
                11: 0.60,
                12: 0.90,
                13: 0.60,
                14: 0.40,
                15: 0.90,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 12, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.5)


@pytest.mark.unit
def test_build_best_buy_window_result_ignores_other_days_and_selects_requested_day_only() -> (
    None
):
    result = build_best_buy_window_result(
        _buy_payload_for_hours({0: 0.70, 1: 0.40, 2: 0.30, 3: 0.60})
        + _buy_payload_for_hours({0: 0.05, 1: 0.05}, day=TOMORROW),
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local.date() == TODAY
    assert result.average_price == pytest.approx(0.35)


@pytest.mark.unit
def test_build_best_buy_window_result_selects_tomorrow_when_evaluating_tomorrow() -> (
    None
):
    result = build_best_buy_window_result(
        _buy_payload_for_hours({10: 0.70, 11: 0.60}, day=TODAY)
        + _buy_payload_for_hours(
            {
                10: 0.90,
                11: 0.60,
                12: -0.20,
                13: 0.80,
                14: 0.80,
                15: 0.95,
            },
            day=TOMORROW,
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 9, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 9, 11, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.2)


@pytest.mark.unit
def test_build_best_buy_window_result_requires_two_contiguous_full_hours() -> None:
    result = build_best_buy_window_result(
        [
            _hourly_entry(0, 0.40),
            {"time": datetime(2026, 5, 8, 1, 30, tzinfo=TZ).isoformat(), "price": 0.20},
            _hourly_entry(3, 0.10),
        ],
        ENTITY_ID,
        range_key="night",
        range_start_hour=0,
        range_end_hour=6,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_best_buy_window_result_returns_none_for_duplicate_hour_entries() -> None:
    result = build_best_buy_window_result(
        [
            _hourly_entry(10, 0.70),
            _hourly_entry(11, 0.40),
            _hourly_entry(11, 0.30),
            _hourly_entry(12, 0.20),
        ],
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is None


@pytest.mark.unit
def test_build_best_buy_window_result_preserves_negative_average() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                10: 0.40,
                11: -0.20,
                12: -0.30,
                13: 0.50,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 11, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(-0.25)


@pytest.mark.unit
def test_build_best_buy_window_result_keeps_zero_average_available() -> None:
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                10: 0.20,
                11: -0.20,
                12: 0.30,
                13: 0.40,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 10, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.0)


@pytest.mark.unit
def test_build_best_buy_window_result_excludes_day_start_at_fifteen_for_10_to_16_range() -> (
    None
):
    result = build_best_buy_window_result(
        _buy_payload_for_hours(
            {
                10: 2.00,
                11: 2.00,
                14: 0.40,
                15: 0.10,
                16: 0.00,
            }
        ),
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 8, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 8, 14, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 8, 16, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.25)


@pytest.mark.unit
def test_build_best_buy_window_result_selects_expected_day_window_for_real_may_13_prices() -> (
    None
):
    result = build_best_buy_window_result(
        [
            {"time": "2026-05-13T00:00:00+02:00", "price": 0.833},
            {"time": "2026-05-13T01:00:00+02:00", "price": 0.805},
            {"time": "2026-05-13T02:00:00+02:00", "price": 0.787},
            {"time": "2026-05-13T03:00:00+02:00", "price": 0.792},
            {"time": "2026-05-13T04:00:00+02:00", "price": 0.805},
            {"time": "2026-05-13T05:00:00+02:00", "price": 0.855},
            {"time": "2026-05-13T06:00:00+02:00", "price": 1.327},
            {"time": "2026-05-13T07:00:00+02:00", "price": 1.348},
            {"time": "2026-05-13T08:00:00+02:00", "price": 1.279},
            {"time": "2026-05-13T09:00:00+02:00", "price": 1.177},
            {"time": "2026-05-13T10:00:00+02:00", "price": 1.095},
            {"time": "2026-05-13T11:00:00+02:00", "price": 1.065},
            {"time": "2026-05-13T12:00:00+02:00", "price": 1.057},
            {"time": "2026-05-13T13:00:00+02:00", "price": 1.031},
            {"time": "2026-05-13T14:00:00+02:00", "price": 1.02},
            {"time": "2026-05-13T15:00:00+02:00", "price": 0.67},
            {"time": "2026-05-13T16:00:00+02:00", "price": 0.758},
            {"time": "2026-05-13T17:00:00+02:00", "price": 1.238},
            {"time": "2026-05-13T18:00:00+02:00", "price": 1.344},
            {"time": "2026-05-13T19:00:00+02:00", "price": 1.426},
            {"time": "2026-05-13T20:00:00+02:00", "price": 1.475},
            {"time": "2026-05-13T21:00:00+02:00", "price": 1.428},
            {"time": "2026-05-13T22:00:00+02:00", "price": 0.938},
            {"time": "2026-05-13T23:00:00+02:00", "price": 0.884},
        ],
        ENTITY_ID,
        range_key="day",
        range_start_hour=10,
        range_end_hour=16,
        now_local=datetime(2026, 5, 13, 12, 0, tzinfo=TZ),
    )

    assert result is not None
    assert result.start_local == datetime(2026, 5, 13, 14, 0, tzinfo=TZ)
    assert result.end_local == datetime(2026, 5, 13, 16, 0, tzinfo=TZ)
    assert result.average_price == pytest.approx(0.845)

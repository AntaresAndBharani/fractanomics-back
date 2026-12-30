from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from app.models import (
    BuyHoldHorizonsStreamRequest,
    PortfolioInterval,
    PortfolioStrategyParams,
    RecentEntryItemResponse,
)
from app.strategies.ha_ma import (
    STRATEGY_ID_HA_MA_1M,
    HaMaParams,
    extract_recent_entries_ha_ma,
    prepare_ha_ma_series,
    simulate_buy_hold_horizon_ha_ma,
)
from app.strategies.registry import STRATEGY_IDS, get_all_strategies, get_strategy


@dataclass(frozen=True)
class Bar:
    time: int
    open: float
    high: float
    low: float
    close: float


def _epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())


def _weekdays_between(start: date, end: date) -> list[date]:
    out: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _make_wave_bars(
    start: date,
    end: date,
    price_fn,  # type: ignore[no-untyped-def]
) -> list[Bar]:
    days = _weekdays_between(start, end)
    bars: list[Bar] = []
    for i, d in enumerate(days):
        close = float(price_fn(i, d))
        open_p = close * 0.995
        high = max(open_p, close) * 1.005
        low = min(open_p, close) * 0.995
        bars.append(Bar(time=_epoch(d), open=open_p, high=high, low=low, close=close))
    return bars


def _piecewise_trend_price(i: int, d: date) -> float:
    # ~2 years of weekdays: flat -> decline (red HA months) -> strong rally (green flip + MA stack)
    if d < date(2024, 9, 1):
        return 100.0 + (i % 5) * 0.2
    if d < date(2025, 2, 1):
        # Decline for 5 months (red monthly HA)
        days_in = (d - date(2024, 9, 1)).days
        return max(60.0, 100.0 - days_in * 0.25)
    if d < date(2025, 10, 1):
        # Rally strongly (green monthly HA flip + SMAs 21/50/100 crossing > 200)
        days_in = (d - date(2025, 2, 1)).days
        return 62.0 + days_in * 0.45
    # Roll over strongly (red monthly HA flip + SMAs falling < 200)
    days_in = (d - date(2025, 10, 1)).days
    return max(55.0, 170.0 - days_in * 0.55)


def test_registry_and_models_support_ha_ma_1m() -> None:
    assert "ha_ma_1m" in STRATEGY_IDS
    desc = get_strategy("ha_ma_1m")
    assert desc is not None
    assert desc.name == "Monthly HA + MA Stack"
    assert desc.short_name == "HA MA 1M"
    assert len(get_all_strategies()) == 2

    # PortfolioInterval accepts ha_ma_1m with or without explicit re_arm_depth
    interval = PortfolioInterval(
        interval_id="iv-1",
        symbol="AAPL",
        strategy_id="ha_ma_1m",
        strategy_params=PortfolioStrategyParams(
            allocation=100.0,
            fee_pct=0.0,
            sl_pct=50.0,
            time_stop_bars=252,
        ),
        added_at="2025-01-01",
        removed_at=None,
        status="ACTIVE",
        created_at=datetime(2025, 1, 2, tzinfo=UTC),
        updated_at=datetime(2025, 1, 2, tzinfo=UTC),
    )
    assert interval.strategy_id == "ha_ma_1m"
    assert interval.strategy_params.re_arm_depth == 1.5

    req = BuyHoldHorizonsStreamRequest(
        strategy_id="ha_ma_1m",
        scope_kind="watchlist",
        scope_id="wl-1",
        symbols=["AAPL"],
    )
    assert req.strategy_id == "ha_ma_1m"

    item = RecentEntryItemResponse(
        symbol="AAPL",
        name="Apple Inc.",
        strategy_id="ha_ma_1m",
        entry_kind="signal",
        signal_date="2025-05-30",
        current_price=200.0,
        trade_status="signal_pending",
        z_score=None,
        norm_value=None,
        last_closed_date="2025-05-30",
        age_calendar_days=0,
        windows=["today", "3d", "1w", "2w"],
        earliest_window="today",
    )
    assert item.z_score is None
    assert item.norm_value is None


def test_insufficient_history_returns_empty() -> None:
    bars = _make_wave_bars(date(2025, 1, 2), date(2025, 5, 1), lambda i, d: 100.0 + i * 0.1)
    now_ep = _epoch(date(2025, 5, 5))
    prepared = prepare_ha_ma_series(bars, now_epoch_seconds=now_ep)
    assert not prepared.has_sufficient_indicators
    assert extract_recent_entries_ha_ma(bars, now_epoch_seconds=now_ep) == []


def test_green_after_red_then_ma_stack_entry_and_mirror_exit() -> None:
    bars = _make_wave_bars(date(2024, 1, 2), date(2026, 4, 30), _piecewise_trend_price)
    now_ep = _epoch(date(2026, 5, 2))
    prepared = prepare_ha_ma_series(bars, now_epoch_seconds=now_ep)
    assert prepared.has_sufficient_indicators

    # Should see both red and green closed monthly HA candles
    colors = [m.color for m in prepared.monthly_ha]
    assert "red" in colors
    assert "green" in colors

    # Extract full-history entries with wide lookback so we inspect the full trade lifecycle
    recs = extract_recent_entries_ha_ma(
        bars,
        HaMaParams(allocation=100.0, fee_pct=0.0, sl_pct=50.0, time_stop_bars=500),
        as_of_date="2026-04-30",
        lookback_days=2000,
        now_epoch_seconds=now_ep,
    )
    assert len(recs) >= 1
    first = recs[0]
    assert first.strategy_id == STRATEGY_ID_HA_MA_1M
    assert first.entry_kind == "executed"
    assert first.z_score is None
    assert first.norm_value is None
    assert first.trade_status == "closed_tp"
    assert first.exit_date is not None
    assert first.exit_price is not None

    # Horizon simulation should be eligible for 2025-01-01 and record >= 1 entry
    hz = simulate_buy_hold_horizon_ha_ma(
        prepared,
        HaMaParams(),
        "2025-01-01",
        strict_pre_start_gate=True,
    )
    assert hz.eligible
    assert hz.entry_count >= 1
    assert hz.first_entry_date == first.entry_date


def test_zero_lookahead_in_progress_month_does_not_trigger() -> None:
    # Build data ending mid-month (2025-06-15) after a decline; June looks super green intramonth
    def price_fn(i: int, d: date) -> float:
        if d < date(2025, 1, 1):
            return 100.0
        if d < date(2025, 6, 1):
            return max(60.0, 100.0 - (d - date(2025, 1, 1)).days * 0.25)
        # Huge spike during June (still open when now = 2025-06-16!)
        return 140.0 + (d - date(2025, 6, 1)).days * 2.0

    bars = _make_wave_bars(date(2024, 1, 2), date(2025, 6, 15), price_fn)
    mid_month_now = _epoch(date(2025, 6, 16))
    recs_mid = extract_recent_entries_ha_ma(
        bars,
        as_of_date="2025-06-15",
        lookback_days=2000,
        now_epoch_seconds=mid_month_now,
    )
    assert recs_mid == []

    # Same bars, evaluated after month end (2025-07-02): June is now closed!
    end_month_now = _epoch(date(2025, 7, 2))
    prepared_end = prepare_ha_ma_series(bars, now_epoch_seconds=end_month_now)
    assert prepared_end.newly_closed_month_index[-1] is not None


def test_exact_doji_monthly_ha_is_neutral_and_does_not_break_prior_color() -> None:
    # Constant flat bars produce ha_open == ha_close (neutral doji)
    bars = [
        Bar(time=_epoch(d), open=100.0, high=100.0, low=100.0, close=100.0)
        for d in _weekdays_between(date(2024, 1, 2), date(2025, 6, 30))
    ]
    prepared = prepare_ha_ma_series(bars, now_epoch_seconds=_epoch(date(2025, 7, 2)))
    assert all(m.color == "neutral" for m in prepared.monthly_ha)
    assert extract_recent_entries_ha_ma(bars, now_epoch_seconds=_epoch(date(2025, 7, 2))) == []


def test_intrabar_stop_loss_and_time_stop() -> None:
    bars = _make_wave_bars(date(2024, 1, 2), date(2025, 9, 30), _piecewise_trend_price)
    now_ep = _epoch(date(2025, 10, 2))
    base_recs = extract_recent_entries_ha_ma(
        bars,
        HaMaParams(allocation=100.0, fee_pct=0.0, sl_pct=50.0, time_stop_bars=500),
        as_of_date="2025-09-30",
        lookback_days=2000,
        now_epoch_seconds=now_ep,
    )
    assert len(base_recs) == 1
    assert base_recs[0].trade_status == "open"

    # Short time stop (10 bars) should close the trade as closed_time_stop
    ts_recs = extract_recent_entries_ha_ma(
        bars,
        HaMaParams(allocation=100.0, fee_pct=0.0, sl_pct=50.0, time_stop_bars=10),
        as_of_date="2025-09-30",
        lookback_days=2000,
        now_epoch_seconds=now_ep,
    )
    assert len(ts_recs) == 1
    assert ts_recs[0].trade_status == "closed_time_stop"

    # Crash low shortly after entry triggers closed_sl
    entry_date_str = base_recs[0].entry_date
    assert entry_date_str is not None
    entry_epoch = _epoch(date.fromisoformat(entry_date_str))
    crashed_bars = [
        Bar(b.time, b.open, b.high, b.low * 0.4, b.close)
        if b.time > entry_epoch and b.time <= entry_epoch + 5 * 86400
        else b
        for b in bars
    ]
    sl_recs = extract_recent_entries_ha_ma(
        crashed_bars,
        HaMaParams(allocation=100.0, fee_pct=0.0, sl_pct=15.0, time_stop_bars=500),
        as_of_date="2025-09-30",
        lookback_days=2000,
        now_epoch_seconds=now_ep,
    )
    assert len(sl_recs) == 1
    assert sl_recs[0].trade_status == "closed_sl"


def test_golden_fixture_matches_python_engine() -> None:
    fixture_path = Path(__file__).parent / "fixtures" / "ha_ma_golden.json"
    if not fixture_path.exists():
        # Should always exist after generation
        raise AssertionError(f"Missing fixture {fixture_path}")
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    bars = [Bar(**b) for b in data["bars"]]
    now_ep = int(data["now_epoch_seconds"])
    params = HaMaParams(
        allocation=float(data["params"]["allocation"]),
        fee_pct=float(data["params"]["fee_pct"]),
        sl_pct=float(data["params"]["sl_pct"]),
        time_stop_bars=int(data["params"]["time_stop_bars"]),
    )
    recs = extract_recent_entries_ha_ma(
        bars,
        params,
        as_of_date=data["as_of_date"],
        lookback_days=2000,
        now_epoch_seconds=now_ep,
    )
    actual = [
        {
            "strategy_id": r.strategy_id,
            "entry_kind": r.entry_kind,
            "signal_date": r.signal_date,
            "entry_date": r.entry_date,
            "entry_price": round(r.entry_price, 6) if r.entry_price is not None else None,
            "trade_status": r.trade_status,
            "exit_date": r.exit_date,
            "exit_price": round(r.exit_price, 6) if r.exit_price is not None else None,
        }
        for r in recs
    ]
    assert actual == data["expected_entries"]

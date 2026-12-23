from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.models import Candle
from app.strategies.norm200 import (
    Norm200Params,
    PreparedNorm200Series,
    RollingLogStat,
    iso_date_to_epoch,
    prepare_norm200_series,
    simulate_buy_hold_horizon,
    solve_xirr_pct_brent,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "norm200_golden.json"


def _load_fixture() -> dict[str, object]:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_norm200_golden_parity_matches_frontend_ts() -> None:
    fixture = _load_fixture()
    now_epoch = int(fixture["now_epoch_seconds"])  # type: ignore[arg-type]
    cases = fixture["cases"]
    assert isinstance(cases, list) and len(cases) >= 3

    for tc in cases:
        candles = [Candle.model_validate(c) for c in tc["candles"]]
        p = tc["params"]
        params = Norm200Params(
            allocation=p["allocation"],
            fee_pct=p["fee_pct"],
            sl_pct=p["sl_pct"],
            time_stop_bars=p["time_stop_bars"],
            re_arm_depth=p["re_arm_depth"],
        )
        prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
        result = simulate_buy_hold_horizon(
            prepared,
            params,
            p["start_date"],
            strict_pre_start_gate=True,
        )
        exp = tc["expected"]
        assert result.eligible is True, tc["name"]
        assert result.entry_count == exp["entry_count"], tc["name"]
        assert result.first_entry_date == exp["first_entry_date"], tc["name"]
        assert result.end_date == exp["end_date"], tc["name"]
        assert result.capital_deployed == pytest.approx(exp["capital_deployed"], rel=1e-9, abs=1e-6)
        assert result.entry_fees == pytest.approx(exp["entry_fees"], rel=1e-9, abs=1e-6)
        assert result.current_value == pytest.approx(exp["current_value"], rel=1e-9, abs=1e-6)
        assert result.bh_profit == pytest.approx(exp["bh_profit"], rel=1e-9, abs=1e-6)

        py_xirr = solve_xirr_pct_brent(result.cashflows_by_date)
        if exp["xirr_pct"] is None:
            assert py_xirr is None
        else:
            assert py_xirr is not None
            assert py_xirr == pytest.approx(exp["xirr_pct"], abs=1e-4), tc["name"]


def test_strict_pre_start_history_gate_rejects_late_ipo() -> None:
    fixture = _load_fixture()
    now_epoch = int(fixture["now_epoch_seconds"])  # type: ignore[arg-type]
    tc = fixture["cases"][0]  # type: ignore[index]
    candles = [Candle.model_validate(c) for c in tc["candles"]]  # Starts 2020-01-02
    prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
    params = Norm200Params()

    # Requesting start before indicators warmed up (first ~218 bars)
    # must be ineligible under strict gate.
    res_strict = simulate_buy_hold_horizon(
        prepared, params, "2020-02-01", strict_pre_start_gate=True
    )
    assert res_strict.eligible is False
    assert res_strict.entry_count == 0

    # With strict gate disabled, asset would be admitted once warmed up
    res_relaxed = simulate_buy_hold_horizon(
        prepared, params, "2020-02-01", strict_pre_start_gate=False
    )
    assert res_relaxed.eligible is True


def test_brent_xirr_respects_365_day_gate_and_handles_edge_cases() -> None:
    # Span < 365 days -> None
    assert solve_xirr_pct_brent({"2025-01-01": -1000.0, "2025-12-30": 1200.0}) is None

    # Exact 2x over leap year 2024-01-01 -> 2025-01-01 (366 days on 365.25d basis)
    rate = solve_xirr_pct_brent({"2024-01-01": -1000.0, "2025-01-01": 2000.0})
    assert rate is not None
    expected = (2.0 ** (365.25 / 366.0) - 1.0) * 100.0
    assert rate == pytest.approx(expected, abs=1e-6)

    # All-negative or single cashflow -> None
    assert solve_xirr_pct_brent({"2024-01-01": -100.0}) is None
    assert solve_xirr_pct_brent({"2024-01-01": -100.0, "2025-06-01": -50.0}) is None

    # High-growth multi-decade asset requiring expanded upper bound (>10000%)
    high = solve_xirr_pct_brent({"2024-01-01": -10.0, "2025-01-02": 1500.0})
    assert high is not None
    assert high > 10000.0


def test_start_year_metrics_for_golden_fixtures_and_zero_entry_start_year() -> None:
    fixture = _load_fixture()
    now_epoch = int(fixture["now_epoch_seconds"])  # type: ignore[arg-type]
    cases = fixture["cases"]
    assert isinstance(cases, list)

    for tc in cases:
        candles = [Candle.model_validate(c) for c in tc["candles"]]
        p = tc["params"]
        params = Norm200Params(
            allocation=p["allocation"],
            fee_pct=p["fee_pct"],
            sl_pct=p["sl_pct"],
            time_stop_bars=p["time_stop_bars"],
            re_arm_depth=p["re_arm_depth"],
        )
        prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
        result = simulate_buy_hold_horizon(
            prepared,
            params,
            p["start_date"],
            strict_pre_start_gate=True,
        )
        start_year = p["start_date"][:4]
        assert result.start_year_end_date is not None
        assert result.start_year_end_date.startswith(start_year)

        # Standalone check: replay strictly with candles <= start_year-12-31
        capped_candles = [
            c for c in candles if c.time < iso_date_to_epoch(f"{int(start_year) + 1}-01-01")
        ]
        prepared_sy = prepare_norm200_series(capped_candles, now_epoch_seconds=now_epoch)
        sy_only = simulate_buy_hold_horizon(
            prepared_sy,
            params,
            p["start_date"],
            strict_pre_start_gate=True,
        )
        assert result.start_year_entry_count == sy_only.entry_count, tc["name"]
        assert result.start_year_capital_deployed == pytest.approx(
            sy_only.capital_deployed, rel=1e-9, abs=1e-6
        ), tc["name"]
        assert result.start_year_entry_fees == pytest.approx(
            sy_only.entry_fees, rel=1e-9, abs=1e-6
        ), tc["name"]
        assert result.start_year_current_value == pytest.approx(
            sy_only.current_value, rel=1e-9, abs=1e-6
        ), tc["name"]
        assert result.start_year_bh_profit == pytest.approx(
            sy_only.bh_profit, rel=1e-9, abs=1e-6
        ), tc["name"]

        if tc["name"] == "crash_sl20_rearm12":
            # 0 entries in 2022 while full horizon has 3 entries starting 2023-02-14
            assert result.start_year_entry_count == 0
            assert result.start_year_capital_deployed == 0.0
            assert result.start_year_bh_profit == 0.0
            assert result.entry_count == 3


def test_start_year_matches_full_ytd_when_all_bars_in_start_year() -> None:
    fixture = _load_fixture()
    now_epoch = int(fixture["now_epoch_seconds"])  # type: ignore[arg-type]
    tc = fixture["cases"][0]  # type: ignore[index]
    candles = [Candle.model_validate(c) for c in tc["candles"]]
    last_year = datetime.fromtimestamp(candles[-1].time, UTC).year
    params = Norm200Params()
    prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
    res = simulate_buy_hold_horizon(
        prepared, params, f"{last_year}-01-01", strict_pre_start_gate=True
    )
    assert res.eligible is True
    assert res.start_year_end_date == res.end_date
    assert res.start_year_entry_count == res.entry_count
    assert res.start_year_capital_deployed == pytest.approx(res.capital_deployed, abs=1e-9)
    assert res.start_year_bh_profit == pytest.approx(res.bh_profit, abs=1e-9)


def test_start_year_excludes_dec31_signal_filled_next_year_and_includes_dec31_fill() -> None:
    # Bar 0: 2023-12-27 (z = -1.5, below -1)
    # Bar 1: 2023-12-28 (z = -0.5, cross up >= -1 -> pending entry for 2023-12-29)
    # Wait: simplify so signal on 2023-12-30 fills on 2023-12-31 open!
    # Bar 0: 2023-12-29 (z = -1.5, below -1)
    # Bar 1: 2023-12-30 (z = -0.5, cross up >= -1 with speed > avg -> pending entry for 2023-12-31)
    # Bar 2: 2023-12-31 (fills bar 1 entry at open=100, close=120 -> MUST be in 2023!)
    # Bar 3: 2024-01-02 (z crosses up after re-arm on 2023-12-31? Test separate next-year fill!)
    dates = ["2023-12-28", "2023-12-29", "2023-12-30", "2023-12-31", "2024-01-02", "2024-01-03"]
    times = [iso_date_to_epoch(d) for d in dates]
    opens = [100.0, 100.0, 100.0, 100.0, 130.0, 140.0]
    highs = [105.0, 105.0, 105.0, 125.0, 145.0, 205.0]
    lows = [95.0, 95.0, 95.0, 95.0, 125.0, 135.0]
    closes = [100.0, 100.0, 100.0, 120.0, 140.0, 200.0]

    # Bar 0: -1.5; Bar 1: -1.5; Bar 2 (Dec 30): -0.5 (signals -> fills Dec 31 open=100, close=120)
    # Verify Dec 31 fill is included and marked to Dec 31 close=120.
    z_scores = [-1.5, -1.5, -0.5, -2.0, -0.5, 0.2]
    norm_stats = {
        t: RollingLogStat(time=t, value=1.0, mean_ln=0.0, std_ln=0.1, z_score=z, window_size=20)
        for t, z in zip(times, z_scores, strict=True)
    }
    speed_by_time = {t: 1.0 for t in times}
    speed_avg_by_time = {t: 0.0 for t in times}

    prepared = PreparedNorm200Series(
        times=times,
        isos=dates,
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        norm_stats_by_time=norm_stats,
        speed200_by_time=speed_by_time,
        speed200_avg20_by_time=speed_avg_by_time,
        earliest_ready_index=0,
        last_bar_iso=dates[-1],
        last_close=closes[-1],
        has_sufficient_indicators=True,
    )
    params = Norm200Params(allocation=100.0, fee_pct=0.0, sl_pct=50.0, re_arm_depth=1.5)
    res = simulate_buy_hold_horizon(prepared, params, "2023-01-01", strict_pre_start_gate=True)

    assert res.eligible is True
    assert res.entry_count == 2
    assert res.start_year_entry_count == 1
    assert res.start_year_end_date == "2023-12-31"
    assert res.start_year_capital_deployed == pytest.approx(100.0, abs=1e-9)
    # 1 lot bought at 100.0 on 2023-12-31 open, marked to 2023-12-31 close of 120.0 -> profit +20.0
    assert res.start_year_current_value == pytest.approx(120.0, abs=1e-9)
    assert res.start_year_bh_profit == pytest.approx(20.0, abs=1e-9)
    # Full horizon: lot 1 (100 -> 200 = +100) + lot 2 (140 -> 200 = +42.857...)
    assert res.bh_profit == pytest.approx(100.0 + (100.0 / 140.0) * 200.0 - 100.0, abs=1e-6)

    # Separate case: signal on 2023-12-31 close fills on 2024-01-02 open -> MUST NOT be in 2023!
    dates_ny = ["2023-12-30", "2023-12-31", "2024-01-02"]
    times_ny = [iso_date_to_epoch(d) for d in dates_ny]
    z_ny = [-1.5, -0.5, 0.2]
    prepared_ny = PreparedNorm200Series(
        times=times_ny,
        isos=dates_ny,
        opens=[100.0, 100.0, 130.0],
        highs=[105.0, 105.0, 205.0],
        lows=[95.0, 95.0, 125.0],
        closes=[100.0, 100.0, 200.0],
        norm_stats_by_time={
            t: RollingLogStat(time=t, value=1.0, mean_ln=0.0, std_ln=0.1, z_score=z, window_size=20)
            for t, z in zip(times_ny, z_ny, strict=True)
        },
        speed200_by_time={t: 1.0 for t in times_ny},
        speed200_avg20_by_time={t: 0.0 for t in times_ny},
        earliest_ready_index=0,
        last_bar_iso=dates_ny[-1],
        last_close=200.0,
        has_sufficient_indicators=True,
    )
    res_ny = simulate_buy_hold_horizon(
        prepared_ny, params, "2023-01-01", strict_pre_start_gate=True
    )
    assert res_ny.eligible is True
    assert res_ny.entry_count == 1
    assert res_ny.start_year_entry_count == 0
    assert res_ny.start_year_end_date == "2023-12-31"
    assert res_ny.start_year_bh_profit == 0.0

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models import Candle
from app.strategies.norm200 import (
    Norm200Params,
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

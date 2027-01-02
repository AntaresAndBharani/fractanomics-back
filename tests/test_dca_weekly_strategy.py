from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.models import BuyHoldHorizonsStreamRequest, Candle, PortfolioInterval
from app.services.horizon_service import HorizonService
from app.strategies.dca_weekly import (
    STRATEGY_ID_DCA_WEEKLY,
    DcaWeeklyParams,
    prepare_dca_weekly_series,
    simulate_buy_hold_horizon_dca_weekly,
)
from app.strategies.registry import STRATEGY_IDS, get_all_strategies

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "dca_weekly_golden.json"


def _ep(date_iso: str) -> int:
    y, m, d = (int(part) for part in date_iso.split("-"))
    return int(datetime(y, m, d, tzinfo=UTC).timestamp())


def _candle(date_iso: str, close: float) -> Candle:
    return Candle(
        time=_ep(date_iso),
        open=close,
        high=close + 1.0,
        low=max(0.01, close - 1.0),
        close=close,
    )


def test_dca_weekly_golden_fixture_parity() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["cases"]

    for case in fixture["cases"]:
        candles = [Candle.model_validate(c) for c in case["candles"]]
        prepared = prepare_dca_weekly_series(
            candles,
            now_epoch_seconds=case["now_epoch_seconds"],
        )
        params = DcaWeeklyParams(
            allocation=case["params"]["allocation"],
            fee_pct=case["params"]["fee_pct"],
        )
        result = simulate_buy_hold_horizon_dca_weekly(
            prepared,
            params,
            case["horizon_start_iso"],
            strict_pre_start_gate=True,
        )
        exp = case["expected"]
        assert result.eligible is exp["eligible"], case["name"]
        assert result.entry_count == exp["entry_count"], case["name"]
        assert result.capital_deployed == pytest.approx(exp["capital_deployed"], abs=1e-9)
        assert result.entry_fees == pytest.approx(exp["entry_fees"], abs=1e-9)
        assert result.current_value == pytest.approx(exp["current_value"], abs=1e-9)
        assert result.bh_profit == pytest.approx(exp["bh_profit"], abs=1e-9)
        assert result.end_date == exp["end_date"], case["name"]

        actual_buy_dates = [
            prepared.isos[idx]
            for idx in prepared.buy_bar_indices
            if prepared.isos[idx] >= case["horizon_start_iso"]
        ]
        assert actual_buy_dates == exp["buy_dates"], case["name"]
        assert result.first_entry_date == exp["buy_dates"][0], case["name"]

        # Cashflows must sum to bh_profit (outflows negative, ending value positive)
        assert sum(result.cashflows_by_date.values()) == pytest.approx(result.bh_profit, abs=1e-9)


def test_dca_weekly_excluded_from_recent_entries_registry() -> None:
    assert STRATEGY_ID_DCA_WEEKLY not in STRATEGY_IDS
    assert all(d.strategy_id != STRATEGY_ID_DCA_WEEKLY for d in get_all_strategies())


def test_dca_weekly_strict_pre_start_gate_and_empty_series() -> None:
    # Empty series
    empty = prepare_dca_weekly_series([], now_epoch_seconds=_ep("2025-05-03"))
    assert not empty.has_sufficient_history
    res_empty = simulate_buy_hold_horizon_dca_weekly(empty, DcaWeeklyParams(), "2025-01-01")
    assert not res_empty.eligible

    # Series starts strictly after horizon_start_iso -> ineligible with strict gate
    bars = [_candle("2025-01-06", 100.0), _candle("2025-01-10", 100.0)]
    prepared = prepare_dca_weekly_series(bars, now_epoch_seconds=_ep("2025-01-11"))
    res_strict = simulate_buy_hold_horizon_dca_weekly(
        prepared, DcaWeeklyParams(), "2025-01-01", strict_pre_start_gate=True
    )
    assert not res_strict.eligible

    res_lenient = simulate_buy_hold_horizon_dca_weekly(
        prepared, DcaWeeklyParams(), "2025-01-01", strict_pre_start_gate=False
    )
    assert res_lenient.eligible
    assert res_lenient.entry_count == 1
    assert res_lenient.first_entry_date == "2025-01-10"


def test_dca_weekly_params_sanitization() -> None:
    assert DcaWeeklyParams().allocation == 50.0
    p = DcaWeeklyParams(allocation=float("nan"), fee_pct=99.0).sanitized()
    assert p.allocation == 10.0
    assert p.fee_pct == 5.0


def test_dca_weekly_horizon_cache_key_ignores_unused_params() -> None:
    svc = HorizonService(market_service=None)  # type: ignore[arg-type]
    req_a = BuyHoldHorizonsStreamRequest(
        strategy_id="dca_weekly",
        scope_kind="watchlist",
        scope_id="wl-1",
        symbols=["AAPL"],
        params={
            "allocation": 50,
            "fee_pct": 0.1,
            "sl_pct": 10,
            "time_stop_bars": 20,
            "re_arm_depth": 1.0,
        },  # type: ignore[arg-type]
    )
    req_b = BuyHoldHorizonsStreamRequest(
        strategy_id="dca_weekly",
        scope_kind="watchlist",
        scope_id="wl-1",
        symbols=["AAPL"],
        params={
            "allocation": 50,
            "fee_pct": 0.1,
            "sl_pct": 90,
            "time_stop_bars": 500,
            "re_arm_depth": 3.5,
        },  # type: ignore[arg-type]
    )
    req_c = BuyHoldHorizonsStreamRequest(
        strategy_id="dca_weekly",
        scope_kind="watchlist",
        scope_id="wl-1",
        symbols=["AAPL"],
        params={"allocation": 100, "fee_pct": 0.1},  # type: ignore[arg-type]
    )
    assert svc._build_cache_key(req_a, ["AAPL"], "2025-05-01") == svc._build_cache_key(
        req_b, ["AAPL"], "2025-05-01"
    )
    assert svc._build_cache_key(req_a, ["AAPL"], "2025-05-01") != svc._build_cache_key(
        req_c, ["AAPL"], "2025-05-01"
    )


def test_portfolio_interval_accepts_dca_weekly_with_defaults() -> None:
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    iv = PortfolioInterval(
        interval_id="iv-dca-1",
        symbol="SPY",
        strategy_id="dca_weekly",
        strategy_params={"allocation": 50.0, "fee_pct": 0.05},  # type: ignore[arg-type]
        added_at="2026-01-02",
        removed_at=None,
        status="ACTIVE",
        created_at=now,
        updated_at=now,
    )
    assert iv.strategy_id == "dca_weekly"
    assert iv.strategy_params.allocation == 50.0
    assert iv.strategy_params.sl_pct == 50.0
    assert iv.strategy_params.time_stop_bars == 252

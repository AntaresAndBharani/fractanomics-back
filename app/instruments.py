from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Static definition of a supported market instrument and its upstream mappings."""

    symbol: str
    name: str
    category: str
    decimals: int
    primary_provider: str
    primary_symbol: str
    history_provider: str
    history_symbol: str
    fallback_provider: str | None = None
    fallback_symbol: str | None = None
    history_tail_provider: str | None = None
    history_tail_symbol: str | None = None


CORE_INSTRUMENTS: tuple[InstrumentSpec, ...] = (
    InstrumentSpec(
        symbol="US500",
        name="S&P 500 Index",
        category="Equity Index",
        decimals=2,
        primary_provider="yahoo",
        primary_symbol="^GSPC",
        history_provider="yahoo",
        history_symbol="^GSPC",
    ),
    InstrumentSpec(
        symbol="US100",
        name="Nasdaq 100 Index",
        category="Equity Index",
        decimals=2,
        primary_provider="yahoo",
        primary_symbol="^NDX",
        history_provider="yahoo",
        history_symbol="^NDX",
    ),
    InstrumentSpec(
        symbol="XAUUSD",
        name="Gold Futures",
        category="Precious Metals",
        decimals=2,
        primary_provider="yahoo",
        primary_symbol="GC=F",
        history_provider="yahoo",
        history_symbol="GC=F",
    ),
    InstrumentSpec(
        symbol="XAGUSD",
        name="Silver Futures",
        category="Precious Metals",
        decimals=3,
        primary_provider="yahoo",
        primary_symbol="SI=F",
        history_provider="yahoo",
        history_symbol="SI=F",
    ),
    InstrumentSpec(
        symbol="BTCUSD",
        name="Bitcoin Spot",
        category="Crypto 24/7",
        decimals=2,
        primary_provider="binance",
        primary_symbol="BTCUSDT",
        fallback_provider="yahoo",
        fallback_symbol="BTC-USD",
        history_provider="yahoo",
        history_symbol="BTC-USD",
        history_tail_provider="binance",
        history_tail_symbol="BTCUSDT",
    ),
)

_BY_SYMBOL: dict[str, InstrumentSpec] = {item.symbol.upper(): item for item in CORE_INSTRUMENTS}


def get_instrument(symbol: str) -> InstrumentSpec | None:
    """Look up a supported instrument by symbol (case-insensitive)."""
    return _BY_SYMBOL.get(symbol.strip().upper())

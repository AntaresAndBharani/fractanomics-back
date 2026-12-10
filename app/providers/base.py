from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.models import Candle, Interval


class ProviderError(Exception):
    """Raised when an upstream market data provider fails or returns invalid data."""


@dataclass(frozen=True, slots=True)
class QuoteSnapshot:
    """Latest spot/futures quote normalized across upstream providers."""

    price: float
    change: float
    change_percent: float


class MarketDataProvider(Protocol):
    """Pluggable upstream market data provider contract."""

    name: str

    async def fetch_quote(self, upstream_symbol: str) -> QuoteSnapshot:
        """Return latest price and change metrics for an upstream symbol."""

    async def fetch_candles(self, upstream_symbol: str, interval: Interval) -> list[Candle]:
        """Return strictly ascending OHLCV candles for an upstream symbol and interval."""

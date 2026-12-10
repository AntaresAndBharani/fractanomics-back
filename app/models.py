from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Interval = Literal["15m", "1H", "4H", "1D", "1W"]
SUPPORTED_INTERVALS: tuple[Interval, ...] = ("15m", "1H", "4H", "1D", "1W")


class Candle(BaseModel):
    """Normalized OHLCV candle bar with UTC epoch timestamp in seconds."""

    time: int = Field(..., description="UTC epoch timestamp in seconds")
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


class InstrumentSummary(BaseModel):
    """Summary quote item returned in the watchlist endpoint."""

    symbol: str
    name: str
    category: str
    provider: str
    upstream_symbol: str
    decimals: int
    price: float
    change: float
    change_percent: float
    updated_at: datetime
    stale: bool = False


class MarketsResponse(BaseModel):
    """Response payload for GET /api/v1/markets."""

    updated_at: datetime
    stale: bool = False
    warning: str | None = None
    instruments: list[InstrumentSummary]


class CandlesResponse(BaseModel):
    """Response payload for GET /api/v1/markets/{symbol}/candles."""

    symbol: str
    name: str
    category: str
    interval: Interval
    provider: str
    upstream_symbol: str
    decimals: int
    stale: bool = False
    warning: str | None = None
    updated_at: datetime
    candles: list[Candle]


class HealthResponse(BaseModel):
    """Liveness/readiness health payload."""

    status: Literal["ok"] = "ok"
    service: str = "fractanomics-back"
    environment: str
    timestamp: datetime

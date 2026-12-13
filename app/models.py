from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

CandleFlag = Literal["synthetic_ohlc", "roll_suspect"]
CURRENT_SCHEMA_VERSION = 2

Interval = Literal["1D", "1W", "2W", "1M", "2M", "3M", "1Y", "2Y", "3Y"]
SUPPORTED_INTERVALS: tuple[Interval, ...] = (
    "1D",
    "1W",
    "2W",
    "1M",
    "2M",
    "3M",
    "1Y",
    "2Y",
    "3Y",
)


class Candle(BaseModel):
    """Normalized OHLCV candle bar with UTC epoch timestamp in seconds."""

    time: int = Field(..., description="UTC epoch timestamp in seconds (may be negative pre-1970)")
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    flags: list[CandleFlag] = Field(default_factory=list)


class DailyHistorySnapshot(BaseModel):
    """Persisted canonical 1D full-history snapshot stored in GCS or local disk."""

    schema_version: int = CURRENT_SCHEMA_VERSION
    symbol: str
    provider: str
    upstream_symbol: str
    synced_at: datetime
    candles: list[Candle]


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

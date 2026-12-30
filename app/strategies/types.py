from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

RECENT_ENTRY_LOOKBACK_DAYS = 14
RECENT_SIGNAL_MAX_STALENESS_DAYS = 5


class CandleLike(Protocol):
    """Minimal OHLC bar protocol satisfied by both Pydantic Candle and FastCandle."""

    @property
    def time(self) -> int: ...

    @property
    def open(self) -> float: ...

    @property
    def high(self) -> float: ...

    @property
    def low(self) -> float: ...

    @property
    def close(self) -> float: ...


@dataclass(frozen=True, slots=True)
class RecentEntryRecord:
    """A recent executed entry or pending next-open entry signal for one symbol."""

    strategy_id: str
    entry_kind: str  # "signal" | "executed"
    signal_date: str
    entry_date: str | None
    entry_price: float | None
    current_price: float
    return_since_entry_pct: float | None
    trade_status: str  # signal_pending | open | closed_tp | closed_sl | closed_time_stop
    exit_date: str | None
    exit_price: float | None
    z_score: float | None
    norm_value: float | None
    last_closed_date: str
    age_calendar_days: int

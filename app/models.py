from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.instruments import AssetClass, CatalogGroup, validate_dynamic_symbol

CandleFlag = Literal["synthetic_ohlc", "roll_suspect"]
CURRENT_SCHEMA_VERSION = 2
PORTFOLIO_SCHEMA_VERSION = 1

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
    # Optional self-describing metadata (populated on dynamic on-demand snapshots).
    name: str | None = None
    category: str | None = None
    currency: str | None = None
    asset_class: AssetClass | None = None
    group: CatalogGroup | None = None
    decimals: int | None = None
    trading_days_per_week: Literal[5, 7] | None = None


class CatalogInstrument(BaseModel):
    """Static or dynamic instrument metadata returned by GET /api/v1/markets/catalog."""

    symbol: str
    name: str
    category: str
    group: CatalogGroup
    asset_class: AssetClass
    currency: str = "USD"
    decimals: int = 2
    provider: str
    upstream_symbol: str
    default_pinned: bool = False
    curated: bool = True
    indices: list[str] = Field(default_factory=list)
    country: str | None = None
    market_cap: float | None = Field(default=None, ge=0)


class CatalogResponse(BaseModel):
    """Response payload for GET /api/v1/markets/catalog."""

    count: int
    instruments: list[CatalogInstrument]


class SearchResultItem(BaseModel):
    """Eligible instrument discovery item returned by GET /api/v1/markets/search."""

    symbol: str
    name: str
    category: str
    group: CatalogGroup
    asset_class: AssetClass
    currency: str = "USD"
    decimals: int = 2
    provider: str
    upstream_symbol: str
    exchange: str | None = None
    curated: bool = False
    indices: list[str] = Field(default_factory=list)


class MarketSearchResponse(BaseModel):
    """Response payload for GET /api/v1/markets/search."""

    query: str
    results: list[SearchResultItem]


class InstrumentSummary(BaseModel):
    """Summary quote item returned in the watchlist endpoint."""

    symbol: str
    name: str
    category: str
    provider: str
    upstream_symbol: str
    decimals: int
    currency: str = "USD"
    group: CatalogGroup = "indices"
    asset_class: AssetClass = "equity_index"
    default_pinned: bool = False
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
    currency: str = "USD"
    stale: bool = False
    warning: str | None = None
    updated_at: datetime
    candles: list[Candle]


CANDLE_FLAG_BITS: dict[CandleFlag, int] = {
    "synthetic_ohlc": 1,
    "roll_suspect": 2,
}


def _compact_price(value: float) -> float:
    return round(value, 4) if abs(value) >= 1.0 else round(value, 8)


def _compact_volume(value: float) -> int | float:
    return int(round(value)) if abs(value) >= 1.0 else round(value, 6)


def encode_compact_candle(candle: Candle) -> list[int | float]:
    """Encode a candle as `[t, o, h, l, c, v]` (or with trailing flag bitmask when non-empty)."""
    mask = 0
    for flag in candle.flags:
        mask |= CANDLE_FLAG_BITS.get(flag, 0)
    base: list[int | float] = [
        candle.time,
        _compact_price(candle.open),
        _compact_price(candle.high),
        _compact_price(candle.low),
        _compact_price(candle.close),
        _compact_volume(candle.volume),
    ]
    if mask:
        base.append(mask)
    return base


class CandleBundleAsset(BaseModel):
    """Compact 1D full-history entry stored inside a market candle bundle."""

    name: str
    category: str
    provider: str
    upstream_symbol: str
    decimals: int
    currency: str = "USD"
    updated_at: datetime
    c: list[list[int | float]]


class CandleBundleResponse(BaseModel):
    """Compact 1D market candle bundle returned by GET /api/v1/markets/candles/bundle."""

    schema_version: Literal[1] = 1
    scope: str
    interval: Literal["1D"] = "1D"
    trading_day_utc: str
    built_at: datetime
    symbol_count: int
    part: int = 0
    total_parts: int = 1
    total_scope_symbols: int | None = None
    missing_symbols: list[str] = Field(default_factory=list)
    assets: dict[str, CandleBundleAsset]


class HealthResponse(BaseModel):
    """Liveness/readiness health payload."""

    status: Literal["ok"] = "ok"
    service: str = "fractanomics-back"
    environment: str
    timestamp: datetime


StrategyIdLiteral = Literal["norm200_1s", "ha_ma_1m", "dca_weekly"]


class PortfolioStrategyParams(BaseModel):
    """Per-asset strategy snapshot persisted with a portfolio interval."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    allocation: float = Field(ge=10.0, le=10_000_000.0)
    fee_pct: float = Field(ge=0.0, le=5.0)
    sl_pct: float = Field(default=50.0, ge=1.0, le=99.0)
    time_stop_bars: int = Field(default=252, ge=5, le=2500)
    re_arm_depth: float = Field(default=1.5, ge=1.0, le=4.0)


class PortfolioInterval(BaseModel):
    """Time-bounded strategy-synced portfolio membership window."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    interval_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    symbol: str = Field(min_length=1, max_length=24)
    strategy_id: StrategyIdLiteral = "norm200_1s"
    strategy_params: PortfolioStrategyParams
    added_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    removed_at: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    status: Literal["ACTIVE", "CLOSED"]
    exit_price_override: float | None = Field(default=None, gt=0)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_interval(self) -> PortfolioInterval:
        self.symbol = validate_dynamic_symbol(self.symbol)

        try:
            added_date = date.fromisoformat(self.added_at)
        except ValueError as exc:
            raise ValueError(f"Invalid added_at calendar date '{self.added_at}'.") from exc

        if self.status == "ACTIVE":
            if self.removed_at is not None:
                raise ValueError("ACTIVE interval must not set removed_at.")
            if self.exit_price_override is not None:
                raise ValueError("ACTIVE interval must not set exit_price_override.")
        else:
            if self.removed_at is None:
                raise ValueError("CLOSED interval requires removed_at.")
            try:
                removed_date = date.fromisoformat(self.removed_at)
            except ValueError as exc:
                raise ValueError(f"Invalid removed_at calendar date '{self.removed_at}'.") from exc
            if removed_date < added_date:
                raise ValueError("removed_at must be on or after added_at.")

        return self


class CustomPortfolioInstrument(BaseModel):
    """Persisted metadata for user-added on-demand assets synced in workspace."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    symbol: str = Field(min_length=1, max_length=24)
    name: str = Field(min_length=1, max_length=120)
    category: str = Field(min_length=1, max_length=64)
    group: CatalogGroup = "etfs"
    asset_class: AssetClass = "etf"
    currency: str = Field(default="USD", min_length=1, max_length=12)
    decimals: int = Field(default=2, ge=0, le=8)
    provider: str = Field(default="yahoo", min_length=1, max_length=32)
    upstream_symbol: str = Field(min_length=1, max_length=32)

    @field_validator("symbol")
    @classmethod
    def _clean_symbol(cls, value: str) -> str:
        return validate_dynamic_symbol(value)


WatchlistRuleMode = Literal["all", "top_n", "top_pct"]


class WatchlistIndexRule(BaseModel):
    """Live dynamic index constituent rule attached to a user watchlist."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    index_id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Z0-9_-]+$")
    mode: WatchlistRuleMode
    value: int | None = Field(default=None, ge=1, le=1000)
    excluded_symbols: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("excluded_symbols")
    @classmethod
    def _validate_excluded_symbols(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for raw in values:
            sym = validate_dynamic_symbol(raw)
            if sym not in seen:
                seen.add(sym)
                deduped.append(sym)
        return deduped

    @model_validator(mode="after")
    def _validate_rule(self) -> WatchlistIndexRule:
        if self.mode == "all":
            if self.value is not None:
                raise ValueError("Rule mode 'all' must not set value.")
        elif self.mode == "top_pct":
            if self.value is None or self.value < 1 or self.value > 100:
                raise ValueError("Rule mode 'top_pct' requires value between 1 and 100.")
        elif self.value is None or self.value < 1 or self.value > 1000:
            raise ValueError("Rule mode 'top_n' requires value between 1 and 1000.")
        return self


class PortfolioWatchlist(BaseModel):
    """Named user-managed watchlist persisted in the workspace portfolio document."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=40)
    symbols: list[str] = Field(default_factory=list, max_length=1000)
    rules: list[WatchlistIndexRule] = Field(default_factory=list, max_length=20)
    is_default: bool = False

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Watchlist name cannot be empty.")
        if len(cleaned) > 40:
            raise ValueError("Watchlist name must be at most 40 characters.")
        return cleaned

    @field_validator("symbols")
    @classmethod
    def _validate_symbols(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for raw in values:
            sym = validate_dynamic_symbol(raw)
            if sym not in seen:
                seen.add(sym)
                deduped.append(sym)
        return deduped

    @model_validator(mode="after")
    def _validate_rules(self) -> PortfolioWatchlist:
        seen_indices: set[str] = set()
        for rule in self.rules:
            if rule.index_id in seen_indices:
                raise ValueError(
                    f"Duplicate rule index_id '{rule.index_id}' in watchlist '{self.id}'."
                )
            seen_indices.add(rule.index_id)
        return self


class PortfolioDocument(BaseModel):
    """Canonical workspace portfolio document persisted per hashed workspace key."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    schema_version: int = Field(default=PORTFOLIO_SCHEMA_VERSION, ge=1, le=1)
    updated_at: datetime
    intervals: list[PortfolioInterval] = Field(default_factory=list, max_length=500)
    pinned_symbols: list[str] = Field(default_factory=list, max_length=200)
    custom_instruments: list[CustomPortfolioInstrument] = Field(
        default_factory=list, max_length=200
    )
    watchlists: list[PortfolioWatchlist] = Field(default_factory=list, max_length=20)

    @field_validator("pinned_symbols")
    @classmethod
    def _validate_pinned_symbols(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for raw in values:
            sym = validate_dynamic_symbol(raw)
            if sym not in seen:
                seen.add(sym)
                deduped.append(sym)
        return deduped

    @model_validator(mode="after")
    def _validate_intervals(self) -> PortfolioDocument:
        seen_ids: set[str] = set()
        by_symbol: dict[str, list[PortfolioInterval]] = {}
        for item in self.intervals:
            if item.interval_id in seen_ids:
                raise ValueError(f"Duplicate interval_id '{item.interval_id}'.")
            seen_ids.add(item.interval_id)
            by_symbol.setdefault(item.symbol, []).append(item)

        for sym, items in by_symbol.items():
            active = [item for item in items if item.status == "ACTIVE"]
            if len(active) > 1:
                raise ValueError(f"Symbol '{sym}' cannot have more than one ACTIVE interval.")

            closed = sorted(
                (item for item in items if item.status == "CLOSED"),
                key=lambda item: (item.added_at, item.removed_at or ""),
            )
            for idx in range(1, len(closed)):
                prev = closed[idx - 1]
                curr = closed[idx]
                assert prev.removed_at is not None
                if prev.removed_at >= curr.added_at:
                    raise ValueError(
                        f"Overlapping closed intervals for '{sym}': "
                        f"{prev.added_at}..{prev.removed_at} vs {curr.added_at}."
                    )
            if active and closed:
                last_closed = closed[-1]
                assert last_closed.removed_at is not None
                if last_closed.removed_at >= active[0].added_at:
                    raise ValueError(
                        f"ACTIVE interval for '{sym}' ({active[0].added_at}) overlaps "
                        f"prior closed interval ending {last_closed.removed_at}."
                    )

        seen_custom: set[str] = set()
        deduped_custom: list[CustomPortfolioInstrument] = []
        for custom in self.custom_instruments:
            if custom.symbol not in seen_custom:
                seen_custom.add(custom.symbol)
                deduped_custom.append(custom)
        self.custom_instruments = deduped_custom

        seen_wl_ids: set[str] = set()
        seen_wl_names: set[str] = set()
        default_count = 0
        for wl in self.watchlists:
            if wl.id in seen_wl_ids:
                raise ValueError(f"Duplicate watchlist id '{wl.id}'.")
            seen_wl_ids.add(wl.id)
            lower_name = wl.name.lower()
            if lower_name in seen_wl_names:
                raise ValueError(f"Duplicate watchlist name '{wl.name}'.")
            seen_wl_names.add(lower_name)
            if wl.is_default:
                default_count += 1
        if default_count > 1:
            raise ValueError("Portfolio document cannot have more than one default watchlist.")

        return self


class PortfolioEnvelopeResponse(BaseModel):
    """API response envelope pairing portfolio data with its CAS version."""

    version: str
    portfolio: PortfolioDocument


HorizonId = Literal["ytd", "y1", "y2", "y3", "y5", "y10", "y20"]
HorizonStatus = Literal["pending", "ready", "zero_entries", "no_eligible_assets", "error"]

HORIZON_ORDER: tuple[HorizonId, ...] = ("ytd", "y1", "y2", "y3", "y5", "y10", "y20")


class BuyHoldHorizonsParamsRequest(BaseModel):
    """Strategy parameters for multi-horizon B&H simulation (intentionally excludes startDate)."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")

    allocation: float = Field(default=100.0, ge=10.0, le=10_000_000.0)
    fee_pct: float = Field(default=0.0, ge=0.0, le=5.0)
    sl_pct: float = Field(default=50.0, ge=1.0, le=99.0)
    time_stop_bars: int = Field(default=252, ge=5, le=2500)
    re_arm_depth: float = Field(default=1.5, ge=1.0, le=4.0)


class BuyHoldHorizonsStreamRequest(BaseModel):
    """Request payload for POST /api/v1/strategies/buy-hold-horizons/stream."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")

    strategy_id: StrategyIdLiteral = "norm200_1s"
    scope_kind: Literal["market", "watchlist"] = "watchlist"
    scope_id: str = Field(min_length=1, max_length=128)
    symbols: list[str] = Field(default_factory=list, max_length=2000)
    excluded_symbols: list[str] = Field(default_factory=list, max_length=2000)
    params: BuyHoldHorizonsParamsRequest = Field(default_factory=BuyHoldHorizonsParamsRequest)
    horizon_ids: list[HorizonId] | None = Field(default=None, max_length=7)

    @field_validator("symbols", "excluded_symbols")
    @classmethod
    def _normalize_symbol_list(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip().upper()
            if not cleaned or cleaned in seen:
                continue
            validate_dynamic_symbol(cleaned)
            seen.add(cleaned)
            out.append(cleaned)
        return out


class BuyHoldHorizonDescriptor(BaseModel):
    """Horizon header descriptor emitted in stream meta frames."""

    horizon_id: HorizonId
    horizon_label: str
    requested_start_date: str


class BuyHoldHorizonResult(BaseModel):
    """Aggregated pooled Buy & Hold Profit metrics for a single horizon."""

    horizon_id: HorizonId
    horizon_label: str
    requested_start_date: str
    effective_start_date: str | None = None
    end_date: str | None = None
    elapsed_years: float | None = None
    capital_span_days: int | None = None
    status: HorizonStatus
    return_basis: Literal["split_adj_price_only"] = "split_adj_price_only"
    entries_count: int = 0
    capital_deployed: float = 0.0
    entry_fees: float = 0.0
    current_value: float = 0.0
    bh_profit: float = 0.0
    total_return_pct: float | None = None
    xirr_pct: float | None = None
    start_year_end_date: str | None = None
    start_year_entries_count: int = 0
    start_year_capital_deployed: float = 0.0
    start_year_entry_fees: float = 0.0
    start_year_current_value: float = 0.0
    start_year_bh_profit: float = 0.0
    start_year_return_pct: float | None = None
    eligible_count: int = 0
    market_total_assets: int = 0
    excluded_count: int = 0
    excluded_symbols: list[str] = Field(default_factory=list)
    missing_data_count: int = 0
    error: str | None = None


RecentEntryWindow = Literal["today", "3d", "1w", "2w"]
RECENT_ENTRY_WINDOW_ORDER: tuple[RecentEntryWindow, ...] = ("today", "3d", "1w", "2w")
RecentEntryKind = Literal["signal", "executed"]
RecentEntryTradeStatus = Literal[
    "signal_pending", "open", "closed_tp", "closed_sl", "closed_time_stop"
]


class StrategyDescriptorResponse(BaseModel):
    """Implemented strategy descriptor."""

    strategy_id: str
    name: str
    short_name: str


class RecentEntriesStreamRequest(BaseModel):
    """Request payload for POST /api/v1/strategies/recent-entries/stream."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    strategy_ids: list[str] | None = Field(default=None, max_length=32)
    extra_symbols: list[str] = Field(default_factory=list, max_length=200)
    refresh: bool = False

    @field_validator("strategy_ids")
    @classmethod
    def _validate_strategy_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        from app.strategies.registry import STRATEGY_IDS  # lazy: avoid import cycle

        out: list[str] = []
        for raw in value:
            cleaned = raw.strip()
            if cleaned not in STRATEGY_IDS:
                raise ValueError(f"Unknown strategy id '{raw}'.")
            if cleaned not in out:
                out.append(cleaned)
        return out

    @field_validator("extra_symbols")
    @classmethod
    def _normalize_extra_symbols(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            cleaned = raw.strip().upper()
            if not cleaned or cleaned in seen:
                continue
            validate_dynamic_symbol(cleaned)
            seen.add(cleaned)
            out.append(cleaned)
        return out


class RecentEntryItemResponse(BaseModel):
    """One recent entry / pending signal for a symbol and strategy."""

    symbol: str
    name: str
    group: str | None = None
    category: str | None = None
    indices: list[str] = Field(default_factory=list)
    currency: str = "USD"
    decimals: int = 2
    market_cap: float | None = None
    curated: bool = True
    strategy_id: str
    entry_kind: RecentEntryKind
    signal_date: str
    entry_date: str | None = None
    entry_price: float | None = None
    current_price: float
    return_since_entry_pct: float | None = None
    trade_status: RecentEntryTradeStatus
    exit_date: str | None = None
    exit_price: float | None = None
    z_score: float | None = None
    norm_value: float | None = None
    last_closed_date: str
    age_calendar_days: int
    windows: list[RecentEntryWindow]
    earliest_window: RecentEntryWindow


class RecentEntriesCountsResponse(BaseModel):
    """Aggregate counts for KPI cards."""

    by_window: dict[str, int]
    by_strategy: dict[str, int]
    total_entries: int
    unique_assets: int


class RecentEntriesPayloadResponse(BaseModel):
    """Final recent-entries result payload."""

    as_of_date: str
    built_at: str
    cached: bool = False
    scanned_count: int
    missing_data_count: int
    total_universe_count: int
    strategies: list[StrategyDescriptorResponse]
    counts: RecentEntriesCountsResponse
    entries: list[RecentEntryItemResponse]


class AuthUserResponse(BaseModel):
    """Public profile of the currently authenticated portal user."""

    user_id: str
    username: str
    email: str
    session_expires_at: datetime
    remember_me: bool = False


class AuthLoginRequest(BaseModel):
    """Credentials payload for username/password login."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=128)
    remember_me: bool = False


class AuthChangePasswordRequest(BaseModel):
    """Authenticated password update payload."""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class AuthMessageResponse(BaseModel):
    """Generic safe confirmation payload for auth operations."""

    ok: bool = True
    message: str


class LegacyPortfolioImportResponse(BaseModel):
    """Result envelope for one-time legacy pairing-key portfolio migration."""

    imported: bool
    already_exists: bool = False
    message: str
    version: str | None = None
    portfolio: PortfolioDocument | None = None


IBKR_SNAPSHOT_SCHEMA_VERSION: Literal[1] = 1


class IbkrConnectionUpsertRequest(BaseModel):
    """Create or update an encrypted IBKR Flex Web Service v3 connection."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    flex_token: str | None = Field(default=None, min_length=4, max_length=256)
    query_id: str = Field(min_length=1, max_length=64)
    token_expires_at: str | None = Field(default=None, max_length=10)
    test_sync: bool = True

    @field_validator("flex_token")
    @classmethod
    def _clean_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) < 4:
            raise ValueError("Flex token must be at least 4 characters.")
        return cleaned

    @field_validator("query_id")
    @classmethod
    def _validate_query_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.isascii() or not cleaned.isdigit():
            raise ValueError("IBKR Flex Query ID must contain digits only.")
        return cleaned

    @field_validator("token_expires_at")
    @classmethod
    def _validate_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        date.fromisoformat(cleaned)
        return cleaned


class IbkrConnectionStatusResponse(BaseModel):
    """Safe IBKR connection status payload (never exposes raw Flex tokens)."""

    connected: bool = False
    has_snapshot: bool = False
    encryption_configured: bool = False
    token_hint: str | None = None
    query_id: str | None = None
    token_expires_at: str | None = None
    token_expiring_soon: bool = False
    token_expired: bool = False
    last_synced_at: str | None = None
    last_sync_source: Literal["flex_api", "xml_upload"] | None = None
    last_sync_error: str | None = None
    last_sync_error_code: str | None = None
    account_ids: list[str] = Field(default_factory=list)


class IbkrResolvedInstrument(BaseModel):
    """Portal instrument metadata resolved for a mapped IBKR holding."""

    model_config = ConfigDict(extra="ignore")

    symbol: str
    name: str
    category: str
    group: CatalogGroup
    asset_class: AssetClass
    currency: str
    decimals: int = 2
    provider: str
    upstream_symbol: str


class IbkrPosition(BaseModel):
    """Normalized open position from an IBKR Activity Flex statement."""

    model_config = ConfigDict(extra="ignore")

    account_id: str
    ibkr_symbol: str
    portal_symbol: str | None = None
    mapped: bool = False
    description: str = ""
    asset_category: str = ""
    listing_exchange: str = ""
    isin: str = ""
    conid: str = ""
    currency: str = "USD"
    quantity: float = 0.0
    multiplier: float = 1.0
    avg_cost: float = 0.0
    eod_price: float = 0.0
    position_value_native: float = 0.0
    position_value_base: float = 0.0
    cost_basis_base: float = 0.0
    cost_basis_available: bool = True
    unrealized_pnl_base: float = 0.0
    unrealized_pnl_pct: float = 0.0
    fx_rate_to_base: float = 1.0
    report_date: str | None = None


class IbkrTrade(BaseModel):
    """Normalized executed trade from an IBKR Activity Flex statement."""

    model_config = ConfigDict(extra="ignore")

    trade_id: str
    account_id: str
    trade_date: str
    date_time: str
    ibkr_symbol: str
    portal_symbol: str | None = None
    mapped: bool = False
    description: str = ""
    asset_category: str = ""
    side: Literal["BUY", "SELL", "OTHER"] = "OTHER"
    quantity: float = 0.0
    trade_price: float = 0.0
    proceeds: float = 0.0
    commission: float = 0.0
    currency: str = "USD"
    realized_pnl_base: float = 0.0
    fx_rate_to_base: float = 1.0


class IbkrCashBalance(BaseModel):
    """Normalized per-currency cash balance from IBKR CashReport."""

    model_config = ConfigDict(extra="ignore")

    account_id: str
    currency: str
    ending_cash: float = 0.0
    fx_rate_to_base: float = 1.0
    base_value: float = 0.0
    interest_ytd: float = 0.0
    dividends_ytd: float = 0.0


class IbkrCashFlow(BaseModel):
    """Normalized dividend, deposit, withdrawal, interest, or tax entry."""

    model_config = ConfigDict(extra="ignore")

    transaction_id: str
    account_id: str
    date: str
    flow_type: str
    ibkr_symbol: str | None = None
    portal_symbol: str | None = None
    description: str = ""
    currency: str = "USD"
    gross_amount: float = 0.0
    withholding_tax: float = 0.0
    net_amount_base: float = 0.0
    fx_rate_to_base: float = 1.0


class IbkrNavPoint(BaseModel):
    """Chronological NAV equity curve snapshot in account base currency."""

    model_config = ConfigDict(extra="ignore")

    date: str
    total_base: float = 0.0
    cash_base: float = 0.0
    stock_base: float = 0.0


class IbkrAccountSummary(BaseModel):
    """Aggregate KPI summary for one IBKR account in base currency."""

    model_config = ConfigDict(extra="ignore")

    account_id: str
    account_alias: str = ""
    base_currency: str = "USD"
    report_date: str | None = None
    nav_base: float = 0.0
    invested_base: float = 0.0
    cash_base: float = 0.0
    unrealized_pnl_base: float = 0.0
    unrealized_pnl_pct: float = 0.0
    realized_pnl_base: float = 0.0
    mapped_positions_count: int = 0
    unmapped_positions_count: int = 0
    cost_basis_positions_count: int = 0
    missing_cost_basis_count: int = 0


class IbkrAccountData(BaseModel):
    """All parsed sections for a single IBKR account."""

    model_config = ConfigDict(extra="ignore")

    summary: IbkrAccountSummary
    positions: list[IbkrPosition] = Field(default_factory=list)
    trades: list[IbkrTrade] = Field(default_factory=list)
    cash_balances: list[IbkrCashBalance] = Field(default_factory=list)
    cash_flows: list[IbkrCashFlow] = Field(default_factory=list)
    nav_history: list[IbkrNavPoint] = Field(default_factory=list)


class IbkrSnapshotDocument(BaseModel):
    """Persisted multi-account IBKR snapshot stored gzipped in AUTH_GCS_BUCKET."""

    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1] = IBKR_SNAPSHOT_SCHEMA_VERSION
    synced_at: str
    source: Literal["flex_api", "xml_upload"]
    statement_from: str | None = None
    statement_to: str | None = None
    accounts: list[IbkrAccountData] = Field(default_factory=list)
    resolved_instruments: list[IbkrResolvedInstrument] = Field(default_factory=list)


class IbkrSyncResponse(BaseModel):
    """Combined status and snapshot returned after Flex sync or XML import."""

    status: IbkrConnectionStatusResponse
    snapshot: IbkrSnapshotDocument

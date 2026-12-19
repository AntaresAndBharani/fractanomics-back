from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.instruments import AssetClass, CatalogGroup, validate_dynamic_symbol
from app.models import Candle, CandleFlag
from app.providers.base import ProviderError, QuoteSnapshot
from app.providers.resample import floor_utc_day, normalize_daily_candles, utc_date_to_epoch

_USER_AGENT = "Mozilla/5.0"
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Yahoo Finance silently downgrades interval=1d&range=max to quarterly/monthly bars.
# Explicit period1/period2 preserves true 1d granularity back to 1927 (^GSPC).
_FULL_HISTORY_PERIOD1 = -2208988800  # 1900-01-01T00:00:00Z
_ALLOWED_YAHOO_QUOTE_TYPES = frozenset({"INDEX", "ETF", "FUTURE", "CRYPTOCURRENCY", "EQUITY"})


class UnsupportedInstrumentError(ProviderError):
    """Raised when a dynamic ticker resolves to a disallowed instrument type (e.g. FX/FUND)."""


@dataclass(frozen=True, slots=True)
class YahooSearchHit:
    symbol: str
    name: str
    quote_type: str
    exchange: str | None = None


@dataclass(frozen=True, slots=True)
class YahooResolvedMeta:
    symbol: str
    name: str
    instrument_type: str
    currency: str
    decimals: int
    asset_class: AssetClass
    group: CatalogGroup
    category: str


def _to_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _extract_regular_trading_period(meta: dict[str, object]) -> tuple[int | None, int | None]:
    ctp = meta.get("currentTradingPeriod")
    if not isinstance(ctp, dict):
        return None, None
    regular = ctp.get("regular")
    if not isinstance(regular, dict):
        return None, None
    start_f = _to_finite_float(regular.get("start"))
    end_f = _to_finite_float(regular.get("end"))
    if start_f is None or end_f is None:
        return None, None
    return int(start_f), int(end_f)


def _resolve_exchange_tz(meta: dict[str, object]) -> tzinfo:
    """Resolve exchange timezone so east-of-UTC daily sessions map to local exchange dates."""
    if str(meta.get("instrumentType") or "").upper() == "CRYPTOCURRENCY":
        return UTC
    tz_name = meta.get("exchangeTimezoneName")
    if isinstance(tz_name, str) and tz_name.strip():
        try:
            return ZoneInfo(tz_name.strip())
        except ZoneInfoNotFoundError:
            pass
    gmtoffset = _to_finite_float(meta.get("gmtoffset"))
    if gmtoffset is not None:
        return timezone(timedelta(seconds=int(gmtoffset)))
    return UTC


def _infer_decimals(price: float | None) -> int:
    if price is None or price <= 0:
        return 2
    if price >= 10:
        return 2
    if price >= 1:
        return 3
    if price >= 0.05:
        return 4
    return 6


def _normalize_yahoo_currency(raw_currency: object) -> tuple[str | None, float]:
    """Normalize Yahoo Finance GBp/GBX pence quotes to GBP pounds without double-scaling.

    Checks raw casing BEFORE uppercasing because Yahoo uses lowercase 'p' ('GBp') for pence
    and uppercase 'P' ('GBP') for pounds. Never touches USX (used intentionally by CBOT futures).
    """
    if not isinstance(raw_currency, str):
        return None, 1.0
    stripped = raw_currency.strip()
    if not stripped:
        return None, 1.0
    if stripped == "GBp" or stripped.upper() == "GBX":
        return "GBP", 0.01
    return stripped.upper(), 1.0


def _classify_yahoo_instrument(
    instrument_type: str,
    name: str,
    symbol: str,
) -> tuple[AssetClass, CatalogGroup, str]:
    upper_type = instrument_type.strip().upper()
    if upper_type == "INDEX":
        return "equity_index", "indices", "Equity Index"
    if upper_type == "FUTURE":
        return "continuous_futures", "commodities", "Commodity Futures"
    if upper_type == "CRYPTOCURRENCY":
        return "crypto_spot", "crypto", "Crypto 24/7"
    if upper_type == "EQUITY":
        return "equity", "stocks", "Stock"
    if upper_type == "ETF":
        lowered = f"{name} {symbol}".lower()
        if any(
            kw in lowered
            for kw in ("bitcoin", "ethereum", "solana", "xrp", "crypto", "btc", "eth ")
        ):
            return "etf", "crypto_etfs", "Crypto ETF"
        return "etf", "etfs", "ETF"
    raise UnsupportedInstrumentError(
        f"Instrument type '{instrument_type or 'UNKNOWN'}' is not permitted for '{symbol}'."
    )


def _parse_yahoo_chart(
    payload: object,
    *,
    sanitize_daily: bool = False,
    drop_unclosed_daily: bool = False,
    now_ts: float | None = None,
) -> tuple[dict[str, object], list[Candle]]:
    if not isinstance(payload, dict):
        raise ProviderError("Yahoo Finance returned non-object JSON payload")
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        raise ProviderError("Yahoo Finance response missing 'chart' object")
    if chart.get("error") is not None:
        raise ProviderError(f"Yahoo Finance error: {chart['error']}")

    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise ProviderError("Yahoo Finance returned empty chart result")

    result = results[0]
    meta_raw = result.get("meta")
    meta: dict[str, object] = meta_raw if isinstance(meta_raw, dict) else {}
    reg_start, reg_end = _extract_regular_trading_period(meta)
    effective_now = now_ts if now_ts is not None else time.time()
    exchange_tz = _resolve_exchange_tz(meta)
    _, price_scale = _normalize_yahoo_currency(meta.get("currency"))
    today_utc_epoch = floor_utc_day(int(effective_now))
    today_local_date = datetime.fromtimestamp(effective_now, tz=exchange_tz).date()

    timestamps_raw = result.get("timestamp")
    timestamps: Sequence[object] = timestamps_raw if isinstance(timestamps_raw, list) else []

    indicators = result.get("indicators")
    quote_block: dict[str, object] = {}
    if isinstance(indicators, dict):
        quote_list = indicators.get("quote")
        if isinstance(quote_list, list) and quote_list and isinstance(quote_list[0], dict):
            quote_block = quote_list[0]

    opens = quote_block.get("open")
    highs = quote_block.get("high")
    lows = quote_block.get("low")
    closes = quote_block.get("close")
    volumes = quote_block.get("volume")

    open_seq: Sequence[object] = opens if isinstance(opens, list) else []
    high_seq: Sequence[object] = highs if isinstance(highs, list) else []
    low_seq: Sequence[object] = lows if isinstance(lows, list) else []
    close_seq: Sequence[object] = closes if isinstance(closes, list) else []
    vol_seq: Sequence[object] = volumes if isinstance(volumes, list) else []

    deduped: dict[int, Candle] = {}
    count = min(len(timestamps), len(open_seq), len(high_seq), len(low_seq), len(close_seq))
    for idx in range(count):
        ts_raw = timestamps[idx]
        if (
            isinstance(ts_raw, bool)
            or not isinstance(ts_raw, int | float)
            or not math.isfinite(ts_raw)
        ):
            continue
        ts = int(ts_raw)
        local_date = datetime.fromtimestamp(ts, tz=exchange_tz).date()
        canonical_ts = utc_date_to_epoch(local_date) if sanitize_daily else ts

        if drop_unclosed_daily:
            if reg_start is not None and reg_end is not None:
                if (effective_now < reg_end and ts >= reg_start) or (
                    local_date > today_local_date and floor_utc_day(ts) > today_utc_epoch
                ):
                    continue
            elif local_date >= today_local_date:
                continue

        o = _to_finite_float(open_seq[idx])
        h = _to_finite_float(high_seq[idx])
        l_val = _to_finite_float(low_seq[idx])
        c = _to_finite_float(close_seq[idx])

        flags: list[CandleFlag] = []
        if sanitize_daily:
            # Early Yahoo Finance index history (e.g. pre-1962 ^GSPC) can report zero/null OHL
            # alongside a valid positive close. Clamp non-positive OHL to close for valid charts.
            if c is None or c <= 0:
                continue
            was_missing_ohl = (
                o is None or o <= 0 or h is None or h <= 0 or l_val is None or l_val <= 0
            )
            o_clean = o if (o is not None and o > 0) else c
            h_raw = h if (h is not None and h > 0) else max(o_clean, c)
            l_raw = l_val if (l_val is not None and l_val > 0) else min(o_clean, c)
            h_clean = max(h_raw, o_clean, c)
            l_clean = min(l_raw, o_clean, c)
            if was_missing_ohl or (o_clean == h_clean == l_clean == c):
                flags = ["synthetic_ohlc"]
        else:
            if o is None or h is None or l_val is None or c is None:
                continue
            o_clean, h_clean, l_clean = o, h, l_val

        if price_scale != 1.0:
            o_clean *= price_scale
            h_clean *= price_scale
            l_clean *= price_scale
            c *= price_scale

        v_raw = vol_seq[idx] if idx < len(vol_seq) else 0.0
        v = _to_finite_float(v_raw)
        deduped[canonical_ts] = Candle(
            time=canonical_ts,
            open=o_clean,
            high=h_clean,
            low=l_clean,
            close=c,
            volume=v if v is not None and v >= 0 else 0.0,
            flags=flags,
        )

    candles = [deduped[ts] for ts in sorted(deduped)]
    return meta, candles


class YahooFinanceProvider:
    """Async market data provider backed by Yahoo Finance v8 chart & v1 search APIs."""

    name = "yahoo"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_urls: Sequence[str] = (
            "https://query1.finance.yahoo.com",
            "https://query2.finance.yahoo.com",
        ),
        cookie_url: str = "https://fc.yahoo.com",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._client = client
        self._base_urls = [url.rstrip("/") for url in base_urls if url.strip()]
        if not self._base_urls:
            raise ValueError("At least one Yahoo Finance base URL is required")
        self._cookie_url = cookie_url
        self._clock = clock or time.time
        self._crumb: str | None = None
        self._crumb_lock = asyncio.Lock()

    async def _refresh_crumb(self, failed_crumb: str | None) -> str | None:
        async with self._crumb_lock:
            if self._crumb is not None and self._crumb != failed_crumb:
                return self._crumb

            try:
                await self._client.get(
                    self._cookie_url,
                    headers={"User-Agent": _BROWSER_USER_AGENT},
                )
            except httpx.HTTPError:
                pass

            for base_url in self._base_urls:
                try:
                    response = await self._client.get(
                        f"{base_url}/v1/test/getcrumb",
                        headers={
                            "User-Agent": _BROWSER_USER_AGENT,
                            "Accept": "*/*",
                        },
                    )
                except httpx.HTTPError:
                    continue

                if response.status_code == 200:
                    candidate = response.text.strip()
                    if candidate and "<" not in candidate and len(candidate) <= 64:
                        self._crumb = candidate
                        return candidate

            self._crumb = None
            return None

    async def _try_base_urls(
        self,
        encoded_symbol: str,
        yahoo_interval: str,
        yahoo_range: str | None,
        crumb: str | None,
        *,
        period1: int | None = None,
        period2: int | None = None,
        sanitize_daily: bool = False,
        drop_unclosed_daily: bool = False,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, object] | None, list[Candle] | None, bool, list[str]]:
        errors: list[str] = []
        saw_auth_or_rate_limit = False
        headers = {
            "User-Agent": _BROWSER_USER_AGENT if crumb else _USER_AGENT,
            "Accept": "application/json",
        }
        params: dict[str, str] = {
            "interval": yahoo_interval,
            "includePrePost": "false",
        }
        if period1 is not None and period2 is not None:
            params["period1"] = str(period1)
            params["period2"] = str(period2)
        elif yahoo_range:
            params["range"] = yahoo_range
        if crumb:
            params["crumb"] = crumb

        for base_url in self._base_urls:
            url = f"{base_url}/v8/finance/chart/{encoded_symbol}"
            try:
                if timeout_seconds is not None:
                    response = await self._client.get(
                        url, params=params, headers=headers, timeout=timeout_seconds
                    )
                else:
                    response = await self._client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {exc}")
                continue

            if response.status_code != 200:
                if response.status_code in (401, 429):
                    saw_auth_or_rate_limit = True
                errors.append(f"{base_url}: HTTP {response.status_code}")
                continue

            try:
                payload: object = response.json()
                meta, candles = _parse_yahoo_chart(
                    payload,
                    sanitize_daily=sanitize_daily,
                    drop_unclosed_daily=drop_unclosed_daily,
                    now_ts=self._clock(),
                )
                return meta, candles, saw_auth_or_rate_limit, errors
            except (ValueError, ProviderError) as exc:
                errors.append(f"{base_url}: {exc}")
                continue

        return None, None, saw_auth_or_rate_limit, errors

    async def _request_chart(
        self,
        upstream_symbol: str,
        yahoo_interval: str,
        yahoo_range: str | None = None,
        *,
        period1: int | None = None,
        period2: int | None = None,
        sanitize_daily: bool = False,
        drop_unclosed_daily: bool = False,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, object], list[Candle]]:
        encoded = quote(upstream_symbol, safe="")
        initial_crumb = self._crumb
        meta, candles, saw_auth_or_rate_limit, errors = await self._try_base_urls(
            encoded,
            yahoo_interval,
            yahoo_range,
            crumb=initial_crumb,
            period1=period1,
            period2=period2,
            sanitize_daily=sanitize_daily,
            drop_unclosed_daily=drop_unclosed_daily,
            timeout_seconds=timeout_seconds,
        )
        if meta is not None and candles is not None:
            return meta, candles

        if saw_auth_or_rate_limit:
            new_crumb = await self._refresh_crumb(failed_crumb=initial_crumb)
            if new_crumb:
                meta, candles, _, retry_errors = await self._try_base_urls(
                    encoded,
                    yahoo_interval,
                    yahoo_range,
                    crumb=new_crumb,
                    period1=period1,
                    period2=period2,
                    sanitize_daily=sanitize_daily,
                    drop_unclosed_daily=drop_unclosed_daily,
                    timeout_seconds=timeout_seconds,
                )
                if meta is not None and candles is not None:
                    return meta, candles
                errors.extend(retry_errors)

        raise ProviderError(f"Yahoo Finance failed for '{upstream_symbol}' ({'; '.join(errors)})")

    async def fetch_quote(self, upstream_symbol: str) -> QuoteSnapshot:
        meta, candles = await self._request_chart(upstream_symbol, "1d", "5d")
        currency, price_scale = _normalize_yahoo_currency(meta.get("currency"))

        price = _to_finite_float(meta.get("regularMarketPrice"))
        if price is not None and price > 0:
            price *= price_scale
        elif candles:
            # candles are already scaled by _parse_yahoo_chart
            price = candles[-1].close
        else:
            raise ProviderError(f"Yahoo Finance quote missing price for '{upstream_symbol}'")

        prev_close = _to_finite_float(meta.get("previousClose"))
        if prev_close is not None and prev_close > 0:
            prev_close *= price_scale
        elif len(candles) >= 2:
            # candles are already scaled by _parse_yahoo_chart
            prev_close = candles[-2].close
        else:
            chart_prev = _to_finite_float(meta.get("chartPreviousClose"))
            prev_close = (
                chart_prev * price_scale if chart_prev is not None and chart_prev > 0 else None
            )

        if prev_close is None or prev_close <= 0:
            prev_close = price

        change = price - prev_close
        change_percent = (change / prev_close) * 100.0 if prev_close > 0 else 0.0
        return QuoteSnapshot(
            price=price,
            change=change,
            change_percent=change_percent,
            currency=currency,
        )

    async def resolve_instrument_meta(
        self,
        upstream_symbol: str,
        *,
        timeout_seconds: float | None = None,
    ) -> YahooResolvedMeta:
        """Fetch chart metadata for an on-demand Yahoo symbol and verify allowed asset class."""
        meta, candles = await self._request_chart(
            upstream_symbol,
            "1d",
            "5d",
            timeout_seconds=timeout_seconds,
        )
        instrument_type = str(meta.get("instrumentType") or "").strip().upper()
        if instrument_type not in _ALLOWED_YAHOO_QUOTE_TYPES:
            msg_type = instrument_type or "UNKNOWN"
            raise UnsupportedInstrumentError(
                f"Yahoo symbol '{upstream_symbol}' has unsupported type '{msg_type}'."
            )
        raw_sym = str(meta.get("symbol") or upstream_symbol).strip().upper()
        try:
            clean_sym = validate_dynamic_symbol(raw_sym)
        except ValueError:
            clean_sym = validate_dynamic_symbol(upstream_symbol)

        long_name = meta.get("longName") or meta.get("shortName") or clean_sym
        name = str(long_name).strip()[:120] or clean_sym
        norm_ccy, price_scale = _normalize_yahoo_currency(meta.get("currency"))
        currency = norm_ccy or "USD"
        meta_price = _to_finite_float(meta.get("regularMarketPrice"))
        if meta_price is not None and meta_price > 0:
            price: float | None = meta_price * price_scale
        else:
            # candles are already scaled by _parse_yahoo_chart
            price = candles[-1].close if candles else None
        decimals = _infer_decimals(price)
        asset_class, group, category = _classify_yahoo_instrument(instrument_type, name, clean_sym)
        return YahooResolvedMeta(
            symbol=clean_sym,
            name=name,
            instrument_type=instrument_type,
            currency=currency,
            decimals=decimals,
            asset_class=asset_class,
            group=group,
            category=category,
        )

    async def search_instruments(
        self,
        query: str,
        *,
        limit: int = 15,
    ) -> list[YahooSearchHit]:
        """Search Yahoo Finance filtered to Index, ETF, Future, Cryptocurrency, and Equity."""
        cleaned_q = query.strip()
        if not cleaned_q:
            return []

        params = {
            "q": cleaned_q,
            "quotesCount": str(max(25, limit * 2)),
            "newsCount": "0",
            "enableFuzzyQuery": "false",
        }
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        errors: list[str] = []
        payload: object | None = None
        for base_url in self._base_urls:
            try:
                response = await self._client.get(
                    f"{base_url}/v1/finance/search",
                    params=params,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {exc}")
                continue
            if response.status_code != 200:
                errors.append(f"{base_url}: HTTP {response.status_code}")
                continue
            try:
                payload = response.json()
                break
            except ValueError as exc:
                errors.append(f"{base_url}: {exc}")
                continue

        if not isinstance(payload, dict):
            raise ProviderError(f"Yahoo Finance search failed ({'; '.join(errors)})")

        quotes = payload.get("quotes")
        if not isinstance(quotes, list):
            return []

        hits: list[YahooSearchHit] = []
        seen: set[str] = set()
        for item in quotes:
            if not isinstance(item, dict):
                continue
            q_type = str(item.get("quoteType") or "").strip().upper()
            if q_type not in _ALLOWED_YAHOO_QUOTE_TYPES:
                continue
            raw_sym = item.get("symbol")
            if not isinstance(raw_sym, str):
                continue
            try:
                sym = validate_dynamic_symbol(raw_sym)
            except ValueError:
                continue
            if sym in seen:
                continue
            seen.add(sym)
            raw_name = item.get("longname") or item.get("shortname") or sym
            name = str(raw_name).strip()[:120] or sym
            exch_raw = item.get("exchDisp") or item.get("exchange")
            exchange = (
                str(exch_raw).strip() if isinstance(exch_raw, str) and exch_raw.strip() else None
            )
            hits.append(
                YahooSearchHit(
                    symbol=sym,
                    name=name,
                    quote_type=q_type,
                    exchange=exchange,
                )
            )
            if len(hits) >= limit:
                break
        return hits

    async def fetch_daily_candles(
        self,
        upstream_symbol: str,
        *,
        full_history: bool = False,
        timeout_seconds: float | None = None,
    ) -> list[Candle]:
        if full_history:
            _, candles = await self._request_chart(
                upstream_symbol,
                "1d",
                period1=_FULL_HISTORY_PERIOD1,
                period2=int(self._clock()),
                sanitize_daily=True,
                drop_unclosed_daily=True,
                timeout_seconds=timeout_seconds,
            )
        else:
            _, candles = await self._request_chart(
                upstream_symbol,
                "1d",
                yahoo_range="1mo",
                sanitize_daily=True,
                drop_unclosed_daily=True,
                timeout_seconds=timeout_seconds,
            )
        return normalize_daily_candles(candles)

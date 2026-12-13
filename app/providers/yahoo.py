from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Sequence
from urllib.parse import quote

import httpx

from app.models import Candle, CandleFlag
from app.providers.base import ProviderError, QuoteSnapshot
from app.providers.resample import floor_utc_day, normalize_daily_candles

_USER_AGENT = "Mozilla/5.0"
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Yahoo Finance silently downgrades interval=1d&range=max to quarterly/monthly bars.
# Explicit period1/period2 preserves true 1d granularity back to 1927 (^GSPC).
_FULL_HISTORY_PERIOD1 = -2208988800  # 1900-01-01T00:00:00Z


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
    today_utc_epoch = floor_utc_day(int(effective_now))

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

        if drop_unclosed_daily:
            if reg_start is not None and reg_end is not None:
                if (effective_now < reg_end and ts >= reg_start) or (
                    floor_utc_day(ts) > today_utc_epoch
                ):
                    continue
            elif floor_utc_day(ts) >= today_utc_epoch:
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

        v_raw = vol_seq[idx] if idx < len(vol_seq) else 0.0
        v = _to_finite_float(v_raw)
        deduped[ts] = Candle(
            time=ts,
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
    """Async market data provider backed by Yahoo Finance v8 chart API."""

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
                )
                if meta is not None and candles is not None:
                    return meta, candles
                errors.extend(retry_errors)

        raise ProviderError(f"Yahoo Finance failed for '{upstream_symbol}' ({'; '.join(errors)})")

    async def fetch_quote(self, upstream_symbol: str) -> QuoteSnapshot:
        meta, candles = await self._request_chart(upstream_symbol, "1d", "5d")

        price = _to_finite_float(meta.get("regularMarketPrice"))
        if price is None or price <= 0:
            if candles:
                price = candles[-1].close
            else:
                raise ProviderError(f"Yahoo Finance quote missing price for '{upstream_symbol}'")

        prev_close = _to_finite_float(meta.get("previousClose"))
        if prev_close is None or prev_close <= 0:
            if len(candles) >= 2:
                prev_close = candles[-2].close
            else:
                prev_close = _to_finite_float(meta.get("chartPreviousClose"))

        if prev_close is None or prev_close <= 0:
            prev_close = price

        change = price - prev_close
        change_percent = (change / prev_close) * 100.0 if prev_close > 0 else 0.0
        return QuoteSnapshot(price=price, change=change, change_percent=change_percent)

    async def fetch_daily_candles(
        self,
        upstream_symbol: str,
        *,
        full_history: bool = False,
    ) -> list[Candle]:
        if full_history:
            _, candles = await self._request_chart(
                upstream_symbol,
                "1d",
                period1=_FULL_HISTORY_PERIOD1,
                period2=int(self._clock()),
                sanitize_daily=True,
                drop_unclosed_daily=True,
            )
        else:
            _, candles = await self._request_chart(
                upstream_symbol,
                "1d",
                yahoo_range="1mo",
                sanitize_daily=True,
                drop_unclosed_daily=True,
            )
        return normalize_daily_candles(candles)

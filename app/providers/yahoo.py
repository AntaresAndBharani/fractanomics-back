from __future__ import annotations

import math
from collections.abc import Sequence
from urllib.parse import quote

import httpx

from app.models import Candle, Interval
from app.providers.base import ProviderError, QuoteSnapshot
from app.providers.resample import resample_candles

_INTERVAL_PARAMS: dict[Interval, tuple[str, str]] = {
    "15m": ("15m", "5d"),
    "1H": ("60m", "1mo"),
    "4H": ("60m", "3mo"),
    "1D": ("1d", "1y"),
    "1W": ("1wk", "5y"),
}

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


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


def _parse_yahoo_chart(payload: object) -> tuple[dict[str, object], list[Candle]]:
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
        if isinstance(ts_raw, bool) or not isinstance(ts_raw, int | float):
            continue
        ts = int(ts_raw)
        o = _to_finite_float(open_seq[idx])
        h = _to_finite_float(high_seq[idx])
        l_val = _to_finite_float(low_seq[idx])
        c = _to_finite_float(close_seq[idx])
        if o is None or h is None or l_val is None or c is None:
            continue
        v_raw = vol_seq[idx] if idx < len(vol_seq) else 0.0
        v = _to_finite_float(v_raw)
        deduped[ts] = Candle(
            time=ts,
            open=o,
            high=h,
            low=l_val,
            close=c,
            volume=v if v is not None and v >= 0 else 0.0,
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
    ) -> None:
        self._client = client
        self._base_urls = [url.rstrip("/") for url in base_urls if url.strip()]
        if not self._base_urls:
            raise ValueError("At least one Yahoo Finance base URL is required")

    async def _request_chart(
        self, upstream_symbol: str, yahoo_interval: str, yahoo_range: str
    ) -> tuple[dict[str, object], list[Candle]]:
        encoded = quote(upstream_symbol, safe="")
        errors: list[str] = []
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        }
        for base_url in self._base_urls:
            url = f"{base_url}/v8/finance/chart/{encoded}"
            try:
                response = await self._client.get(
                    url,
                    params={
                        "interval": yahoo_interval,
                        "range": yahoo_range,
                        "includePrePost": "false",
                    },
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {exc}")
                continue

            if response.status_code != 200:
                errors.append(f"{base_url}: HTTP {response.status_code}")
                continue

            try:
                payload: object = response.json()
                return _parse_yahoo_chart(payload)
            except (ValueError, ProviderError) as exc:
                errors.append(f"{base_url}: {exc}")
                continue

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

    async def fetch_candles(self, upstream_symbol: str, interval: Interval) -> list[Candle]:
        yahoo_interval, yahoo_range = _INTERVAL_PARAMS[interval]
        _, candles = await self._request_chart(upstream_symbol, yahoo_interval, yahoo_range)
        if interval == "4H":
            return resample_candles(candles, bucket_seconds=14400)
        return candles

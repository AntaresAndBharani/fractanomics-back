from __future__ import annotations

import math
import time
from collections.abc import Callable

import httpx

from app.models import Candle
from app.providers.base import ProviderError, QuoteSnapshot
from app.providers.resample import normalize_daily_candles

_DAY_MS = 86_400_000
_MAX_BINANCE_PAGES = 20
_BINANCE_PAGE_LIMIT = 1000
_INCREMENTAL_DAILY_LIMIT = 35


def _parse_finite_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ProviderError(f"Binance invalid numeric value for '{field_name}'")
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ProviderError(f"Binance non-numeric value for '{field_name}'") from exc
    if not math.isfinite(parsed):
        raise ProviderError(f"Binance non-finite value for '{field_name}'")
    return parsed


class BinanceProvider:
    """Async market data provider backed by Binance public REST API."""

    name = "binance"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str = "https://api.binance.com",
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))

    async def fetch_quote(self, upstream_symbol: str) -> QuoteSnapshot:
        url = f"{self._base_url}/api/v3/ticker/24hr"
        try:
            response = await self._client.get(url, params={"symbol": upstream_symbol})
        except httpx.HTTPError as exc:
            raise ProviderError(f"Binance HTTP error for '{upstream_symbol}': {exc}") from exc

        if response.status_code != 200:
            raise ProviderError(
                f"Binance returned HTTP {response.status_code} for '{upstream_symbol}'"
            )

        try:
            payload: object = response.json()
        except ValueError as exc:
            raise ProviderError("Binance returned invalid JSON for 24hr ticker") from exc

        if not isinstance(payload, dict):
            raise ProviderError("Binance 24hr ticker response is not a JSON object")

        price = _parse_finite_float(payload.get("lastPrice"), "lastPrice")
        change = _parse_finite_float(payload.get("priceChange"), "priceChange")
        change_percent = _parse_finite_float(
            payload.get("priceChangePercent"), "priceChangePercent"
        )
        if price <= 0:
            raise ProviderError(f"Binance returned non-positive price for '{upstream_symbol}'")

        return QuoteSnapshot(price=price, change=change, change_percent=change_percent)

    async def _fetch_daily_page(
        self,
        upstream_symbol: str,
        *,
        limit: int,
        start_time_ms: int | None = None,
    ) -> tuple[list[Candle], int | None, int]:
        url = f"{self._base_url}/api/v3/klines"
        params: dict[str, str | int] = {
            "symbol": upstream_symbol,
            "interval": "1d",
            "limit": limit,
        }
        if start_time_ms is not None:
            params["startTime"] = start_time_ms

        try:
            response = await self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Binance HTTP error for '{upstream_symbol}': {exc}") from exc

        if response.status_code != 200:
            raise ProviderError(
                f"Binance returned HTTP {response.status_code} for '{upstream_symbol}'"
            )

        try:
            payload: object = response.json()
        except ValueError as exc:
            raise ProviderError("Binance returned invalid JSON for klines") from exc

        if not isinstance(payload, list):
            raise ProviderError("Binance klines response is not a JSON array")

        current_now_ms = self._now_ms()
        candles: list[Candle] = []
        last_open_time_ms: int | None = None
        for row in payload:
            if not isinstance(row, list) or len(row) < 6:
                continue
            open_time_raw = row[0]
            if (
                isinstance(open_time_raw, bool)
                or not isinstance(open_time_raw, int | float)
                or not math.isfinite(open_time_raw)
            ):
                continue
            open_time_ms = int(open_time_raw)
            last_open_time_ms = open_time_ms

            # Exclude the current unclosed daily bar so downstream signals see only settled closes.
            close_time_raw = row[6] if len(row) > 6 else None
            if (
                close_time_raw is not None
                and not isinstance(close_time_raw, bool)
                and isinstance(close_time_raw, int | float | str)
            ):
                try:
                    close_time_ms = int(float(close_time_raw))
                except ValueError:
                    close_time_ms = open_time_ms + _DAY_MS - 1
                if close_time_ms >= current_now_ms:
                    continue
            elif open_time_ms + _DAY_MS > current_now_ms:
                continue

            ts = open_time_ms // 1000
            try:
                open_p = _parse_finite_float(row[1], "open")
                high_p = _parse_finite_float(row[2], "high")
                low_p = _parse_finite_float(row[3], "low")
                close_p = _parse_finite_float(row[4], "close")
                # Prefer Binance quote-asset volume (row[7], USDT) to match Yahoo USD volume units.
                vol_raw = row[7] if len(row) > 7 else row[5]
                vol = _parse_finite_float(vol_raw, "quote_volume" if len(row) > 7 else "volume")
            except ProviderError:
                continue
            if open_p <= 0 or high_p <= 0 or low_p <= 0 or close_p <= 0:
                continue
            high_clean = max(high_p, open_p, close_p)
            low_clean = min(low_p, open_p, close_p)
            candles.append(
                Candle(
                    time=ts,
                    open=open_p,
                    high=high_clean,
                    low=low_clean,
                    close=close_p,
                    volume=vol if vol >= 0 else 0.0,
                )
            )
        return candles, last_open_time_ms, len(payload)

    async def fetch_daily_candles(
        self,
        upstream_symbol: str,
        *,
        full_history: bool = False,
    ) -> list[Candle]:
        if not full_history:
            candles, _, _ = await self._fetch_daily_page(
                upstream_symbol,
                limit=_INCREMENTAL_DAILY_LIMIT,
            )
            return normalize_daily_candles(candles)

        all_candles: list[Candle] = []
        cursor_ms: int = 0
        for _ in range(_MAX_BINANCE_PAGES):
            page, last_open_time_ms, raw_count = await self._fetch_daily_page(
                upstream_symbol,
                limit=_BINANCE_PAGE_LIMIT,
                start_time_ms=cursor_ms,
            )
            all_candles.extend(page)
            if raw_count < _BINANCE_PAGE_LIMIT or last_open_time_ms is None:
                break
            next_cursor = last_open_time_ms + _DAY_MS
            if next_cursor <= cursor_ms:
                break
            cursor_ms = next_cursor

        return normalize_daily_candles(all_candles)

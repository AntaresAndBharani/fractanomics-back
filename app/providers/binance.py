from __future__ import annotations

import math

import httpx

from app.models import Candle, Interval
from app.providers.base import ProviderError, QuoteSnapshot

_BINANCE_INTERVALS: dict[Interval, str] = {
    "15m": "15m",
    "1H": "1h",
    "4H": "4h",
    "1D": "1d",
    "1W": "1w",
}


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
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")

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

    async def fetch_candles(self, upstream_symbol: str, interval: Interval) -> list[Candle]:
        url = f"{self._base_url}/api/v3/klines"
        binance_interval = _BINANCE_INTERVALS[interval]
        try:
            response = await self._client.get(
                url,
                params={
                    "symbol": upstream_symbol,
                    "interval": binance_interval,
                    "limit": 250,
                },
            )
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

        deduped: dict[int, Candle] = {}
        for row in payload:
            if not isinstance(row, list) or len(row) < 6:
                continue
            open_time_raw = row[0]
            if isinstance(open_time_raw, bool) or not isinstance(open_time_raw, int | float):
                continue
            ts = int(open_time_raw) // 1000
            try:
                open_p = _parse_finite_float(row[1], "open")
                high_p = _parse_finite_float(row[2], "high")
                low_p = _parse_finite_float(row[3], "low")
                close_p = _parse_finite_float(row[4], "close")
                vol = _parse_finite_float(row[5], "volume")
            except ProviderError:
                continue
            deduped[ts] = Candle(
                time=ts,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol if vol >= 0 else 0.0,
            )

        return [deduped[ts] for ts in sorted(deduped)]

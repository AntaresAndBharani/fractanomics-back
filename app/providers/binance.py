from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence

import httpx

from app.models import Candle
from app.providers.base import ProviderError, QuoteSnapshot
from app.providers.resample import normalize_daily_candles

_DAY_MS = 86_400_000
_MAX_BINANCE_PAGES = 20
_BINANCE_PAGE_LIMIT = 1000
_INCREMENTAL_DAILY_LIMIT = 35
_BATCH_QUOTE_CHUNK_SIZE = 100
_EXCLUDED_STABLE_BASES = frozenset(
    {
        "AEUR",
        "AUD",
        "BRL",
        "BUSD",
        "DAI",
        "EUR",
        "EURI",
        "FDUSD",
        "GBP",
        "PAX",
        "PYUSD",
        "RLUSD",
        "TRY",
        "TUSD",
        "USD1",
        "USDC",
        "USDE",
        "USDP",
        "USDT",
    }
)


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


def _parse_quote_item(payload: object, expected_symbol: str | None = None) -> QuoteSnapshot:
    if not isinstance(payload, dict):
        raise ProviderError("Binance 24hr ticker item is not a JSON object")
    sym = payload.get("symbol")
    if expected_symbol is not None and isinstance(sym, str) and sym.upper() != expected_symbol:
        raise ProviderError(f"Binance ticker symbol mismatch: {sym} != {expected_symbol}")

    price = _parse_finite_float(payload.get("lastPrice"), "lastPrice")
    change = _parse_finite_float(payload.get("priceChange"), "priceChange")
    change_percent = _parse_finite_float(payload.get("priceChangePercent"), "priceChangePercent")
    if price <= 0:
        raise ProviderError(f"Binance returned non-positive price for '{sym or expected_symbol}'")
    return QuoteSnapshot(
        price=price,
        change=change,
        change_percent=change_percent,
        currency="USD",
    )


class BinanceProvider:
    """Async market data provider backed by Binance public REST API with mirror failover."""

    name = "binance"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str | None = None,
        base_urls: Sequence[str] | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._client = client
        if base_urls is not None:
            resolved = [url.rstrip("/") for url in base_urls if url.strip()]
        elif base_url is not None and base_url.strip():
            resolved = [base_url.rstrip("/")]
        else:
            resolved = ["https://api.binance.com", "https://data-api.binance.vision"]
        if not resolved:
            raise ValueError("At least one Binance base URL is required")
        self._base_urls = resolved
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        timeout_seconds: float | None = None,
    ) -> object:
        errors: list[str] = []
        for base_url in self._base_urls:
            url = f"{base_url}{path}"
            try:
                if timeout_seconds is not None:
                    response = await self._client.get(url, params=params, timeout=timeout_seconds)
                else:
                    response = await self._client.get(url, params=params)
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {exc}")
                continue

            if response.status_code != 200:
                errors.append(f"{base_url}: HTTP {response.status_code}")
                continue

            try:
                return response.json()
            except ValueError as exc:
                errors.append(f"{base_url}: invalid JSON ({exc})")
                continue

        raise ProviderError(f"Binance request failed for '{path}' ({'; '.join(errors)})")

    async def fetch_quote(self, upstream_symbol: str) -> QuoteSnapshot:
        clean = upstream_symbol.strip().upper()
        payload = await self._get_json("/api/v3/ticker/24hr", params={"symbol": clean})
        return _parse_quote_item(payload, expected_symbol=clean)

    async def fetch_quotes_batch(
        self,
        upstream_symbols: Sequence[str],
    ) -> dict[str, QuoteSnapshot]:
        """Fetch multiple 24hr ticker quotes in minimal HTTP requests."""
        ordered = [s.strip().upper() for s in upstream_symbols if s.strip()]
        if not ordered:
            return {}

        out: dict[str, QuoteSnapshot] = {}
        for idx in range(0, len(ordered), _BATCH_QUOTE_CHUNK_SIZE):
            chunk = ordered[idx : idx + _BATCH_QUOTE_CHUNK_SIZE]
            if len(chunk) == 1:
                sym = chunk[0]
                out[sym] = await self.fetch_quote(sym)
                continue

            encoded_list = json.dumps(chunk, separators=(",", ":"))
            payload = await self._get_json(
                "/api/v3/ticker/24hr",
                params={"symbols": encoded_list},
            )
            if not isinstance(payload, list):
                raise ProviderError("Binance batch 24hr ticker response is not a JSON array")

            for item in payload:
                if not isinstance(item, dict):
                    continue
                sym_raw = item.get("symbol")
                if not isinstance(sym_raw, str):
                    continue
                sym = sym_raw.strip().upper()
                try:
                    out[sym] = _parse_quote_item(item, expected_symbol=sym)
                except ProviderError:
                    continue
        return out

    async def fetch_spot_usdt_pairs(self) -> list[tuple[str, str]]:
        """Return active Binance SPOT USDT pairs as (binance_symbol, base_asset)."""
        payload = await self._get_json("/api/v3/exchangeInfo", params={"permissions": "SPOT"})
        if not isinstance(payload, dict):
            raise ProviderError("Binance exchangeInfo response is not a JSON object")
        raw_symbols = payload.get("symbols")
        if not isinstance(raw_symbols, list):
            raise ProviderError("Binance exchangeInfo missing 'symbols' array")

        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in raw_symbols:
            if not isinstance(item, dict):
                continue
            if item.get("status") != "TRADING":
                continue
            if item.get("quoteAsset") != "USDT":
                continue
            base_raw = item.get("baseAsset")
            sym_raw = item.get("symbol")
            if not isinstance(base_raw, str) or not isinstance(sym_raw, str):
                continue
            base = base_raw.strip().upper()
            sym = sym_raw.strip().upper()
            if not base or not sym or base in _EXCLUDED_STABLE_BASES or sym in seen:
                continue
            seen.add(sym)
            pairs.append((sym, base))
        pairs.sort(key=lambda pair: pair[1])
        return pairs

    async def _fetch_daily_page(
        self,
        upstream_symbol: str,
        *,
        limit: int,
        start_time_ms: int | None = None,
        timeout_seconds: float | None = None,
    ) -> tuple[list[Candle], int | None, int]:
        params: dict[str, str | int] = {
            "symbol": upstream_symbol,
            "interval": "1d",
            "limit": limit,
        }
        if start_time_ms is not None:
            params["startTime"] = start_time_ms

        payload = await self._get_json(
            "/api/v3/klines",
            params=params,
            timeout_seconds=timeout_seconds,
        )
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
        timeout_seconds: float | None = None,
    ) -> list[Candle]:
        if not full_history:
            candles, _, _ = await self._fetch_daily_page(
                upstream_symbol,
                limit=_INCREMENTAL_DAILY_LIMIT,
                timeout_seconds=timeout_seconds,
            )
            return normalize_daily_candles(candles)

        all_candles: list[Candle] = []
        cursor_ms: int = 0
        for _ in range(_MAX_BINANCE_PAGES):
            page, last_open_time_ms, raw_count = await self._fetch_daily_page(
                upstream_symbol,
                limit=_BINANCE_PAGE_LIMIT,
                start_time_ms=cursor_ms,
                timeout_seconds=timeout_seconds,
            )
            all_candles.extend(page)
            if raw_count < _BINANCE_PAGE_LIMIT or last_open_time_ms is None:
                break
            next_cursor = last_open_time_ms + _DAY_MS
            if next_cursor <= cursor_ms:
                break
            cursor_ms = next_cursor

        return normalize_daily_candles(all_candles)

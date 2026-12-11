from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.config import Settings
from app.models import CandlesResponse, HealthResponse, Interval, MarketsResponse
from app.providers.base import MarketDataProvider
from app.providers.binance import BinanceProvider
from app.providers.yahoo import YahooFinanceProvider
from app.services.market_service import (
    HistoryUnavailableError,
    MarketService,
    SymbolNotFoundError,
    UpstreamUnavailableError,
)
from app.storage import CandleStore, build_candle_store

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    candle_store: CandleStore | None = None,
) -> FastAPI:
    """Create and configure the Fractanomics FastAPI application."""
    cfg = settings or Settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.http_timeout_seconds),
        follow_redirects=True,
    )

    providers: dict[str, MarketDataProvider] = {
        "yahoo": YahooFinanceProvider(client=client, base_urls=cfg.yahoo_base_urls),
        "binance": BinanceProvider(client=client, base_url=cfg.binance_base_url),
    }
    store = candle_store or build_candle_store(cfg, client)
    logger.info(
        "Initialized candle store: %s (bucket=%s, prefix=%s)",
        type(store).__name__,
        cfg.history_gcs_bucket or "<none>",
        cfg.history_gcs_prefix,
    )
    market_service = MarketService(
        providers=providers,
        candle_store=store,
        quote_ttl_seconds=cfg.quote_ttl_seconds,
        history_cache_ttl_seconds=cfg.history_cache_ttl_seconds,
        history_stale_after_seconds=cfg.history_stale_after_seconds,
        stale_max_age_seconds=cfg.stale_max_age_seconds,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()

    app = FastAPI(
        title="Fractanomics Market Data API",
        version="0.2.0",
        description=(
            "FastAPI market-data service with persistent 1D history and calendar resampling."
        ),
        lifespan=lifespan,
    )

    # Register GZip before CORS so CORSMiddleware stays outermost (headers on all responses).
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["*"],
    )

    def _health_payload() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service="fractanomics-back",
            environment=cfg.app_env,
            timestamp=datetime.now(UTC),
        )

    @app.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        return _health_payload()

    @app.get("/api/v1/health", response_model=HealthResponse, tags=["health"])
    async def api_health() -> HealthResponse:
        return _health_payload()

    @app.get("/api/v1/markets", response_model=MarketsResponse, tags=["markets"])
    async def list_markets() -> MarketsResponse:
        try:
            return await market_service.get_markets_summary()
        except UpstreamUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "UPSTREAM_UNAVAILABLE", "message": str(exc)},
            ) from exc

    @app.get(
        "/api/v1/markets/{symbol}/candles",
        response_model=CandlesResponse,
        tags=["markets"],
    )
    async def get_market_candles(
        symbol: str,
        interval: Annotated[Interval, Query(description="OHLCV timeframe")] = "1D",
    ) -> CandlesResponse:
        try:
            return await market_service.get_candles(symbol=symbol, interval=interval)
        except SymbolNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "SYMBOL_NOT_FOUND", "message": str(exc)},
            ) from exc
        except HistoryUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "HISTORY_UNAVAILABLE", "message": str(exc)},
            ) from exc
        except UpstreamUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "UPSTREAM_UNAVAILABLE", "message": str(exc)},
            ) from exc

    return app


app = create_app()

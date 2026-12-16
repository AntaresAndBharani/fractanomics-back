from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import ValidationError

from app.config import Settings
from app.models import (
    CandlesResponse,
    HealthResponse,
    Interval,
    MarketsResponse,
    PortfolioDocument,
    PortfolioEnvelopeResponse,
)
from app.providers.base import MarketDataProvider
from app.providers.binance import BinanceProvider
from app.providers.yahoo import YahooFinanceProvider
from app.services.market_service import (
    HistoryUnavailableError,
    MarketService,
    SymbolNotFoundError,
    UpstreamUnavailableError,
)
from app.services.portfolio_service import (
    InvalidIfMatchError,
    InvalidPortfolioKeyError,
    PortfolioNotFoundError,
    PortfolioService,
    parse_if_match_version,
    validate_and_hash_key,
)
from app.storage import (
    CandleStore,
    GcsTokenProvider,
    PortfolioConflictError,
    PortfolioStore,
    PortfolioStoreError,
    build_candle_store,
    build_portfolio_store,
)

logger = logging.getLogger(__name__)


def _require_portfolio_key_hash(
    x_portfolio_key: Annotated[str | None, Header(alias="X-Portfolio-Key")] = None,
) -> str:
    try:
        return validate_and_hash_key(x_portfolio_key)
    except InvalidPortfolioKeyError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PORTFOLIO_KEY", "message": str(exc)},
        ) from exc


def create_app(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    candle_store: CandleStore | None = None,
    portfolio_store: PortfolioStore | None = None,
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
    token_provider = GcsTokenProvider(client=client, access_token=cfg.gcs_access_token)
    store = candle_store or build_candle_store(cfg, client, token_provider=token_provider)
    pf_store = portfolio_store or build_portfolio_store(cfg, client, token_provider=token_provider)
    logger.info(
        "Initialized stores: candle=%s (bucket=%s, prefix=%s), portfolio=%s (bucket=%s, prefix=%s)",
        type(store).__name__,
        cfg.history_gcs_bucket or "<none>",
        cfg.history_gcs_prefix,
        type(pf_store).__name__,
        cfg.effective_portfolio_gcs_bucket or "<none>",
        cfg.effective_portfolio_gcs_prefix,
    )
    market_service = MarketService(
        providers=providers,
        candle_store=store,
        quote_ttl_seconds=cfg.quote_ttl_seconds,
        history_cache_ttl_seconds=cfg.history_cache_ttl_seconds,
        history_stale_after_seconds=cfg.history_stale_after_seconds,
        stale_max_age_seconds=cfg.stale_max_age_seconds,
    )
    portfolio_service = PortfolioService(store=pf_store)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()

    app = FastAPI(
        title="Fractanomics Market Data API",
        version="0.3.0",
        description=(
            "FastAPI market-data and workspace portfolio service with GCS persistence "
            "and calendar resampling."
        ),
        lifespan=lifespan,
    )

    # Register GZip before CORS so CORSMiddleware stays outermost (headers on all responses).
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "PUT", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["ETag"],
        max_age=600,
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

    @app.get(
        "/api/v1/portfolio",
        response_model=PortfolioEnvelopeResponse,
        tags=["portfolio"],
    )
    async def get_portfolio(
        response: Response,
        key_hash: Annotated[str, Depends(_require_portfolio_key_hash)],
    ) -> PortfolioEnvelopeResponse:
        try:
            stored = await portfolio_service.get_portfolio(key_hash)
        except PortfolioNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "PORTFOLIO_NOT_FOUND", "message": str(exc)},
            ) from exc
        except PortfolioStoreError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "PORTFOLIO_STORAGE_UNAVAILABLE", "message": str(exc)},
            ) from exc

        response.headers["ETag"] = f'"{stored.version}"'
        response.headers["Cache-Control"] = "no-store"
        return PortfolioEnvelopeResponse(version=stored.version, portfolio=stored.document)

    @app.put(
        "/api/v1/portfolio",
        response_model=PortfolioEnvelopeResponse,
        tags=["portfolio"],
    )
    async def put_portfolio(
        request: Request,
        response: Response,
        key_hash: Annotated[str, Depends(_require_portfolio_key_hash)],
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> PortfolioEnvelopeResponse:
        try:
            expected_version = parse_if_match_version(if_match)
        except InvalidIfMatchError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_IF_MATCH", "message": str(exc)},
            ) from exc

        max_bytes = cfg.portfolio_max_bytes
        content_length_raw = request.headers.get("content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_CONTENT_LENGTH",
                        "message": "Invalid Content-Length header.",
                    },
                ) from exc
            if content_length < 0:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_CONTENT_LENGTH",
                        "message": "Invalid Content-Length header.",
                    },
                )
            if content_length > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "PAYLOAD_TOO_LARGE",
                        "message": f"Portfolio payload exceeds maximum size of {max_bytes} bytes.",
                    },
                )

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "PAYLOAD_TOO_LARGE",
                        "message": f"Portfolio payload exceeds maximum size of {max_bytes} bytes.",
                    },
                )
            chunks.append(chunk)

        try:
            document = PortfolioDocument.model_validate_json(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, ValidationError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_PORTFOLIO_PAYLOAD", "message": str(exc)},
            ) from exc

        try:
            stored = await portfolio_service.save_portfolio(
                key_hash=key_hash,
                document=document,
                expected_version=expected_version,
            )
        except PortfolioConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "PORTFOLIO_CONFLICT", "message": str(exc)},
            ) from exc
        except PortfolioStoreError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "PORTFOLIO_STORAGE_UNAVAILABLE", "message": str(exc)},
            ) from exc

        response.headers["ETag"] = f'"{stored.version}"'
        response.headers["Cache-Control"] = "no-store"
        return PortfolioEnvelopeResponse(version=stored.version, portfolio=stored.document)

    return app


app = create_app()

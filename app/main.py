from __future__ import annotations

import asyncio
import gzip
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.security import (
    InMemoryRateLimiter,
    PasswordPolicyError,
    account_portfolio_key_hash,
    extract_origin,
    is_origin_allowed,
)
from app.config import Settings
from app.instruments import CatalogGroup
from app.models import (
    AuthChangePasswordRequest,
    AuthLoginRequest,
    AuthMessageResponse,
    AuthUserResponse,
    BuyHoldHorizonsStreamRequest,
    CandlesResponse,
    CatalogResponse,
    HealthResponse,
    IbkrConnectionStatusResponse,
    IbkrConnectionUpsertRequest,
    IbkrSnapshotDocument,
    IbkrSyncResponse,
    Interval,
    LegacyPortfolioImportResponse,
    MarketSearchResponse,
    MarketsResponse,
    PortfolioDocument,
    PortfolioEnvelopeResponse,
    RecentEntriesStreamRequest,
)
from app.providers.base import MarketDataProvider
from app.providers.binance import BinanceProvider
from app.providers.ibkr_flex import IbkrFlexClient, IbkrFlexError
from app.providers.yahoo import YahooFinanceProvider
from app.services.auth_service import (
    AccountLockedError,
    AuthenticatedUser,
    AuthService,
    InvalidCredentialsError,
)
from app.services.horizon_service import HorizonService
from app.services.ibkr_service import (
    IbkrService,
    IbkrServiceError,
    IbkrSyncCooldownError,
)
from app.services.market_service import (
    BundleScopeNotFoundError,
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
from app.services.recent_entries_service import RecentEntriesService
from app.storage import (
    AuthStore,
    AuthStoreError,
    BundleStore,
    CandleStore,
    GcsTokenProvider,
    HorizonStore,
    IbkrCrypto,
    IbkrEncryptionError,
    IbkrEncryptionNotConfiguredError,
    IbkrStore,
    IbkrStoreError,
    PortfolioConflictError,
    PortfolioStore,
    PortfolioStoreError,
    build_auth_store,
    build_bundle_store,
    build_candle_store,
    build_horizon_store,
    build_ibkr_store,
    build_ondemand_candle_store,
    build_portfolio_store,
    build_recent_entries_store,
)

logger = logging.getLogger(__name__)

# Client-facing messages for storage failures; internal details (filesystem paths, GCS response
# bodies, metadata-server errors) are logged server-side only.
_PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE = "Portfolio storage is temporarily unavailable."
_AUTH_STORAGE_UNAVAILABLE_MESSAGE = "Authentication service is temporarily unavailable."
_IBKR_STORAGE_UNAVAILABLE_MESSAGE = "IBKR storage is temporarily unavailable."


class _SelectiveGZipMiddleware:
    """Wrap GZipMiddleware while bypassing NDJSON streaming endpoints ending in /stream."""

    def __init__(self, app: ASGIApp, *, minimum_size: int = 1000, compresslevel: int = 6) -> None:
        self._app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").endswith("/stream"):
            await self._app(scope, receive, send)
            return
        await self._gzip(scope, receive, send)


async def require_authenticated_user(request: Request) -> AuthenticatedUser:
    """FastAPI dependency enforcing an active authenticated session cookie."""
    auth_service: AuthService = request.app.state.auth_service
    cookie_name: str = request.app.state.auth_cookie_name
    raw_token = request.cookies.get(cookie_name)
    try:
        user = await auth_service.get_authenticated_user(raw_token)
    except AuthStoreError as exc:
        logger.warning("Auth storage read failed during session validation: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "AUTH_STORAGE_UNAVAILABLE",
                "message": _AUTH_STORAGE_UNAVAILABLE_MESSAGE,
            },
            headers={"Cache-Control": "no-store"},
        ) from exc
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_REQUIRED", "message": "Authentication is required."},
            headers={"Cache-Control": "no-store"},
        )
    return user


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


def _client_ip_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        # Use rightmost entry behind Cloud Run / reverse proxy to avoid spoofed leftmost values.
        last_hop = forwarded.split(",")[-1].strip()
        if last_hop:
            return last_hop
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _verify_csrf_origin(request: Request, allowed_origins: set[str]) -> None:
    # Never trust client-supplied X-Forwarded-Host; validate against explicit allowlist or Host.
    host_header = request.headers.get("host")
    if not is_origin_allowed(
        origin=request.headers.get("origin"),
        referer=request.headers.get("referer"),
        allowed_origins=allowed_origins,
        request_host=host_header,
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "CSRF_REJECTED", "message": "Cross-origin request rejected."},
            headers={"Cache-Control": "no-store"},
        )


def _set_session_cookie(
    response: Response,
    *,
    cookie_name: str,
    raw_token: str,
    max_age_seconds: int,
    secure: bool,
) -> None:
    response.set_cookie(
        key=cookie_name,
        value=raw_token,
        max_age=max_age_seconds,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def _clear_session_cookie(
    response: Response,
    *,
    cookie_name: str,
    secure: bool,
) -> None:
    response.delete_cookie(
        key=cookie_name,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def _to_auth_user_response(user: AuthenticatedUser) -> AuthUserResponse:
    return AuthUserResponse(
        user_id=user.user_id,
        username=user.username,
        email=user.email,
        session_expires_at=user.session_expires_at,
        remember_me=user.remember_me,
    )


def _etag_matches(if_none_match: str | None, current_etag: str) -> bool:
    if not if_none_match:
        return False
    target = current_etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    target = target.strip('"')
    for candidate in if_none_match.split(","):
        cleaned = candidate.strip()
        if cleaned == "*":
            return True
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip()
        if cleaned.strip('"') == target:
            return True
    return False


def create_app(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    candle_store: CandleStore | None = None,
    ondemand_candle_store: CandleStore | None = None,
    bundle_store: BundleStore | None = None,
    horizon_store: HorizonStore | None = None,
    recent_entries_store: HorizonStore | None = None,
    portfolio_store: PortfolioStore | None = None,
    auth_store: AuthStore | None = None,
    ibkr_store: IbkrStore | None = None,
    ibkr_flex_client: IbkrFlexClient | None = None,
) -> FastAPI:
    """Create and configure the Fractanomics FastAPI application."""
    cfg = settings or Settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # httpx logs full request URLs at INFO; IBKR Flex calls carry the token in the query string.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.http_timeout_seconds),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=48),
        follow_redirects=True,
    )

    yahoo_provider = YahooFinanceProvider(client=client, base_urls=cfg.yahoo_base_urls)
    providers: dict[str, MarketDataProvider] = {
        "yahoo": yahoo_provider,
        "binance": BinanceProvider(client=client, base_urls=cfg.effective_binance_base_urls),
    }
    token_provider = GcsTokenProvider(client=client, access_token=cfg.gcs_access_token)
    store = candle_store or build_candle_store(cfg, client, token_provider=token_provider)
    ondemand_store = ondemand_candle_store or (
        candle_store
        if candle_store is not None
        else build_ondemand_candle_store(cfg, client, token_provider=token_provider)
    )
    b_store = bundle_store or build_bundle_store(cfg, client, token_provider=token_provider)
    h_store = horizon_store or build_horizon_store(cfg, client, token_provider=token_provider)
    re_store = recent_entries_store or build_recent_entries_store(
        cfg, client, token_provider=token_provider
    )
    pf_store = portfolio_store or build_portfolio_store(cfg, client, token_provider=token_provider)
    a_store = auth_store or build_auth_store(cfg, client, token_provider=token_provider)
    i_store = ibkr_store or build_ibkr_store(cfg, client, token_provider=token_provider)
    logger.info(
        "Initialized stores: candle=%s (bucket=%s, prefix=%s), "
        "ondemand=%s (prefix=%s), bundle=%s, horizon=%s, portfolio=%s (bucket=%s, prefix=%s), "
        "auth=%s (bucket=%s, prefix=%s), ibkr=%s (bucket=%s, prefix=%s)",
        type(store).__name__,
        cfg.history_gcs_bucket or "<none>",
        cfg.history_gcs_prefix,
        type(ondemand_store).__name__,
        cfg.effective_ondemand_gcs_prefix,
        type(b_store).__name__,
        type(h_store).__name__,
        type(pf_store).__name__,
        cfg.effective_portfolio_gcs_bucket or "<none>",
        cfg.effective_portfolio_gcs_prefix,
        type(a_store).__name__,
        cfg.auth_gcs_bucket or "<none>",
        cfg.effective_auth_gcs_prefix,
        type(i_store).__name__,
        cfg.effective_ibkr_gcs_bucket or "<none>",
        cfg.effective_ibkr_gcs_prefix,
    )
    market_service = MarketService(
        providers=providers,
        candle_store=store,
        ondemand_candle_store=ondemand_store,
        bundle_store=b_store,
        quote_ttl_seconds=cfg.quote_ttl_seconds,
        quote_concurrency=cfg.quote_concurrency,
        history_cache_ttl_seconds=cfg.history_cache_ttl_seconds,
        history_stale_after_seconds=cfg.history_stale_after_seconds,
        stale_max_age_seconds=cfg.stale_max_age_seconds,
        daily_cache_max_entries=cfg.daily_cache_max_entries,
        derived_cache_max_entries=cfg.derived_cache_max_entries,
        quote_cache_max_entries=cfg.quote_cache_max_entries,
        search_cache_ttl_seconds=cfg.search_cache_ttl_seconds,
        ondemand_history_ttl_seconds=cfg.ondemand_history_ttl_seconds,
        ondemand_http_timeout_seconds=cfg.ondemand_http_timeout_seconds,
        bundle_build_concurrency=cfg.bundle_build_concurrency,
        bundle_part_size=cfg.bundle_part_size,
        bundle_sync_window_end_hour_utc=cfg.bundle_sync_window_end_hour_utc,
        bundle_sync_window_ttl_seconds=cfg.bundle_sync_window_ttl_seconds,
        bundle_refresh_cooldown_seconds=cfg.bundle_refresh_cooldown_seconds,
    )
    horizon_service = HorizonService(
        market_service=market_service,
        horizon_store=h_store,
        concurrency=cfg.horizon_concurrency,
        cache_max_entries=cfg.horizon_cache_max_entries,
        sync_window_end_hour_utc=cfg.bundle_sync_window_end_hour_utc,
        sync_window_ttl_seconds=cfg.bundle_sync_window_ttl_seconds,
    )
    recent_entries_service = RecentEntriesService(
        market_service=market_service,
        store=re_store,
        concurrency=cfg.recent_entries_concurrency,
        cache_max_entries=cfg.recent_entries_cache_max_entries,
        refresh_cooldown_seconds=cfg.recent_entries_refresh_cooldown_seconds,
        sync_window_end_hour_utc=cfg.bundle_sync_window_end_hour_utc,
        sync_window_ttl_seconds=cfg.bundle_sync_window_ttl_seconds,
        latest_ram_ttl_seconds=cfg.recent_entries_latest_ram_ttl_seconds,
        max_snapshot_age_days=cfg.recent_entries_max_snapshot_age_days,
    )
    portfolio_service = PortfolioService(store=pf_store)
    auth_service = AuthService(
        store=a_store,
        session_ttl_seconds=cfg.auth_session_ttl_seconds,
        remember_ttl_seconds=cfg.auth_remember_ttl_seconds,
        max_failed_attempts=cfg.auth_max_failed_attempts,
        lockout_seconds=cfg.auth_lockout_seconds,
    )
    try:
        ibkr_crypto = IbkrCrypto(cfg.ibkr_encryption_key)
    except IbkrEncryptionNotConfiguredError:
        logger.error("IBKR_ENCRYPTION_KEY is invalid; Flex token storage disabled.")
        ibkr_crypto = IbkrCrypto("")
    ibkr_client = ibkr_flex_client or IbkrFlexClient(
        base_url=cfg.ibkr_flex_base_url,
        http_client=client,
        timeout_seconds=cfg.ibkr_http_timeout_seconds,
        poll_max_attempts=cfg.ibkr_poll_max_attempts,
        poll_base_delay_seconds=cfg.ibkr_poll_base_delay_seconds,
    )
    ibkr_service = IbkrService(
        store=i_store,
        crypto=ibkr_crypto,
        flex_client=ibkr_client,
        yahoo_provider=yahoo_provider,
        sync_cooldown_seconds=cfg.ibkr_sync_cooldown_seconds,
    )
    ip_rate_limiter = InMemoryRateLimiter(
        max_attempts=cfg.auth_ip_rate_limit_max,
        window_seconds=cfg.auth_ip_rate_limit_window_seconds,
    )
    cookie_secure = cfg.effective_auth_cookie_secure
    cookie_name = cfg.effective_auth_cookie_name
    allowed_origins = {
        origin
        for origin in (extract_origin(item) for item in cfg.cors_origins if item.strip() != "*")
        if origin is not None
    }
    public_origin = extract_origin(cfg.effective_app_public_base_url)
    if public_origin is not None:
        allowed_origins.add(public_origin)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()

    app = FastAPI(
        title="Fractanomics Market Data API",
        version="0.5.0",
        description=(
            "FastAPI market-data and authenticated workspace portfolio service with GCS "
            "persistence, calendar resampling, and session-based auth."
        ),
        lifespan=lifespan,
    )
    app.state.auth_service = auth_service
    app.state.auth_cookie_name = cookie_name

    # Register SelectiveGZip before CORS so CORSMiddleware stays outermost
    # and /stream NDJSON responses bypass gzip buffering.
    app.add_middleware(_SelectiveGZipMiddleware, minimum_size=1000, compresslevel=6)
    allow_wildcard_cors = "*" in cfg.cors_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_credentials=not allow_wildcard_cors,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["ETag", "X-Bundle-Built-At", "X-Snapshot-Built-At", "Retry-After"],
        max_age=600,
    )

    def _health_payload() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service="fractanomics-back",
            environment=cfg.app_env,
            timestamp=datetime.now(UTC),
        )

    def _enforce_ip_rate_limit(request: Request, bucket: str) -> None:
        retry_after = ip_rate_limiter.check_and_record(f"{bucket}:{_client_ip_key(request)}")
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "RATE_LIMITED",
                    "message": "Too many requests. Please try again later.",
                },
                headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
            )

    @app.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        return _health_payload()

    @app.get("/api/v1/health", response_model=HealthResponse, tags=["health"])
    async def api_health() -> HealthResponse:
        return _health_payload()

    @app.get("/api/v1/auth/me", response_model=AuthUserResponse, tags=["auth"])
    async def auth_me(
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> AuthUserResponse:
        response.headers["Cache-Control"] = "no-store"
        return _to_auth_user_response(user)

    @app.post("/api/v1/auth/login", response_model=AuthUserResponse, tags=["auth"])
    async def auth_login(
        request: Request,
        response: Response,
        payload: AuthLoginRequest,
    ) -> AuthUserResponse:
        _verify_csrf_origin(request, allowed_origins)
        _enforce_ip_rate_limit(request, "login")
        try:
            result = await auth_service.authenticate(
                username=payload.username,
                password=payload.password,
                remember_me=payload.remember_me,
            )
        except AccountLockedError as exc:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "ACCOUNT_LOCKED",
                    "message": (
                        "Too many failed sign-in attempts. "
                        f"Please try again in {max(1, exc.retry_after_seconds // 60)} minute(s)."
                    ),
                },
                headers={
                    "Retry-After": str(exc.retry_after_seconds),
                    "Cache-Control": "no-store",
                },
            ) from exc
        except InvalidCredentialsError as exc:
            raise HTTPException(
                status_code=401,
                detail={"code": "INVALID_CREDENTIALS", "message": str(exc)},
                headers={"Cache-Control": "no-store"},
            ) from exc
        except AuthStoreError as exc:
            logger.warning("Auth storage error during login: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "AUTH_STORAGE_UNAVAILABLE",
                    "message": _AUTH_STORAGE_UNAVAILABLE_MESSAGE,
                },
                headers={"Cache-Control": "no-store"},
            ) from exc

        _set_session_cookie(
            response,
            cookie_name=cookie_name,
            raw_token=result.raw_token,
            max_age_seconds=result.max_age_seconds,
            secure=cookie_secure,
        )
        response.headers["Cache-Control"] = "no-store"
        return _to_auth_user_response(result.user)

    @app.post("/api/v1/auth/logout", response_model=AuthMessageResponse, tags=["auth"])
    async def auth_logout(request: Request, response: Response) -> AuthMessageResponse:
        _verify_csrf_origin(request, allowed_origins)
        raw_token = request.cookies.get(cookie_name)
        try:
            await auth_service.logout(raw_token)
        except AuthStoreError as exc:
            logger.warning("Auth storage error during logout: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "AUTH_STORAGE_UNAVAILABLE",
                    "message": _AUTH_STORAGE_UNAVAILABLE_MESSAGE,
                },
                headers={"Cache-Control": "no-store"},
            ) from exc
        _clear_session_cookie(response, cookie_name=cookie_name, secure=cookie_secure)
        response.headers["Cache-Control"] = "no-store"
        return AuthMessageResponse(message="Signed out.")

    @app.post("/api/v1/auth/logout-all", response_model=AuthMessageResponse, tags=["auth"])
    async def auth_logout_all(
        request: Request,
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> AuthMessageResponse:
        _verify_csrf_origin(request, allowed_origins)
        try:
            await auth_service.logout_all(user.user_id)
        except AuthStoreError as exc:
            logger.warning("Auth storage error during logout-all: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "AUTH_STORAGE_UNAVAILABLE",
                    "message": _AUTH_STORAGE_UNAVAILABLE_MESSAGE,
                },
                headers={"Cache-Control": "no-store"},
            ) from exc
        _clear_session_cookie(response, cookie_name=cookie_name, secure=cookie_secure)
        response.headers["Cache-Control"] = "no-store"
        return AuthMessageResponse(message="Signed out of all devices.")

    @app.post("/api/v1/auth/change-password", response_model=AuthUserResponse, tags=["auth"])
    async def auth_change_password(
        request: Request,
        response: Response,
        payload: AuthChangePasswordRequest,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> AuthUserResponse:
        _verify_csrf_origin(request, allowed_origins)
        # Bound current-password guessing from a hijacked session (Argon2 verify is costly).
        _enforce_ip_rate_limit(request, "change-password")
        try:
            result = await auth_service.change_password(
                user_id=user.user_id,
                current_password=payload.current_password,
                new_password=payload.new_password,
                current_raw_token=request.cookies.get(cookie_name),
                remember_me=user.remember_me,
            )
        except PasswordPolicyError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "WEAK_PASSWORD", "message": str(exc)},
                headers={"Cache-Control": "no-store"},
            ) from exc
        except InvalidCredentialsError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_CURRENT_PASSWORD", "message": str(exc)},
                headers={"Cache-Control": "no-store"},
            ) from exc
        except AuthStoreError as exc:
            logger.warning("Auth storage error during change-password: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "AUTH_STORAGE_UNAVAILABLE",
                    "message": _AUTH_STORAGE_UNAVAILABLE_MESSAGE,
                },
                headers={"Cache-Control": "no-store"},
            ) from exc

        _set_session_cookie(
            response,
            cookie_name=cookie_name,
            raw_token=result.raw_token,
            max_age_seconds=result.max_age_seconds,
            secure=cookie_secure,
        )
        response.headers["Cache-Control"] = "no-store"
        return _to_auth_user_response(result.user)

    @app.get(
        "/api/v1/markets/catalog",
        response_model=CatalogResponse,
        tags=["markets"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def get_markets_catalog(
        group: Annotated[
            CatalogGroup | None,
            Query(description="Optional catalog group filter (e.g. indices, stocks)"),
        ] = None,
        index: Annotated[
            str | None,
            Query(description="Optional parent index filter (e.g. US500, IBEX35)"),
        ] = None,
    ) -> CatalogResponse:
        return market_service.get_catalog(group=group, index=index)

    @app.get(
        "/api/v1/markets/search",
        response_model=MarketSearchResponse,
        tags=["markets"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def search_markets(
        q: Annotated[str, Query(min_length=1, max_length=64, description="Search query")],
        limit: Annotated[int, Query(ge=1, le=30, description="Max results")] = 15,
    ) -> MarketSearchResponse:
        return await market_service.search_markets(q, limit=limit)

    @app.get(
        "/api/v1/markets/candles/bundle",
        tags=["markets"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def get_market_candles_bundle(
        request: Request,
        scope: Annotated[
            str,
            Query(
                min_length=3,
                max_length=64,
                description="Curated market bundle scope (e.g. index:US500, tab:indices)",
            ),
        ],
        part: Annotated[
            int,
            Query(ge=0, le=99, description="Zero-based bundle part index for large scopes"),
        ] = 0,
        refresh: Annotated[
            bool,
            Query(description="Bypass cached bundle (rate-limited per scope)"),
        ] = False,
        if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
    ) -> Response:
        try:
            blob = await market_service.get_candles_bundle(
                scope=scope, part=part, force_refresh=refresh
            )
        except BundleScopeNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "INVALID_BUNDLE_SCOPE", "message": str(exc)},
            ) from exc
        except HistoryUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "HISTORY_UNAVAILABLE", "message": str(exc)},
            ) from exc

        base_headers = {
            "ETag": blob.etag,
            "Vary": "Accept-Encoding",
            "Cache-Control": "no-store" if refresh else "private, max-age=300",
            "X-Bundle-Built-At": blob.updated_at.isoformat(),
        }
        if not refresh and _etag_matches(if_none_match, blob.etag):
            return Response(status_code=304, headers=base_headers)

        accept_encoding = request.headers.get("accept-encoding", "").lower()
        if "gzip" in accept_encoding:
            return Response(
                content=blob.payload_gz,
                media_type="application/json",
                headers={**base_headers, "Content-Encoding": "gzip"},
            )

        plain_bytes = await asyncio.to_thread(gzip.decompress, blob.payload_gz)
        return Response(
            content=plain_bytes,
            media_type="application/json",
            headers=base_headers,
        )

    @app.get(
        "/api/v1/markets",
        response_model=MarketsResponse,
        tags=["markets"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def list_markets(
        symbols: Annotated[
            str | None,
            Query(description="Optional comma-separated symbols to quote"),
        ] = None,
    ) -> MarketsResponse:
        parsed_symbols = (
            [part.strip() for part in symbols.split(",") if part.strip()]
            if symbols is not None
            else None
        )
        try:
            return await market_service.get_markets_summary(symbols=parsed_symbols)
        except UpstreamUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "UPSTREAM_UNAVAILABLE", "message": str(exc)},
            ) from exc

    @app.get(
        "/api/v1/markets/{symbol}/candles",
        response_model=CandlesResponse,
        tags=["markets"],
        dependencies=[Depends(require_authenticated_user)],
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
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> PortfolioEnvelopeResponse:
        key_hash = account_portfolio_key_hash(user.user_id)
        try:
            stored = await portfolio_service.get_portfolio(key_hash)
        except PortfolioNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "PORTFOLIO_NOT_FOUND", "message": str(exc)},
            ) from exc
        except PortfolioStoreError as exc:
            logger.warning("Portfolio storage read failed: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PORTFOLIO_STORAGE_UNAVAILABLE",
                    "message": _PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE,
                },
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
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> PortfolioEnvelopeResponse:
        _verify_csrf_origin(request, allowed_origins)
        key_hash = account_portfolio_key_hash(user.user_id)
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
            logger.warning("Portfolio storage write failed: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PORTFOLIO_STORAGE_UNAVAILABLE",
                    "message": _PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE,
                },
            ) from exc

        response.headers["ETag"] = f'"{stored.version}"'
        response.headers["Cache-Control"] = "no-store"
        return PortfolioEnvelopeResponse(version=stored.version, portfolio=stored.document)

    @app.post(
        "/api/v1/portfolio/import-legacy",
        response_model=LegacyPortfolioImportResponse,
        tags=["portfolio"],
    )
    async def import_legacy_portfolio(
        request: Request,
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
        legacy_key_hash: Annotated[str, Depends(_require_portfolio_key_hash)],
    ) -> LegacyPortfolioImportResponse:
        _verify_csrf_origin(request, allowed_origins)
        account_key_hash = account_portfolio_key_hash(user.user_id)
        try:
            await portfolio_service.get_portfolio(account_key_hash)
        except PortfolioNotFoundError:
            pass
        except PortfolioStoreError as exc:
            logger.warning("Portfolio storage check failed during legacy import: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PORTFOLIO_STORAGE_UNAVAILABLE",
                    "message": _PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE,
                },
            ) from exc
        else:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PORTFOLIO_ALREADY_EXISTS",
                    "message": "Account already has a saved portfolio; legacy import skipped.",
                },
            )

        try:
            legacy = await portfolio_service.get_portfolio(legacy_key_hash)
        except PortfolioNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "LEGACY_PORTFOLIO_NOT_FOUND", "message": str(exc)},
            ) from exc
        except PortfolioStoreError as exc:
            logger.warning("Portfolio storage read failed during legacy import: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PORTFOLIO_STORAGE_UNAVAILABLE",
                    "message": _PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE,
                },
            ) from exc

        try:
            saved = await portfolio_service.save_portfolio(
                key_hash=account_key_hash,
                document=legacy.document,
                expected_version="0",
            )
        except PortfolioConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PORTFOLIO_ALREADY_EXISTS",
                    "message": "Account already has a saved portfolio; legacy import skipped.",
                },
            ) from exc
        except PortfolioStoreError as exc:
            logger.warning("Portfolio storage write failed during legacy import: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "PORTFOLIO_STORAGE_UNAVAILABLE",
                    "message": _PORTFOLIO_STORAGE_UNAVAILABLE_MESSAGE,
                },
            ) from exc

        response.headers["ETag"] = f'"{saved.version}"'
        response.headers["Cache-Control"] = "no-store"
        return LegacyPortfolioImportResponse(
            imported=True,
            already_exists=False,
            message="Legacy portfolio imported to your account.",
            version=saved.version,
            portfolio=saved.document,
        )

    @app.post(
        "/api/v1/strategies/buy-hold-horizons/stream",
        tags=["strategies"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def stream_buy_hold_horizons(
        payload: BuyHoldHorizonsStreamRequest,
    ) -> StreamingResponse:
        return StreamingResponse(
            horizon_service.stream_horizons(payload),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get(
        "/api/v1/strategies/recent-entries",
        tags=["strategies"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def get_recent_entries(
        strategy_ids: Annotated[
            str | None,
            Query(description="Optional comma-separated strategy ids"),
        ] = None,
        extra_symbols: Annotated[
            str | None,
            Query(description="Optional comma-separated non-curated symbols"),
        ] = None,
        refresh: Annotated[
            bool,
            Query(description="Bypass server RAM cache to fetch the latest stored snapshot"),
        ] = False,
        if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
    ) -> Response:
        parsed_strategy_ids = (
            [part.strip() for part in strategy_ids.split(",") if part.strip()]
            if strategy_ids is not None
            else None
        )
        parsed_extra_symbols = (
            [part.strip() for part in extra_symbols.split(",") if part.strip()]
            if extra_symbols is not None
            else []
        )
        try:
            validated = RecentEntriesStreamRequest(
                strategy_ids=parsed_strategy_ids,
                extra_symbols=parsed_extra_symbols,
                refresh=refresh,
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "loc": list(err.get("loc", ())),
                        "msg": str(err.get("msg", "Invalid query parameter.")),
                        "type": str(err.get("type", "value_error")),
                    }
                    for err in exc.errors(include_url=False, include_input=False)
                ],
            ) from exc

        snapshot = await recent_entries_service.get_snapshot(
            strategy_ids=validated.strategy_ids,
            extra_symbols=validated.extra_symbols,
            refresh=validated.refresh,
        )
        if snapshot is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "RECENT_ENTRIES_SNAPSHOT_MISSING",
                    "message": "Precomputed recent entries snapshot is not available yet.",
                },
                headers={"Cache-Control": "no-store"},
            )

        headers = {
            "ETag": snapshot.etag,
            "Vary": "Accept-Encoding",
            "Cache-Control": "no-store" if validated.refresh else "private, max-age=300",
            "X-Snapshot-Built-At": snapshot.built_at.isoformat(),
        }
        if not validated.refresh and _etag_matches(if_none_match, snapshot.etag):
            return Response(status_code=304, headers=headers)
        return JSONResponse(content=snapshot.payload, headers=headers)

    @app.post(
        "/api/v1/strategies/recent-entries/stream",
        tags=["strategies"],
        dependencies=[Depends(require_authenticated_user)],
    )
    async def stream_recent_entries(
        payload: RecentEntriesStreamRequest,
    ) -> StreamingResponse:
        return StreamingResponse(
            recent_entries_service.stream_recent_entries(payload),
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    def _raise_ibkr_error(exc: Exception) -> None:
        if isinstance(exc, IbkrSyncCooldownError):
            raise HTTPException(
                status_code=429,
                detail={"code": exc.code, "message": exc.message},
                headers={
                    "Retry-After": str(exc.retry_after_seconds),
                    "Cache-Control": "no-store",
                },
            ) from exc
        if isinstance(exc, (IbkrServiceError, IbkrFlexError)):
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
                headers={"Cache-Control": "no-store"},
            ) from exc
        if isinstance(exc, IbkrEncryptionNotConfiguredError):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "IBKR_ENCRYPTION_NOT_CONFIGURED",
                    "message": (
                        "IBKR token encryption is not configured on this server. "
                        "Use manual XML upload or configure IBKR_ENCRYPTION_KEY."
                    ),
                },
                headers={"Cache-Control": "no-store"},
            ) from exc
        if isinstance(exc, IbkrEncryptionError):
            raise HTTPException(
                status_code=400,
                detail={"code": "IBKR_DECRYPT_FAILED", "message": str(exc)},
                headers={"Cache-Control": "no-store"},
            ) from exc
        if isinstance(exc, IbkrStoreError):
            logger.warning("IBKR storage failure: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "IBKR_STORAGE_UNAVAILABLE",
                    "message": _IBKR_STORAGE_UNAVAILABLE_MESSAGE,
                },
                headers={"Cache-Control": "no-store"},
            ) from exc
        raise exc

    @app.get(
        "/api/v1/ibkr/status",
        response_model=IbkrConnectionStatusResponse,
        tags=["ibkr"],
    )
    async def get_ibkr_status(
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> IbkrConnectionStatusResponse:
        response.headers["Cache-Control"] = "no-store"
        try:
            return await ibkr_service.get_status(user.user_id)
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    @app.put(
        "/api/v1/ibkr/connection",
        response_model=IbkrConnectionStatusResponse | IbkrSyncResponse,
        tags=["ibkr"],
    )
    async def upsert_ibkr_connection(
        request: Request,
        response: Response,
        payload: IbkrConnectionUpsertRequest,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> IbkrConnectionStatusResponse | IbkrSyncResponse:
        _verify_csrf_origin(request, allowed_origins)
        _enforce_ip_rate_limit(request, "ibkr-connection")
        response.headers["Cache-Control"] = "no-store"
        try:
            return await ibkr_service.upsert_connection(user.user_id, payload)
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    @app.delete(
        "/api/v1/ibkr/connection",
        response_model=IbkrConnectionStatusResponse,
        tags=["ibkr"],
    )
    async def delete_ibkr_connection(
        request: Request,
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
        delete_snapshot: Annotated[bool, Query()] = False,
    ) -> IbkrConnectionStatusResponse:
        _verify_csrf_origin(request, allowed_origins)
        response.headers["Cache-Control"] = "no-store"
        try:
            return await ibkr_service.delete_connection(
                user.user_id,
                delete_snapshot=delete_snapshot,
            )
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    @app.get(
        "/api/v1/ibkr/snapshot",
        response_model=IbkrSnapshotDocument,
        tags=["ibkr"],
    )
    async def get_ibkr_snapshot(
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> IbkrSnapshotDocument:
        response.headers["Cache-Control"] = "no-store"
        try:
            return await ibkr_service.get_snapshot(user.user_id)
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    @app.post(
        "/api/v1/ibkr/sync",
        response_model=IbkrSyncResponse,
        tags=["ibkr"],
    )
    async def sync_ibkr_account(
        request: Request,
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> IbkrSyncResponse:
        _verify_csrf_origin(request, allowed_origins)
        _enforce_ip_rate_limit(request, "ibkr-sync")
        response.headers["Cache-Control"] = "no-store"
        try:
            return await ibkr_service.sync_from_flex(user.user_id)
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    @app.post(
        "/api/v1/ibkr/import-xml",
        response_model=IbkrSyncResponse,
        tags=["ibkr"],
    )
    async def import_ibkr_xml(
        request: Request,
        response: Response,
        user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    ) -> IbkrSyncResponse:
        _verify_csrf_origin(request, allowed_origins)
        _enforce_ip_rate_limit(request, "ibkr-import")
        response.headers["Cache-Control"] = "no-store"
        max_bytes = cfg.ibkr_max_upload_bytes
        max_mib = max_bytes // (1024 * 1024)
        content_length_raw = request.headers.get("content-length")
        if content_length_raw:
            try:
                if int(content_length_raw) > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "PAYLOAD_TOO_LARGE",
                            "message": f"Flex XML upload exceeds {max_mib} MiB limit.",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
            except ValueError:
                pass

        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "PAYLOAD_TOO_LARGE",
                        "message": f"Flex XML upload exceeds {max_mib} MiB limit.",
                    },
                    headers={"Cache-Control": "no-store"},
                )
            chunks.append(chunk)

        try:
            return await ibkr_service.import_xml(user.user_id, b"".join(chunks))
        except Exception as exc:
            _raise_ibkr_error(exc)
            raise

    return app


app = create_app()

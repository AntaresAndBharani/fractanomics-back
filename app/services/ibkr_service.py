from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import UTC, date, datetime
from typing import Literal

from app.instruments import (
    AssetClass,
    CatalogGroup,
    InstrumentSpec,
    find_curated_by_upstream,
    get_instrument,
    validate_dynamic_symbol,
)
from app.models import (
    IbkrAccountData,
    IbkrAccountSummary,
    IbkrCashBalance,
    IbkrCashFlow,
    IbkrConnectionStatusResponse,
    IbkrConnectionUpsertRequest,
    IbkrNavPoint,
    IbkrPosition,
    IbkrResolvedInstrument,
    IbkrSnapshotDocument,
    IbkrSyncResponse,
    IbkrTrade,
)
from app.providers.ibkr_flex import (
    IbkrFlexClient,
    IbkrFlexError,
    IbkrParsedStatement,
    parse_flex_xml,
)
from app.providers.yahoo import YahooFinanceProvider
from app.storage.ibkr_store import (
    IbkrConnectionRecord,
    IbkrCrypto,
    IbkrEncryptionError,
    IbkrStore,
    mask_token_tail,
)

logger = logging.getLogger(__name__)

_EXPIRY_WARNING_DAYS = 14
# Upper bound on Yahoo fallback lookups per snapshot build. Uploaded Flex XML is untrusted and
# may list arbitrarily many distinct symbols; without a cap a single upload fans out into an
# unbounded number of outbound Yahoo searches (resource exhaustion / upstream IP blocking).
_MAX_REMOTE_SYMBOL_LOOKUPS = 200
_CONFIDENT_YAHOO_SCORE = 150
_CHARTABLE_CATEGORIES = frozenset({"STK", "ETF", "FUND", "EQUITY"})
_NON_CHARTABLE_CATEGORIES = frozenset({"OPT", "FOP", "FUT", "BOND", "WAR", "CASH", "CFD", "BILL"})
_US_EXCHANGES = frozenset(
    {"NASDAQ", "NYSE", "ARCA", "BATS", "IEX", "AMEX", "SMART", "PINK", "OTC", "BYX", "EDGX"}
)
_EXCHANGE_SUFFIXES: dict[str, str] = {
    "IBIS": ".DE",
    "IBIS2": ".DE",
    "XETRA": ".DE",
    "FWB": ".F",
    "FWB2": ".F",
    "BM": ".MC",
    "MEFF": ".MC",
    "LSE": ".L",
    "LSEETF": ".L",
    "SBF": ".PA",
    "AEB": ".AS",
    "EBS": ".SW",
    "SWX": ".SW",
    "BVME": ".MI",
    "BVME.ETF": ".MI",
    "TSE": ".TO",
    "VENTURE": ".V",
    "SEHK": ".HK",
    "TSEJ": ".T",
    "ASX": ".AX",
    "SGX": ".SI",
    "VSE": ".VI",
    "SFB": ".ST",
    "CPH": ".CO",
    "OSE": ".OL",
    "HEX": ".HE",
    "WSE": ".WA",
    "EBR": ".BR",
    "BVMF": ".SA",
    "MEXI": ".MX",
}
_YAHOO_EXCHANGE_CODES: dict[str, frozenset[str]] = {
    "IBIS": frozenset({"GER", "FRA", "ETR"}),
    "IBIS2": frozenset({"GER", "FRA", "ETR"}),
    "XETRA": frozenset({"GER", "FRA", "ETR"}),
    "FWB": frozenset({"FRA", "GER", "ETR"}),
    "FWB2": frozenset({"FRA", "GER", "ETR"}),
    "BM": frozenset({"MCE"}),
    "MEFF": frozenset({"MCE"}),
    "LSE": frozenset({"LSE", "IOB"}),
    "LSEETF": frozenset({"LSE", "IOB"}),
    "SBF": frozenset({"PAR"}),
    "AEB": frozenset({"AMS"}),
    "EBS": frozenset({"EBS"}),
    "SWX": frozenset({"EBS"}),
    "BVME": frozenset({"MIL"}),
    "BVME.ETF": frozenset({"MIL"}),
    "TSE": frozenset({"TOR"}),
    "VENTURE": frozenset({"VAN"}),
    "SEHK": frozenset({"HKG"}),
    "TSEJ": frozenset({"JPX", "TYO"}),
    "ASX": frozenset({"ASX"}),
    "SGX": frozenset({"SES"}),
    "VSE": frozenset({"VIE"}),
    "SFB": frozenset({"STO"}),
    "CPH": frozenset({"CPH"}),
    "OSE": frozenset({"OSL"}),
    "HEX": frozenset({"HEL"}),
    "WSE": frozenset({"WSE"}),
    "EBR": frozenset({"BRU"}),
    "BVMF": frozenset({"SAO"}),
    "MEXI": frozenset({"MEX"}),
}
_EXCHANGE_SUFFIX_FAMILIES: dict[str, frozenset[str]] = {
    "IBIS": frozenset({".DE", ".F"}),
    "IBIS2": frozenset({".DE", ".F"}),
    "XETRA": frozenset({".DE", ".F"}),
    "FWB": frozenset({".F", ".DE"}),
    "FWB2": frozenset({".F", ".DE"}),
}
_US_YAHOO_EXCHANGES = frozenset({"NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS", "BATS", "IEX"})
_OTC_YAHOO_EXCHANGES = frozenset({"PNK", "OQX", "OQB", "OTC", "YHD"})


class IbkrServiceError(Exception):
    """Base structured domain error raised by IbkrService."""

    def __init__(self, message: str, *, code: str, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class IbkrNotConnectedError(IbkrServiceError):
    def __init__(self) -> None:
        super().__init__(
            "No IBKR Flex connection is configured for this account.",
            code="IBKR_NOT_CONNECTED",
            status_code=400,
        )


class IbkrSnapshotNotFoundError(IbkrServiceError):
    def __init__(self) -> None:
        super().__init__(
            "No synced IBKR snapshot is available yet.",
            code="IBKR_SNAPSHOT_NOT_FOUND",
            status_code=404,
        )


class IbkrSyncCooldownError(IbkrServiceError):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(
            f"Please wait {retry_after_seconds}s before syncing IBKR again.",
            code="RATE_LIMITED",
            status_code=429,
        )
        self.retry_after_seconds = retry_after_seconds


async def _parse_flex_xml_off_loop(raw_xml: bytes) -> IbkrParsedStatement:
    """Parse Flex XML in a worker thread.

    Uploaded/downloaded Flex XML can be several MiB of attacker-influenced markup; parsing it
    synchronously would block the event loop and stall every concurrent request.
    """
    return await asyncio.to_thread(parse_flex_xml, raw_xml)


def _is_chartable_category(asset_category: str, listing_exchange: str) -> bool:
    cat = asset_category.strip().upper()
    if cat in _NON_CHARTABLE_CATEGORIES:
        return False
    if cat in _CHARTABLE_CATEGORIES:
        return True
    if not cat:
        return bool(listing_exchange.strip())
    return False


def _candidate_symbols(ibkr_symbol: str, listing_exchange: str) -> list[str]:
    raw = ibkr_symbol.strip().upper().replace(" ", ".")
    if not raw:
        return []
    candidates: list[str] = []
    exch = listing_exchange.strip().upper()
    suffix = _EXCHANGE_SUFFIXES.get(exch)
    if suffix and not raw.endswith(suffix):
        candidates.append(f"{raw}{suffix}")
    if exch in _US_EXCHANGES or not suffix:
        candidates.append(raw)
        if "." in raw:
            candidates.append(raw.replace(".", "-"))
    if raw not in candidates:
        candidates.append(raw)
    deduped: list[str] = []
    for item in candidates:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _spec_to_resolved(spec: InstrumentSpec) -> IbkrResolvedInstrument:
    return IbkrResolvedInstrument(
        symbol=spec.symbol,
        name=spec.name,
        category=spec.category,
        group=spec.group,
        asset_class=spec.asset_class,
        currency=spec.currency,
        decimals=spec.decimals,
        provider=spec.primary_provider,
        upstream_symbol=spec.primary_symbol,
    )


def _resolve_curated(
    ibkr_symbol: str, listing_exchange: str, currency: str = ""
) -> IbkrResolvedInstrument | None:
    """Resolve an IBKR symbol against the curated catalog only (no network calls)."""
    want_ccy = currency.strip().upper()
    for cand in _candidate_symbols(ibkr_symbol, listing_exchange):
        spec = get_instrument(cand) or find_curated_by_upstream(cand)
        if spec is not None:
            if want_ccy and spec.currency.strip().upper() != want_ccy:
                continue
            return _spec_to_resolved(spec)
    return None


def _expected_yahoo_suffixes(listing_exchange: str) -> frozenset[str]:
    exch = listing_exchange.strip().upper()
    if exch in _EXCHANGE_SUFFIX_FAMILIES:
        return _EXCHANGE_SUFFIX_FAMILIES[exch]
    suffix = _EXCHANGE_SUFFIXES.get(exch)
    if suffix:
        return frozenset({suffix})
    return frozenset()


def _dot_suffix(symbol: str) -> str:
    idx = symbol.rfind(".")
    return symbol[idx:].upper() if idx > 0 else ""


def _score_yahoo_hit(
    *,
    symbol: str,
    exchange: str | None,
    listing_exchange: str,
    currency: str,
    expected_candidates: frozenset[str],
    curated_currency: str | None,
) -> int:
    score = 0
    sym_upper = symbol.upper()
    exch_upper = listing_exchange.strip().upper()
    yahoo_exch = (exchange or "").strip().upper()
    want_ccy = currency.strip().upper()
    suffix = _dot_suffix(sym_upper)
    expected_suffixes = _expected_yahoo_suffixes(exch_upper)
    is_us = exch_upper in _US_EXCHANGES

    if sym_upper in expected_candidates:
        score += 100

    if expected_suffixes:
        if suffix in expected_suffixes:
            score += 50
        elif suffix:
            score -= 40
    elif is_us:
        if not suffix:
            score += 50
        else:
            score -= 40

    expected_yahoo_exch = _YAHOO_EXCHANGE_CODES.get(exch_upper)
    if expected_yahoo_exch and yahoo_exch in expected_yahoo_exch:
        score += 30
    elif is_us and yahoo_exch in _US_YAHOO_EXCHANGES:
        score += 30

    if curated_currency is not None and want_ccy:
        if curated_currency.strip().upper() == want_ccy:
            score += 20
        else:
            score -= 25

    if exch_upper not in {"PINK", "OTC"}:
        is_otc_code = yahoo_exch in _OTC_YAHOO_EXCHANGES
        is_otc_ticker = (
            not suffix
            and len(sym_upper) == 5
            and sym_upper.isalpha()
            and sym_upper.endswith(("F", "Y"))
        )
        if is_otc_code or is_otc_ticker:
            score -= 60

    return score


def _quote_type_to_group(quote_type: str) -> tuple[AssetClass, CatalogGroup, str]:
    qt = quote_type.strip().upper()
    if qt == "ETF":
        return "etf", "etfs", "ETF"
    if qt == "INDEX":
        return "equity_index", "indices", "Equity Index"
    if qt == "CRYPTOCURRENCY":
        return "crypto_spot", "crypto", "Crypto"
    if qt == "FUTURE":
        return "continuous_futures", "commodities", "Futures"
    return "equity", "stocks", "Stock"


def _compute_expiry_flags(token_expires_at: str | None) -> tuple[bool, bool]:
    if not token_expires_at:
        return False, False
    try:
        expiry = date.fromisoformat(token_expires_at)
    except ValueError:
        return False, False
    today = datetime.now(UTC).date()
    days_left = (expiry - today).days
    if days_left < 0:
        return False, True
    if days_left <= _EXPIRY_WARNING_DAYS:
        return True, False
    return False, False


def _build_status_response(
    *,
    conn: IbkrConnectionRecord | None,
    snapshot: IbkrSnapshotDocument | None,
    encryption_configured: bool,
) -> IbkrConnectionStatusResponse:
    expiring_soon, expired = _compute_expiry_flags(conn.token_expires_at if conn else None)
    account_ids = [acct.summary.account_id for acct in snapshot.accounts] if snapshot else []
    last_synced_at = snapshot.synced_at if snapshot else (conn.last_synced_at if conn else None)
    last_sync_source = snapshot.source if snapshot else (conn.last_sync_source if conn else None)
    return IbkrConnectionStatusResponse(
        connected=conn is not None,
        has_snapshot=snapshot is not None,
        encryption_configured=encryption_configured,
        token_hint=conn.token_hint if conn else None,
        query_id=conn.query_id if conn else None,
        token_expires_at=conn.token_expires_at if conn else None,
        token_expiring_soon=expiring_soon,
        token_expired=expired,
        last_synced_at=last_synced_at,
        last_sync_source=last_sync_source,
        last_sync_error=conn.last_sync_error if conn else None,
        last_sync_error_code=conn.last_sync_error_code if conn else None,
        account_ids=account_ids,
    )


class IbkrService:
    """Orchestrates IBKR Flex credentials, sync cooldowns, symbol resolution, and snapshots."""

    def __init__(
        self,
        *,
        store: IbkrStore,
        crypto: IbkrCrypto,
        flex_client: IbkrFlexClient,
        yahoo_provider: YahooFinanceProvider | None = None,
        sync_cooldown_seconds: int = 60,
    ) -> None:
        self._store = store
        self._crypto = crypto
        self._flex_client = flex_client
        self._yahoo = yahoo_provider
        self._cooldown_seconds = max(0, sync_cooldown_seconds)
        self._last_sync_monotonic: dict[str, float] = {}

    def _check_and_mark_cooldown(self, user_id: str) -> None:
        if self._cooldown_seconds <= 0:
            return
        now = time.monotonic()
        prev = self._last_sync_monotonic.get(user_id)
        if prev is not None:
            elapsed = now - prev
            if elapsed < self._cooldown_seconds:
                retry_after = max(1, math.ceil(self._cooldown_seconds - elapsed))
                raise IbkrSyncCooldownError(retry_after)
        self._last_sync_monotonic[user_id] = now

    async def get_status(self, user_id: str) -> IbkrConnectionStatusResponse:
        conn = await self._store.get_connection(user_id)
        snapshot = await self._store.get_snapshot(user_id)
        return _build_status_response(
            conn=conn,
            snapshot=snapshot,
            encryption_configured=self._crypto.is_configured,
        )

    async def get_snapshot(self, user_id: str) -> IbkrSnapshotDocument:
        snapshot = await self._store.get_snapshot(user_id)
        if snapshot is None:
            raise IbkrSnapshotNotFoundError()
        return snapshot

    async def upsert_connection(
        self,
        user_id: str,
        payload: IbkrConnectionUpsertRequest,
    ) -> IbkrConnectionStatusResponse | IbkrSyncResponse:
        existing = await self._store.get_connection(user_id)
        now = datetime.now(UTC)

        if payload.flex_token is not None:
            raw_token = payload.flex_token
            encrypted_token = self._crypto.encrypt(raw_token)
            token_hint = mask_token_tail(raw_token)
        else:
            if existing is None:
                raise IbkrServiceError(
                    "Flex Web Service token is required when connecting for the first time.",
                    code="IBKR_TOKEN_REQUIRED",
                    status_code=400,
                )
            raw_token = self._crypto.decrypt(existing.encrypted_token)
            encrypted_token = existing.encrypted_token
            token_hint = existing.token_hint

        record = IbkrConnectionRecord(
            encrypted_token=encrypted_token,
            token_hint=token_hint,
            query_id=payload.query_id,
            token_expires_at=payload.token_expires_at,
            created_at=existing.created_at if existing else now,
            updated_at=now,
            last_synced_at=existing.last_synced_at if existing else None,
            last_sync_source=existing.last_sync_source if existing else None,
            last_sync_error=None,
            last_sync_error_code=None,
        )

        if payload.test_sync:
            self._check_and_mark_cooldown(user_id)
            raw_xml = await self._flex_client.fetch_statement_xml(
                token=raw_token,
                query_id=payload.query_id,
            )
            parsed = await _parse_flex_xml_off_loop(raw_xml)
            snapshot = await self._build_and_save_snapshot(
                user_id=user_id,
                parsed=parsed,
                source="flex_api",
            )
            record.last_synced_at = snapshot.synced_at
            record.last_sync_source = "flex_api"
            record.last_sync_error = None
            record.last_sync_error_code = None
            await self._store.save_connection(user_id, record)
            status = _build_status_response(
                conn=record,
                snapshot=snapshot,
                encryption_configured=self._crypto.is_configured,
            )
            return IbkrSyncResponse(status=status, snapshot=snapshot)

        await self._store.save_connection(user_id, record)
        existing_snapshot = await self._store.get_snapshot(user_id)
        return _build_status_response(
            conn=record,
            snapshot=existing_snapshot,
            encryption_configured=self._crypto.is_configured,
        )

    async def delete_connection(
        self,
        user_id: str,
        *,
        delete_snapshot: bool = False,
    ) -> IbkrConnectionStatusResponse:
        await self._store.delete_connection(user_id)
        if delete_snapshot:
            await self._store.delete_snapshot(user_id)
        snapshot = await self._store.get_snapshot(user_id)
        return _build_status_response(
            conn=None,
            snapshot=snapshot,
            encryption_configured=self._crypto.is_configured,
        )

    async def sync_from_flex(self, user_id: str) -> IbkrSyncResponse:
        conn = await self._store.get_connection(user_id)
        if conn is None:
            raise IbkrNotConnectedError()

        self._check_and_mark_cooldown(user_id)
        try:
            raw_token = self._crypto.decrypt(conn.encrypted_token)
        except IbkrEncryptionError as exc:
            conn.last_sync_error = str(exc)
            conn.last_sync_error_code = "IBKR_DECRYPT_FAILED"
            conn.updated_at = datetime.now(UTC)
            await self._store.save_connection(user_id, conn)
            raise

        try:
            raw_xml = await self._flex_client.fetch_statement_xml(
                token=raw_token,
                query_id=conn.query_id,
            )
            parsed = await _parse_flex_xml_off_loop(raw_xml)
            snapshot = await self._build_and_save_snapshot(
                user_id=user_id,
                parsed=parsed,
                source="flex_api",
            )
        except IbkrFlexError as exc:
            conn.last_sync_error = exc.message
            conn.last_sync_error_code = exc.code
            conn.updated_at = datetime.now(UTC)
            await self._store.save_connection(user_id, conn)
            raise

        conn.last_synced_at = snapshot.synced_at
        conn.last_sync_source = "flex_api"
        conn.last_sync_error = None
        conn.last_sync_error_code = None
        conn.updated_at = datetime.now(UTC)
        await self._store.save_connection(user_id, conn)
        status = _build_status_response(
            conn=conn,
            snapshot=snapshot,
            encryption_configured=self._crypto.is_configured,
        )
        return IbkrSyncResponse(status=status, snapshot=snapshot)

    async def import_xml(self, user_id: str, raw_xml: bytes) -> IbkrSyncResponse:
        parsed = await _parse_flex_xml_off_loop(raw_xml)
        snapshot = await self._build_and_save_snapshot(
            user_id=user_id,
            parsed=parsed,
            source="xml_upload",
        )
        conn = await self._store.get_connection(user_id)
        if conn is not None:
            conn.last_synced_at = snapshot.synced_at
            conn.last_sync_source = "xml_upload"
            conn.last_sync_error = None
            conn.last_sync_error_code = None
            conn.updated_at = datetime.now(UTC)
            await self._store.save_connection(user_id, conn)
        status = _build_status_response(
            conn=conn,
            snapshot=snapshot,
            encryption_configured=self._crypto.is_configured,
        )
        return IbkrSyncResponse(status=status, snapshot=snapshot)

    async def _build_and_save_snapshot(
        self,
        *,
        user_id: str,
        parsed: IbkrParsedStatement,
        source: Literal["flex_api", "xml_upload"],
    ) -> IbkrSnapshotDocument:
        resolved_map: dict[tuple[str, str, str], IbkrResolvedInstrument | None] = {}
        lookup_keys: dict[tuple[str, str, str], tuple[str, str, str, str, str]] = {}

        for acct in parsed.accounts:
            for pos in acct.positions:
                if _is_chartable_category(pos.asset_category, pos.listing_exchange):
                    k = (pos.symbol.upper(), pos.listing_exchange.upper(), pos.isin.upper())
                    lookup_keys.setdefault(
                        k,
                        (pos.symbol, pos.listing_exchange, pos.isin, pos.description, pos.currency),
                    )
            for trade in acct.trades:
                if _is_chartable_category(trade.asset_category, trade.listing_exchange):
                    k = (trade.symbol.upper(), trade.listing_exchange.upper(), trade.isin.upper())
                    lookup_keys.setdefault(
                        k,
                        (
                            trade.symbol,
                            trade.listing_exchange,
                            trade.isin,
                            trade.description,
                            trade.currency,
                        ),
                    )
            for cf in acct.cash_flows:
                if cf.symbol:
                    k = (cf.symbol.upper(), cf.listing_exchange.upper(), cf.isin.upper())
                    lookup_keys.setdefault(
                        k, (cf.symbol, cf.listing_exchange, cf.isin, cf.description, cf.currency)
                    )

        # 1. Resolve against the curated catalog locally (no network) for every key.
        remote_candidates: list[tuple[tuple[str, str, str], tuple[str, str, str, str, str]]] = []
        for key, meta in lookup_keys.items():
            curated = _resolve_curated(meta[0], meta[1], meta[4])
            resolved_map[key] = curated
            if curated is None:
                remote_candidates.append((key, meta))

        # 2. Bounded Yahoo fallback for the remainder (untrusted XML may list unlimited symbols).
        if len(remote_candidates) > _MAX_REMOTE_SYMBOL_LOOKUPS:
            logger.warning(
                "IBKR snapshot has %d unresolved symbols; limiting Yahoo fallback to %d.",
                len(remote_candidates),
                _MAX_REMOTE_SYMBOL_LOOKUPS,
            )
            remote_candidates = remote_candidates[:_MAX_REMOTE_SYMBOL_LOOKUPS]

        semaphore = asyncio.Semaphore(4)

        async def _resolve_one(
            key: tuple[str, str, str],
            meta: tuple[str, str, str, str, str],
        ) -> None:
            sym, exch, isin, desc, currency = meta
            async with semaphore:
                resolved_map[key] = await self._resolve_symbol(
                    ibkr_symbol=sym,
                    listing_exchange=exch,
                    isin=isin,
                    description=desc,
                    currency=currency,
                )

        if remote_candidates and self._yahoo is not None:
            await asyncio.gather(*(_resolve_one(k, m) for k, m in remote_candidates))

        resolved_by_symbol: dict[str, IbkrResolvedInstrument] = {}
        for item in resolved_map.values():
            if item is not None:
                resolved_by_symbol.setdefault(item.symbol, item)

        accounts_out: list[IbkrAccountData] = []
        for acct in parsed.accounts:
            positions_out: list[IbkrPosition] = []
            mapped_count = 0
            unmapped_count = 0
            invested_base = 0.0
            unreal_base = 0.0
            cost_basis_total_abs = 0.0
            cost_basis_positions_count = 0
            missing_cost_basis_count = 0

            for pos in acct.positions:
                k = (pos.symbol.upper(), pos.listing_exchange.upper(), pos.isin.upper())
                resolved = (
                    resolved_map.get(k)
                    if _is_chartable_category(pos.asset_category, pos.listing_exchange)
                    else None
                )
                portal_sym = resolved.symbol if resolved else None
                is_mapped = portal_sym is not None
                if is_mapped:
                    mapped_count += 1
                else:
                    unmapped_count += 1
                invested_base += pos.position_value_base
                if pos.cost_basis_available:
                    unreal_base += pos.unrealized_pnl_base
                    cost_basis_total_abs += abs(pos.cost_basis_base)
                    cost_basis_positions_count += 1
                else:
                    missing_cost_basis_count += 1
                positions_out.append(
                    IbkrPosition(
                        account_id=pos.account_id,
                        ibkr_symbol=pos.symbol,
                        portal_symbol=portal_sym,
                        mapped=is_mapped,
                        description=pos.description,
                        asset_category=pos.asset_category,
                        listing_exchange=pos.listing_exchange,
                        isin=pos.isin,
                        conid=pos.conid,
                        currency=pos.currency,
                        quantity=pos.quantity,
                        multiplier=pos.multiplier,
                        avg_cost=pos.avg_cost,
                        eod_price=pos.eod_price,
                        position_value_native=pos.position_value_native,
                        position_value_base=pos.position_value_base,
                        cost_basis_base=pos.cost_basis_base,
                        cost_basis_available=pos.cost_basis_available,
                        unrealized_pnl_base=pos.unrealized_pnl_base,
                        unrealized_pnl_pct=pos.unrealized_pnl_pct,
                        fx_rate_to_base=pos.fx_rate_to_base,
                        report_date=pos.report_date,
                    )
                )

            positions_out.sort(key=lambda p: abs(p.position_value_base), reverse=True)

            trades_out: list[IbkrTrade] = []
            realized_pnl_base = 0.0
            for tr in acct.trades:
                k = (tr.symbol.upper(), tr.listing_exchange.upper(), tr.isin.upper())
                resolved = (
                    resolved_map.get(k)
                    if _is_chartable_category(tr.asset_category, tr.listing_exchange)
                    else None
                )
                side: Literal["BUY", "SELL", "OTHER"] = (
                    "BUY" if tr.side == "BUY" else "SELL" if tr.side == "SELL" else "OTHER"
                )
                realized_pnl_base += tr.realized_pnl_base
                trades_out.append(
                    IbkrTrade(
                        trade_id=tr.trade_id,
                        account_id=tr.account_id,
                        trade_date=tr.trade_date,
                        date_time=tr.date_time,
                        ibkr_symbol=tr.symbol,
                        portal_symbol=resolved.symbol if resolved else None,
                        mapped=resolved is not None,
                        description=tr.description,
                        asset_category=tr.asset_category,
                        side=side,
                        quantity=tr.quantity,
                        trade_price=tr.trade_price,
                        proceeds=tr.proceeds,
                        commission=tr.commission,
                        currency=tr.currency,
                        realized_pnl_base=tr.realized_pnl_base,
                        fx_rate_to_base=tr.fx_rate_to_base,
                    )
                )

            cash_out = [
                IbkrCashBalance(
                    account_id=cb.account_id,
                    currency=cb.currency,
                    ending_cash=cb.ending_cash,
                    fx_rate_to_base=cb.fx_rate_to_base,
                    base_value=cb.base_value,
                    interest_ytd=cb.interest_ytd,
                    dividends_ytd=cb.dividends_ytd,
                )
                for cb in acct.cash_balances
            ]
            cash_base = sum(cb.base_value for cb in cash_out)

            flows_out: list[IbkrCashFlow] = []
            for cf in acct.cash_flows:
                portal_sym = None
                if cf.symbol:
                    k = (cf.symbol.upper(), cf.listing_exchange.upper(), cf.isin.upper())
                    resolved = resolved_map.get(k)
                    portal_sym = resolved.symbol if resolved else None
                flows_out.append(
                    IbkrCashFlow(
                        transaction_id=cf.transaction_id,
                        account_id=cf.account_id,
                        date=cf.date,
                        flow_type=cf.flow_type,
                        ibkr_symbol=cf.symbol,
                        portal_symbol=portal_sym,
                        description=cf.description,
                        currency=cf.currency,
                        gross_amount=cf.gross_amount,
                        withholding_tax=cf.withholding_tax,
                        net_amount_base=cf.net_amount_base,
                        fx_rate_to_base=cf.fx_rate_to_base,
                    )
                )

            nav_out = [
                IbkrNavPoint(
                    date=np.date,
                    total_base=np.total_base,
                    cash_base=np.cash_base,
                    stock_base=np.stock_base,
                )
                for np in acct.nav_history
            ]
            nav_base = nav_out[-1].total_base if nav_out else invested_base + cash_base
            unreal_pct = (
                (unreal_base / cost_basis_total_abs) * 100.0 if cost_basis_total_abs > 1e-9 else 0.0
            )

            accounts_out.append(
                IbkrAccountData(
                    summary=IbkrAccountSummary(
                        account_id=acct.account_id,
                        account_alias=acct.account_alias,
                        base_currency=acct.base_currency,
                        report_date=acct.report_date,
                        nav_base=nav_base,
                        invested_base=invested_base,
                        cash_base=cash_base,
                        unrealized_pnl_base=unreal_base,
                        unrealized_pnl_pct=unreal_pct,
                        realized_pnl_base=realized_pnl_base,
                        mapped_positions_count=mapped_count,
                        unmapped_positions_count=unmapped_count,
                        cost_basis_positions_count=cost_basis_positions_count,
                        missing_cost_basis_count=missing_cost_basis_count,
                    ),
                    positions=positions_out,
                    trades=trades_out,
                    cash_balances=cash_out,
                    cash_flows=flows_out,
                    nav_history=nav_out,
                )
            )

        snapshot = IbkrSnapshotDocument(
            synced_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            source=source,
            statement_from=parsed.statement_from,
            statement_to=parsed.statement_to,
            accounts=accounts_out,
            resolved_instruments=sorted(resolved_by_symbol.values(), key=lambda i: i.symbol),
        )
        await self._store.save_snapshot(user_id, snapshot)
        return snapshot

    async def _resolve_symbol(
        self,
        *,
        ibkr_symbol: str,
        listing_exchange: str,
        isin: str,
        description: str,
        currency: str,
    ) -> IbkrResolvedInstrument | None:
        # 1. Exact curated catalog or upstream match matching currency (zero network calls).
        curated_match = _resolve_curated(ibkr_symbol, listing_exchange, currency)
        if curated_match is not None:
            return curated_match

        # 2. Fallback to Yahoo search scoring candidate ticker and ISIN hits by exchange/currency.
        if self._yahoo is not None:
            candidates = _candidate_symbols(ibkr_symbol, listing_exchange)
            expected_candidates = frozenset(c.upper() for c in candidates)
            queries: list[str] = []
            if candidates:
                queries.append(candidates[0])
            if (
                len(isin) == 12
                and isin.isalnum()
                and isin.upper() not in {q.upper() for q in queries}
            ):
                queries.append(isin)

            best_score: int | None = None
            best_instrument: IbkrResolvedInstrument | None = None
            seen_symbols: set[str] = set()

            for query in queries:
                try:
                    hits = await self._yahoo.search_instruments(query, limit=8)
                except Exception as exc:
                    logger.debug("Yahoo IBKR symbol search failed for %s: %s", query, exc)
                    continue
                for hit in hits:
                    try:
                        valid_sym = validate_dynamic_symbol(hit.symbol)
                    except ValueError:
                        continue
                    if valid_sym in seen_symbols:
                        continue
                    seen_symbols.add(valid_sym)

                    curated = get_instrument(valid_sym) or find_curated_by_upstream(valid_sym)
                    curated_ccy = curated.currency if curated is not None else None
                    score = _score_yahoo_hit(
                        symbol=valid_sym,
                        exchange=hit.exchange,
                        listing_exchange=listing_exchange,
                        currency=currency,
                        expected_candidates=expected_candidates,
                        curated_currency=curated_ccy,
                    )
                    if best_score is not None and score <= best_score:
                        continue
                    best_score = score
                    if curated is not None:
                        best_instrument = _spec_to_resolved(curated)
                    else:
                        asset_class, group, category = _quote_type_to_group(hit.quote_type)
                        best_instrument = IbkrResolvedInstrument(
                            symbol=valid_sym,
                            name=hit.name or description or valid_sym,
                            category=category,
                            group=group,
                            asset_class=asset_class,
                            currency=currency or "USD",
                            decimals=2,
                            provider="yahoo",
                            upstream_symbol=valid_sym,
                        )

                # An exact candidate plus matching exchange suffix/code is conclusive; skip the
                # remaining (ISIN) query to keep Yahoo fan-out at one call for the common case.
                if best_score is not None and best_score >= _CONFIDENT_YAHOO_SCORE:
                    break

            return best_instrument

        return None

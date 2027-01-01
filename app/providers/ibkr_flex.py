from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeET

logger = logging.getLogger(__name__)

_DEFAULT_USER_AGENT = "Java/17.0.10"
_RETRYABLE_ERROR_CODES = frozenset({"1019"})
_HTTP_RETRYABLE_STATUS_CODES = frozenset({403, 429, 500, 502, 503, 504})
_HTTP_MAX_RETRIES = 2
_HTTP_403_ERROR_MESSAGE = (
    "IBKR Flex Web Service rejected the request with HTTP 403 (upstream WAF or IP restriction). "
    "Your Flex token is likely still valid; retry shortly, check that 'Valid For IP Address' "
    "is blank in IBKR Flex settings, or use XML upload fallback."
)


class IbkrFlexError(Exception):
    """Structured error raised by the IBKR Flex Web Service v3 client or XML parser."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "IBKR_FLEX_ERROR",
        status_code: int = 502,
        ibkr_error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.ibkr_error_code = ibkr_error_code


class IbkrXmlParseError(IbkrFlexError):
    """Raised when uploaded or downloaded Flex XML is malformed or unsafe."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="IBKR_XML_INVALID", status_code=400)


def _map_ibkr_error(error_code: str, error_message: str) -> IbkrFlexError:
    cleaned_code = error_code.strip()
    cleaned_msg = error_message.strip() or "IBKR returned an error."
    if cleaned_code in {"1012", "1011", "1010", "1003"}:
        return IbkrFlexError(
            "IBKR Flex token is expired or invalid. Generate a new token in IBKR Client Portal.",
            code="IBKR_TOKEN_INVALID",
            status_code=400,
            ibkr_error_code=cleaned_code,
        )
    if cleaned_code in {"1014", "1015"}:
        return IbkrFlexError(
            "IBKR Flex Query ID is invalid or not accessible with this token.",
            code="IBKR_QUERY_INVALID",
            status_code=400,
            ibkr_error_code=cleaned_code,
        )
    if cleaned_code == "1018":
        return IbkrFlexError(
            "IBKR Flex Web Service rate limit reached. Please wait a minute and retry.",
            code="IBKR_RATE_LIMITED",
            status_code=429,
            ibkr_error_code=cleaned_code,
        )
    if cleaned_code == "1019":
        return IbkrFlexError(
            "IBKR is still generating your statement. Please retry in a moment.",
            code="IBKR_STATEMENT_TIMEOUT",
            status_code=504,
            ibkr_error_code=cleaned_code,
        )
    if cleaned_code == "1020":
        return IbkrFlexError(
            "IBKR rejected the Flex request as invalid. Verify your Query ID and XML format.",
            code="IBKR_REQUEST_INVALID",
            status_code=400,
            ibkr_error_code=cleaned_code,
        )
    return IbkrFlexError(
        f"IBKR Flex Web Service error ({cleaned_code}): {cleaned_msg}",
        code="IBKR_FLEX_ERROR",
        status_code=502,
        ibkr_error_code=cleaned_code,
    )


def _safe_float(raw: str | None, default: float = 0.0) -> float:
    if raw is None:
        return default
    text = raw.strip().replace(",", "")
    if not text or text in {"-", "N/A"}:
        return default
    try:
        value = float(text)
    except ValueError:
        return default
    if value != value or value in {float("inf"), float("-inf")}:
        return default
    return value


def _safe_optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip().replace(",", "")
    if not text or text in {"-", "N/A"}:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value != value or value in {float("inf"), float("-inf")}:
        return None
    return value


def _normalize_ibkr_date(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    date_part = text.split(";")[0].split("T")[0].split(" ")[0].strip()
    if len(date_part) == 8 and date_part.isdigit():
        return f"{date_part[0:4]}-{date_part[4:6]}-{date_part[6:8]}"
    if len(date_part) >= 10 and date_part[4] == "-" and date_part[7] == "-":
        return date_part[:10]
    try:
        return datetime.fromisoformat(date_part).date().isoformat()
    except ValueError:
        return None


def _normalize_ibkr_datetime(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    if ";" in text:
        d_part, t_part = text.split(";", 1)
        norm_date = _normalize_ibkr_date(d_part) or d_part
        t_clean = t_part.strip()
        if len(t_clean) == 6 and t_clean.isdigit():
            return f"{norm_date} {t_clean[0:2]}:{t_clean[2:4]}:{t_clean[4:6]}"
        return f"{norm_date} {t_clean}"
    return _normalize_ibkr_date(text) or text


def _child_text(elem: ET.Element, tag: str) -> str:
    child = elem.find(tag)
    return (child.text or "").strip() if child is not None else ""


@dataclass(slots=True)
class RawIbkrPosition:
    account_id: str
    symbol: str
    description: str
    asset_category: str
    listing_exchange: str
    isin: str
    conid: str
    currency: str
    quantity: float
    multiplier: float
    avg_cost: float
    eod_price: float
    position_value_native: float
    position_value_base: float
    cost_basis_base: float
    unrealized_pnl_base: float
    unrealized_pnl_pct: float
    fx_rate_to_base: float
    report_date: str | None
    cost_basis_available: bool = True


@dataclass(slots=True)
class RawIbkrTrade:
    trade_id: str
    account_id: str
    trade_date: str
    date_time: str
    symbol: str
    description: str
    asset_category: str
    listing_exchange: str
    isin: str
    side: str
    quantity: float
    trade_price: float
    proceeds: float
    commission: float
    currency: str
    realized_pnl_base: float
    fx_rate_to_base: float


@dataclass(slots=True)
class RawIbkrCashBalance:
    account_id: str
    currency: str
    ending_cash: float
    fx_rate_to_base: float
    base_value: float
    interest_ytd: float
    dividends_ytd: float


@dataclass(slots=True)
class RawIbkrCashFlow:
    transaction_id: str
    account_id: str
    date: str
    flow_type: str
    symbol: str | None
    listing_exchange: str
    isin: str
    description: str
    currency: str
    gross_amount: float
    withholding_tax: float
    net_amount_base: float
    fx_rate_to_base: float


@dataclass(slots=True)
class RawIbkrNavPoint:
    date: str
    total_base: float
    cash_base: float
    stock_base: float


@dataclass(slots=True)
class RawIbkrAccount:
    account_id: str
    account_alias: str = ""
    base_currency: str = "USD"
    report_date: str | None = None
    positions: list[RawIbkrPosition] = field(default_factory=list)
    trades: list[RawIbkrTrade] = field(default_factory=list)
    cash_balances: list[RawIbkrCashBalance] = field(default_factory=list)
    cash_flows: list[RawIbkrCashFlow] = field(default_factory=list)
    nav_history: list[RawIbkrNavPoint] = field(default_factory=list)


@dataclass(slots=True)
class IbkrParsedStatement:
    statement_from: str | None
    statement_to: str | None
    accounts: list[RawIbkrAccount]


def _parse_xml_root(raw_xml: bytes) -> ET.Element:
    if not raw_xml or not raw_xml.strip():
        raise IbkrXmlParseError("IBKR Flex XML payload is empty.")
    try:
        elem: ET.Element = SafeET.fromstring(raw_xml)
        return elem
    except DefusedXmlException as exc:
        raise IbkrXmlParseError("IBKR Flex XML contains disallowed entities or markup.") from exc
    except ET.ParseError as exc:
        raise IbkrXmlParseError(f"Invalid IBKR Flex XML format: {exc}") from exc


def _parse_flex_error_envelope(root: ET.Element) -> tuple[str, str] | None:
    if root.tag == "FlexStatementResponse":
        status = _child_text(root, "Status")
        if status.lower() != "success":
            return _child_text(root, "ErrorCode") or "UNKNOWN", _child_text(root, "ErrorMessage")
    return None


def _clean_currency(raw: str | None) -> str:
    text = (raw or "").strip().upper()
    if not text or text == "BASE_SUMMARY":
        return ""
    return text


def _infer_base_currency(stmt: ET.Element) -> str:
    acct_info = stmt.find("AccountInformation")
    if acct_info is not None:
        acct_ccy = _clean_currency(acct_info.attrib.get("currency"))
        if acct_ccy:
            return acct_ccy

    for el in stmt.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase"):
        eq_ccy = _clean_currency(el.attrib.get("currency"))
        if eq_ccy:
            return eq_ccy

    for el in stmt.findall("./ConversionRates/ConversionRate"):
        to_ccy = _clean_currency(el.attrib.get("toCurrency"))
        if to_ccy:
            return to_ccy

    one_counts: dict[str, int] = {}
    for path in (
        "./OpenPositions/OpenPosition",
        "./CashReport/CashReportCurrency",
        "./Trades/Trade",
        "./CashTransactions/CashTransaction",
    ):
        for el in stmt.findall(path):
            ccy = _clean_currency(el.attrib.get("currency"))
            if not ccy:
                continue
            fx = _safe_optional_float(el.attrib.get("fxRateToBase"))
            if fx is None or fx <= 0.0:
                continue
            if abs(fx - 1.0) <= 1e-9:
                one_counts[ccy] = one_counts.get(ccy, 0) + 1

    if len(one_counts) == 1:
        return next(iter(one_counts))
    if one_counts:
        # Prefer the currency most frequently paired with explicit fxRateToBase == 1.0.
        return max(one_counts.items(), key=lambda item: item[1])[0]

    return "USD"


def _build_fx_rate_map(stmt: ET.Element, base_currency: str) -> dict[str, float]:
    fx_map: dict[str, float] = {base_currency: 1.0}

    for el in stmt.findall("./ConversionRates/ConversionRate"):
        from_ccy = _clean_currency(el.attrib.get("fromCurrency"))
        to_ccy = _clean_currency(el.attrib.get("toCurrency"))
        rate = _safe_optional_float(el.attrib.get("rate"))
        if from_ccy and to_ccy == base_currency and rate is not None and rate > 0.0:
            fx_map[from_ccy] = rate

    for path in (
        "./OpenPositions/OpenPosition",
        "./Trades/Trade",
        "./CashTransactions/CashTransaction",
        "./CashReport/CashReportCurrency",
    ):
        for el in stmt.findall(path):
            ccy = _clean_currency(el.attrib.get("currency"))
            if not ccy or ccy == base_currency:
                continue
            fx = _safe_optional_float(el.attrib.get("fxRateToBase"))
            if fx is not None and fx > 0.0:
                fx_map[ccy] = fx

    return fx_map


def _position_group_key(el: ET.Element, base_currency: str) -> tuple[str, str, str]:
    conid = (el.attrib.get("conid") or "").strip()
    symbol = (el.attrib.get("symbol") or "").strip().upper()
    primary = conid or symbol
    ccy = _clean_currency(el.attrib.get("currency")) or base_currency
    exch = (el.attrib.get("listingExchange") or "").strip().upper()
    return (primary, ccy, exch)


def _extract_elem_cost_basis(
    el: ET.Element,
    *,
    qty: float,
    mult: float,
    pos_val_native: float,
) -> tuple[bool, float, float, float | None]:
    """Return (cost_basis_available, avg_cost, cost_money_native, fifo_unreal_native)."""
    denom = qty * mult
    cost_price_opt = _safe_optional_float(el.attrib.get("costBasisPrice"))
    open_price_opt = _safe_optional_float(el.attrib.get("openPrice"))
    cost_money_opt = _safe_optional_float(el.attrib.get("costBasisMoney"))
    fifo_unreal_opt = _safe_optional_float(el.attrib.get("fifoPnlUnrealized"))

    effective_price: float | None = None
    if cost_price_opt is not None and abs(cost_price_opt) > 1e-12:
        effective_price = cost_price_opt
    elif open_price_opt is not None and abs(open_price_opt) > 1e-12:
        effective_price = open_price_opt

    if cost_money_opt is not None and abs(cost_money_opt) > 1e-12:
        avg_cost = (
            effective_price
            if effective_price is not None
            else (cost_money_opt / denom if abs(denom) > 1e-12 else 0.0)
        )
        return True, avg_cost, cost_money_opt, fifo_unreal_opt

    if effective_price is not None:
        return True, effective_price, denom * effective_price, fifo_unreal_opt

    if fifo_unreal_opt is not None and abs(fifo_unreal_opt) > 1e-12:
        cost_money_native = pos_val_native - fifo_unreal_opt
        avg_cost = cost_money_native / denom if abs(denom) > 1e-12 else 0.0
        return True, avg_cost, cost_money_native, fifo_unreal_opt

    return False, 0.0, 0.0, None


def _aggregate_lot_cost_basis(
    lots: list[ET.Element],
    *,
    default_mult: float,
) -> tuple[bool, float, float, float | None]:
    """Aggregate cost basis across LOT elements for a single security."""
    total_denom = 0.0
    total_cost_money = 0.0
    has_any_cost = False
    all_have_fifo = True
    total_fifo = 0.0

    for lot in lots:
        l_qty = _safe_float(lot.attrib.get("position"))
        if l_qty == 0.0:
            continue
        l_mult = _safe_float(lot.attrib.get("multiplier"), default=default_mult) or default_mult
        l_mark_opt = _safe_optional_float(lot.attrib.get("markPrice"))
        l_val_opt = _safe_optional_float(lot.attrib.get("positionValue"))
        if l_val_opt is not None:
            l_val = l_val_opt
        else:
            l_val = l_qty * l_mult * (l_mark_opt if l_mark_opt is not None else 0.0)

        avail, _avg, cm, fifo = _extract_elem_cost_basis(
            lot, qty=l_qty, mult=l_mult, pos_val_native=l_val
        )
        if not avail:
            continue
        has_any_cost = True
        total_denom += l_qty * l_mult
        total_cost_money += cm
        if fifo is None or (abs(fifo) <= 1e-12 and abs(l_val - cm) > 1e-6):
            # Missing or placeholder-zero fifoPnlUnrealized: fall back to derived PnL.
            all_have_fifo = False
        else:
            total_fifo += fifo

    if not has_any_cost or abs(total_denom) <= 1e-12:
        return False, 0.0, 0.0, None
    avg_cost = total_cost_money / total_denom
    return True, avg_cost, total_cost_money, (total_fifo if all_have_fifo else None)


def _append_position(
    raw_acct: RawIbkrAccount,
    el: ET.Element,
    *,
    account_id: str,
    base_currency: str,
    stmt_to: str | None,
    qty: float,
    mult: float,
    fx: float,
    mark: float,
    pos_val_native: float,
    cost_basis_available: bool,
    avg_cost: float,
    cost_money_native: float,
    fifo_unreal_native: float | None,
) -> None:
    pos_val_base = pos_val_native * fx
    if not cost_basis_available:
        cost_basis_base = 0.0
        unreal_base = 0.0
        unreal_pct = 0.0
    else:
        cost_basis_base = cost_money_native * fx
        derived_unreal_base = pos_val_base - cost_basis_base
        if fifo_unreal_native is not None and (
            abs(fifo_unreal_native) > 1e-12 or abs(pos_val_native - cost_money_native) <= 1e-6
        ):
            unreal_base = fifo_unreal_native * fx
        else:
            unreal_base = derived_unreal_base
        unreal_pct = (
            (unreal_base / abs(cost_basis_base)) * 100.0 if abs(cost_basis_base) > 1e-9 else 0.0
        )
    rep_date = _normalize_ibkr_date(el.attrib.get("reportDate")) or stmt_to
    if rep_date and (raw_acct.report_date is None or rep_date > raw_acct.report_date):
        raw_acct.report_date = rep_date
    pos_ccy = _clean_currency(el.attrib.get("currency")) or base_currency
    raw_acct.positions.append(
        RawIbkrPosition(
            account_id=account_id,
            symbol=(el.attrib.get("symbol") or "").strip(),
            description=(el.attrib.get("description") or "").strip(),
            asset_category=(el.attrib.get("assetCategory") or "").strip().upper(),
            listing_exchange=(el.attrib.get("listingExchange") or "").strip().upper(),
            isin=(el.attrib.get("isin") or "").strip().upper(),
            conid=(el.attrib.get("conid") or "").strip(),
            currency=pos_ccy,
            quantity=qty,
            multiplier=mult,
            avg_cost=avg_cost,
            eod_price=mark,
            position_value_native=pos_val_native,
            position_value_base=pos_val_base,
            cost_basis_base=cost_basis_base,
            cost_basis_available=cost_basis_available,
            unrealized_pnl_base=unreal_base,
            unrealized_pnl_pct=unreal_pct,
            fx_rate_to_base=fx,
            report_date=rep_date,
        )
    )


def parse_flex_xml(raw_xml: bytes) -> IbkrParsedStatement:
    """Safely parse an IBKR Activity Flex XML payload into normalized raw account records."""
    root = _parse_xml_root(raw_xml)
    error = _parse_flex_error_envelope(root)
    if error is not None:
        raise _map_ibkr_error(error[0], error[1])

    if root.tag != "FlexQueryResponse":
        raise IbkrXmlParseError(
            "Expected <FlexQueryResponse> root element. "
            "Export an Activity Flex Query in XML format."
        )

    statements = root.findall(".//FlexStatement")
    if not statements:
        raise IbkrXmlParseError("No <FlexStatement> entries found in the provided Flex XML.")

    accounts: list[RawIbkrAccount] = []
    global_from: str | None = None
    global_to: str | None = None

    for stmt in statements:
        account_id = (stmt.attrib.get("accountId") or "").strip() or "UNKNOWN"
        stmt_from = _normalize_ibkr_date(stmt.attrib.get("fromDate"))
        stmt_to = _normalize_ibkr_date(stmt.attrib.get("toDate"))
        if stmt_from and (global_from is None or stmt_from < global_from):
            global_from = stmt_from
        if stmt_to and (global_to is None or stmt_to > global_to):
            global_to = stmt_to

        acct_info = stmt.find("AccountInformation")
        base_currency = _infer_base_currency(stmt)
        account_alias = ""
        if acct_info is not None:
            account_alias = (acct_info.attrib.get("acctAlias") or "").strip()
        fx_map = _build_fx_rate_map(stmt, base_currency)

        raw_acct = RawIbkrAccount(
            account_id=account_id,
            account_alias=account_alias,
            base_currency=base_currency,
            report_date=stmt_to,
        )

        # OpenPositions: filter to latest reportDate when multiple dates are present.
        all_pos_elems = stmt.findall("./OpenPositions/OpenPosition")
        pos_dates = [
            d
            for d in (_normalize_ibkr_date(el.attrib.get("reportDate")) for el in all_pos_elems)
            if d
        ]
        if pos_dates:
            latest_pos_date = max(pos_dates)
            pos_elems = [
                el
                for el in all_pos_elems
                if (_normalize_ibkr_date(el.attrib.get("reportDate")) or latest_pos_date)
                == latest_pos_date
            ]
        else:
            pos_elems = all_pos_elems

        has_summary_pos = any(
            (el.attrib.get("levelOfDetail") or "").strip().upper() == "SUMMARY" for el in pos_elems
        )
        lot_groups: dict[tuple[str, str, str], list[ET.Element]] = {}
        summary_elems: list[ET.Element] = []
        for el in pos_elems:
            lod = (el.attrib.get("levelOfDetail") or "").strip().upper()
            if lod == "LOT":
                lot_groups.setdefault(_position_group_key(el, base_currency), []).append(el)
            elif not has_summary_pos or not lod or lod == "SUMMARY":
                summary_elems.append(el)

        for el in summary_elems:
            symbol = (el.attrib.get("symbol") or "").strip()
            if not symbol:
                continue
            qty = _safe_float(el.attrib.get("position"))
            if qty == 0.0:
                continue
            mult = _safe_float(el.attrib.get("multiplier"), default=1.0) or 1.0
            pos_ccy = _clean_currency(el.attrib.get("currency")) or base_currency
            fx_opt = _safe_optional_float(el.attrib.get("fxRateToBase"))
            fx = fx_opt if (fx_opt is not None and fx_opt > 0.0) else fx_map.get(pos_ccy, 1.0)
            mark_opt = _safe_optional_float(el.attrib.get("markPrice"))
            pos_val_opt = _safe_optional_float(el.attrib.get("positionValue"))
            if pos_val_opt is not None:
                pos_val_native = pos_val_opt
                mark = (
                    mark_opt
                    if mark_opt is not None
                    else (pos_val_native / (qty * mult) if abs(qty * mult) > 1e-12 else 0.0)
                )
            else:
                mark = mark_opt if mark_opt is not None else 0.0
                pos_val_native = qty * mult * mark

            cb_avail, avg_cost, cost_money_native, fifo_unreal_native = _extract_elem_cost_basis(
                el, qty=qty, mult=mult, pos_val_native=pos_val_native
            )
            if not cb_avail:
                matching_lots = lot_groups.get(_position_group_key(el, base_currency))
                if matching_lots:
                    cb_avail, avg_cost, cost_money_native, fifo_unreal_native = (
                        _aggregate_lot_cost_basis(matching_lots, default_mult=mult)
                    )
            _append_position(
                raw_acct,
                el,
                account_id=account_id,
                base_currency=base_currency,
                stmt_to=stmt_to,
                qty=qty,
                mult=mult,
                fx=fx,
                mark=mark,
                pos_val_native=pos_val_native,
                cost_basis_available=cb_avail,
                avg_cost=avg_cost,
                cost_money_native=cost_money_native,
                fifo_unreal_native=fifo_unreal_native,
            )

        # If query only includes LOT rows (no SUMMARY), aggregate lots by security.
        if not has_summary_pos and not summary_elems and lot_groups:
            for lots in lot_groups.values():
                first = lots[0]
                symbol = (first.attrib.get("symbol") or "").strip()
                if not symbol:
                    continue
                mult = _safe_float(first.attrib.get("multiplier"), default=1.0) or 1.0
                pos_ccy = _clean_currency(first.attrib.get("currency")) or base_currency
                total_qty = 0.0
                total_val_native = 0.0
                mark_candidate: float | None = None
                fx_candidate: float | None = None
                for lot in lots:
                    l_qty = _safe_float(lot.attrib.get("position"))
                    if l_qty == 0.0:
                        continue
                    l_mult = _safe_float(lot.attrib.get("multiplier"), default=mult) or mult
                    l_mark = _safe_optional_float(lot.attrib.get("markPrice"))
                    l_val = _safe_optional_float(lot.attrib.get("positionValue"))
                    l_fx = _safe_optional_float(lot.attrib.get("fxRateToBase"))
                    if l_mark is not None and mark_candidate is None:
                        mark_candidate = l_mark
                    if l_fx is not None and l_fx > 0.0 and fx_candidate is None:
                        fx_candidate = l_fx
                    total_qty += l_qty
                    if l_val is not None:
                        total_val_native += l_val
                    elif l_mark is not None:
                        total_val_native += l_qty * l_mult * l_mark
                if total_qty == 0.0:
                    continue
                fx = fx_candidate if fx_candidate is not None else fx_map.get(pos_ccy, 1.0)
                mark = (
                    mark_candidate
                    if mark_candidate is not None
                    else (
                        total_val_native / (total_qty * mult)
                        if abs(total_qty * mult) > 1e-12
                        else 0.0
                    )
                )
                cb_avail, avg_cost, cost_money_native, fifo_unreal_native = (
                    _aggregate_lot_cost_basis(lots, default_mult=mult)
                )
                _append_position(
                    raw_acct,
                    first,
                    account_id=account_id,
                    base_currency=base_currency,
                    stmt_to=stmt_to,
                    qty=total_qty,
                    mult=mult,
                    fx=fx,
                    mark=mark,
                    pos_val_native=total_val_native,
                    cost_basis_available=cb_avail,
                    avg_cost=avg_cost,
                    cost_money_native=cost_money_native,
                    fifo_unreal_native=fifo_unreal_native,
                )

        # Trades: prefer EXECUTION rows if present to avoid double-counting ORDER/SYMBOL_SUMMARY.
        trade_elems = stmt.findall("./Trades/Trade")
        has_exec = any(
            (el.attrib.get("levelOfDetail") or "").strip().upper() == "EXECUTION"
            for el in trade_elems
        )
        for idx, el in enumerate(trade_elems):
            lod = (el.attrib.get("levelOfDetail") or "").strip().upper()
            if has_exec and lod and lod != "EXECUTION":
                continue
            if not has_exec and lod in {"SYMBOL_SUMMARY", "ASSET_SUMMARY", "SUBTOTAL", "TOTAL"}:
                continue
            symbol = (el.attrib.get("symbol") or "").strip()
            if not symbol:
                continue
            side_raw = (el.attrib.get("buySell") or "").strip().upper()
            side = (
                "BUY"
                if side_raw.startswith("BUY")
                else "SELL"
                if side_raw.startswith("SELL")
                else "OTHER"
            )
            fx = _safe_float(el.attrib.get("fxRateToBase"), default=1.0) or 1.0
            realized_native = _safe_float(el.attrib.get("fifoPnlRealized"))
            trade_date = _normalize_ibkr_date(el.attrib.get("tradeDate")) or stmt_to or ""
            date_time = _normalize_ibkr_datetime(el.attrib.get("dateTime")) or trade_date
            trade_id = (
                (el.attrib.get("tradeID") or "").strip()
                or (el.attrib.get("ibExecID") or "").strip()
                or f"{account_id}-{trade_date}-{idx}"
            )
            raw_acct.trades.append(
                RawIbkrTrade(
                    trade_id=trade_id,
                    account_id=account_id,
                    trade_date=trade_date,
                    date_time=date_time,
                    symbol=symbol,
                    description=(el.attrib.get("description") or "").strip(),
                    asset_category=(el.attrib.get("assetCategory") or "").strip().upper(),
                    listing_exchange=(el.attrib.get("listingExchange") or "").strip().upper(),
                    isin=(el.attrib.get("isin") or "").strip().upper(),
                    side=side,
                    quantity=abs(_safe_float(el.attrib.get("quantity"))),
                    trade_price=_safe_float(el.attrib.get("tradePrice")),
                    proceeds=_safe_float(el.attrib.get("proceeds")),
                    commission=_safe_float(el.attrib.get("ibCommission")),
                    currency=(el.attrib.get("currency") or base_currency).strip().upper(),
                    realized_pnl_base=realized_native * fx,
                    fx_rate_to_base=fx,
                )
            )
        raw_acct.trades.sort(key=lambda t: (t.date_time, t.trade_id), reverse=True)

        # CashReport: exclude BASE_SUMMARY from per-currency breakdown.
        for el in stmt.findall("./CashReport/CashReportCurrency"):
            currency = (el.attrib.get("currency") or "").strip().upper()
            if not currency or currency == "BASE_SUMMARY":
                continue
            ending_cash = _safe_float(el.attrib.get("endingCash"))
            fx_opt = _safe_optional_float(el.attrib.get("fxRateToBase"))
            fx = fx_opt if (fx_opt is not None and fx_opt > 0.0) else fx_map.get(currency, 1.0)
            base_val = (
                _safe_float(el.attrib.get("endingCashSec"))
                if currency == base_currency and el.attrib.get("endingCash") is None
                else ending_cash * fx
            )
            interest_ytd = _safe_float(el.attrib.get("brokerInterestYTD")) or _safe_float(
                el.attrib.get("brokerInterest")
            )
            dividends_ytd = _safe_float(el.attrib.get("dividendsYTD")) or _safe_float(
                el.attrib.get("dividends")
            )
            raw_acct.cash_balances.append(
                RawIbkrCashBalance(
                    account_id=account_id,
                    currency=currency,
                    ending_cash=ending_cash,
                    fx_rate_to_base=fx,
                    base_value=base_val,
                    interest_ytd=interest_ytd,
                    dividends_ytd=dividends_ytd,
                )
            )
        raw_acct.cash_balances.sort(key=lambda c: abs(c.base_value), reverse=True)

        # CashTransactions (dividends, withholding tax, deposits, withdrawals, interest).
        tx_elems = stmt.findall("./CashTransactions/CashTransaction")
        has_tx_detail = any(
            (el.attrib.get("levelOfDetail") or "").strip().upper() == "DETAIL" for el in tx_elems
        )
        for idx, el in enumerate(tx_elems):
            lod = (el.attrib.get("levelOfDetail") or "").strip().upper()
            if has_tx_detail and lod and lod != "DETAIL":
                continue
            if not has_tx_detail and lod == "SUMMARY":
                continue
            amount = _safe_float(el.attrib.get("amount"))
            currency = (el.attrib.get("currency") or base_currency).strip().upper()
            fx = _safe_float(el.attrib.get("fxRateToBase"), default=1.0) or 1.0
            tx_date = (
                _normalize_ibkr_date(el.attrib.get("reportDate"))
                or _normalize_ibkr_date(el.attrib.get("dateTime"))
                or stmt_to
                or ""
            )
            flow_type = (el.attrib.get("type") or "Other").strip()
            sym = (el.attrib.get("symbol") or "").strip() or None
            tx_id = (el.attrib.get("transactionID") or "").strip() or f"{account_id}-tx-{idx}"
            is_tax = "tax" in flow_type.lower()
            raw_acct.cash_flows.append(
                RawIbkrCashFlow(
                    transaction_id=tx_id,
                    account_id=account_id,
                    date=tx_date,
                    flow_type=flow_type,
                    symbol=sym,
                    listing_exchange=(el.attrib.get("listingExchange") or "").strip().upper(),
                    isin=(el.attrib.get("isin") or "").strip().upper(),
                    description=(el.attrib.get("description") or "").strip(),
                    currency=currency,
                    gross_amount=0.0 if is_tax else amount,
                    withholding_tax=amount if is_tax else 0.0,
                    net_amount_base=amount * fx,
                    fx_rate_to_base=fx,
                )
            )
        raw_acct.cash_flows.sort(key=lambda cf: (cf.date, cf.transaction_id), reverse=True)

        # EquitySummaryInBase (chronological NAV equity curve).
        nav_by_date: dict[str, RawIbkrNavPoint] = {}
        for el in stmt.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase"):
            nav_date = _normalize_ibkr_date(el.attrib.get("reportDate"))
            if not nav_date:
                continue
            total = _safe_float(el.attrib.get("total"))
            cash = _safe_float(el.attrib.get("cash"))
            stock = _safe_float(el.attrib.get("stock"))
            nav_by_date[nav_date] = RawIbkrNavPoint(
                date=nav_date,
                total_base=total,
                cash_base=cash,
                stock_base=stock,
            )
        raw_acct.nav_history = [nav_by_date[d] for d in sorted(nav_by_date)]
        if raw_acct.nav_history:
            last_nav_date = raw_acct.nav_history[-1].date
            if raw_acct.report_date is None or last_nav_date > raw_acct.report_date:
                raw_acct.report_date = last_nav_date

        accounts.append(raw_acct)

    return IbkrParsedStatement(
        statement_from=global_from,
        statement_to=global_to,
        accounts=accounts,
    )


def _build_flex_headers(*, close_connection: bool = False) -> dict[str, str]:
    headers = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Accept": "application/xml, text/xml, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if close_connection:
        headers["Connection"] = "close"
    return headers


def _classify_error_body(content: bytes) -> str:
    if not content or not content.strip():
        return "empty"
    sample = content[:512].lower()
    if b"access denied" in sample:
        return "html_access_denied"
    if b"<html" in sample:
        return "html"
    if b"<?xml" in sample or b"<flex" in sample:
        return "xml"
    return "other"


def _log_http_error(
    endpoint: str,
    response: httpx.Response,
    attempt: int,
    max_attempts: int,
) -> None:
    content_type = response.headers.get("content-type", "")[:80]
    server = response.headers.get("server", "")[:80]
    retry_after = response.headers.get("retry-after", "")[:40]
    body_kind = _classify_error_body(response.content)
    # Never log response.url, query parameters, Flex tokens, or raw response bodies.
    logger.warning(
        "IBKR Flex %s HTTP %d (attempt %d/%d) "
        "content_type=%r server=%r retry_after=%r body_kind=%s",
        endpoint,
        response.status_code,
        attempt,
        max_attempts,
        content_type,
        server,
        retry_after,
        body_kind,
    )


def _build_http_error(endpoint: str, status_code: int) -> IbkrFlexError:
    if status_code == 403:
        return IbkrFlexError(
            _HTTP_403_ERROR_MESSAGE,
            code="IBKR_UPSTREAM_UNAVAILABLE",
            status_code=502,
        )
    if endpoint == "SendRequest":
        message = f"IBKR Flex Web Service returned HTTP {status_code}."
    else:
        message = f"IBKR Flex GetStatement returned HTTP {status_code}."
    return IbkrFlexError(
        message,
        code="IBKR_UPSTREAM_UNAVAILABLE",
        status_code=502,
    )


class IbkrFlexClient:
    """Async client for IBKR Flex Web Service v3 (SendRequest -> GetStatement)."""

    def __init__(
        self,
        *,
        base_url: str,
        http_client: httpx.AsyncClient,
        timeout_seconds: float = 20.0,
        poll_max_attempts: int = 8,
        poll_base_delay_seconds: float = 2.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = http_client
        self._timeout = timeout_seconds
        self._poll_max_attempts = max(1, poll_max_attempts)
        self._poll_base_delay = max(0.05, poll_base_delay_seconds)

    async def fetch_statement_xml(self, *, token: str, query_id: str) -> bytes:
        """Request and retrieve an Activity Flex XML report from IBKR Flex Web Service v3."""
        reference_code = await self._send_request(token=token, query_id=query_id)
        return await self._poll_statement(token=token, reference_code=reference_code)

    async def _send_request(self, *, token: str, query_id: str) -> str:
        url = f"{self._base_url}/SendRequest"
        max_attempts = _HTTP_MAX_RETRIES + 1
        response: httpx.Response | None = None

        for attempt in range(max_attempts):
            if attempt > 0:
                delay = min(5.0, max(0.05, self._poll_base_delay) * attempt)
                await asyncio.sleep(delay)

            try:
                response = await self._client.get(
                    url,
                    params={"t": token, "q": query_id, "v": "3"},
                    headers=_build_flex_headers(close_connection=(attempt > 0)),
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                logger.warning("IBKR Flex SendRequest network error: %s", type(exc).__name__)
                raise IbkrFlexError(
                    "Could not reach IBKR Flex Web Service. Please try again shortly.",
                    code="IBKR_UPSTREAM_UNAVAILABLE",
                    status_code=502,
                ) from exc

            if response.status_code >= 400:
                _log_http_error("SendRequest", response, attempt + 1, max_attempts)
                if (
                    response.status_code in _HTTP_RETRYABLE_STATUS_CODES
                    and attempt < max_attempts - 1
                ):
                    continue
                raise _build_http_error("SendRequest", response.status_code)
            break

        assert response is not None
        root = _parse_xml_root(response.content)
        error = _parse_flex_error_envelope(root)
        if error is not None:
            raise _map_ibkr_error(error[0], error[1])

        ref_code = _child_text(root, "ReferenceCode")
        if not ref_code:
            raise IbkrFlexError(
                "IBKR Flex SendRequest succeeded without a ReferenceCode.",
                code="IBKR_FLEX_ERROR",
                status_code=502,
            )
        return ref_code

    async def _poll_statement(self, *, token: str, reference_code: str) -> bytes:
        # Per IBKR docs (Oct 2024+), always use ndcdyn /GetStatement and ignore legacy <Url>.
        url = f"{self._base_url}/GetStatement"
        last_error: IbkrFlexError | None = None
        http_error_retries = 0
        close_connection = False

        for attempt in range(self._poll_max_attempts):
            if attempt > 0:
                delay = min(10.0, self._poll_base_delay * (1.5 ** (attempt - 1)))
                await asyncio.sleep(delay)

            try:
                response = await self._client.get(
                    url,
                    params={"t": token, "q": reference_code, "v": "3"},
                    headers=_build_flex_headers(close_connection=close_connection),
                    timeout=self._timeout,
                )
            except httpx.HTTPError as exc:
                logger.warning("IBKR Flex GetStatement network error: %s", type(exc).__name__)
                raise IbkrFlexError(
                    "Could not retrieve statement from IBKR Flex Web Service.",
                    code="IBKR_UPSTREAM_UNAVAILABLE",
                    status_code=502,
                ) from exc

            if response.status_code >= 400:
                _log_http_error("GetStatement", response, attempt + 1, self._poll_max_attempts)
                mapped_http_error = _build_http_error("GetStatement", response.status_code)
                if (
                    response.status_code in _HTTP_RETRYABLE_STATUS_CODES
                    and http_error_retries < _HTTP_MAX_RETRIES
                    and attempt < self._poll_max_attempts - 1
                ):
                    http_error_retries += 1
                    close_connection = True
                    last_error = mapped_http_error
                    continue
                raise mapped_http_error

            close_connection = False
            http_error_retries = 0
            raw = response.content
            if b"<FlexQueryResponse" in raw:
                return raw

            try:
                root = _parse_xml_root(raw)
            except IbkrXmlParseError:
                return raw

            error = _parse_flex_error_envelope(root)
            if error is not None:
                err_code, err_msg = error
                mapped = _map_ibkr_error(err_code, err_msg)
                if (
                    err_code.strip() in _RETRYABLE_ERROR_CODES
                    and attempt < self._poll_max_attempts - 1
                ):
                    last_error = mapped
                    continue
                raise mapped
            return raw

        if last_error is not None:
            raise last_error
        raise IbkrFlexError(
            "Timed out waiting for IBKR statement generation.",
            code="IBKR_STATEMENT_TIMEOUT",
            status_code=504,
        )

from __future__ import annotations

import httpx
import pytest

from app.providers.ibkr_flex import (
    IbkrFlexClient,
    IbkrFlexError,
    IbkrXmlParseError,
    parse_flex_xml,
)

SAMPLE_FLEX_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Fractanomics" type="AF">
  <FlexStatements count="2">
    <FlexStatement accountId="U10924821" fromDate="20260101" toDate="20261229">
      <AccountInformation accountId="U10924821" acctAlias="Main" currency="EUR" />
      <OpenPositions>
        <OpenPosition symbol="NVDA" description="NVIDIA CORP" assetCategory="STK"
          listingExchange="NASDAQ" isin="US67066G1040" conid="4815747" currency="USD"
          position="10" multiplier="1" costBasisPrice="100.0" costBasisMoney="1000.0"
          markPrice="140.0" positionValue="1400.0" fifoPnlUnrealized="400.0"
          fxRateToBase="0.9" reportDate="20261229" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="NVDA" description="NVIDIA LOT DUP" assetCategory="STK"
          listingExchange="NASDAQ" currency="USD" position="10" multiplier="1"
          costBasisPrice="100.0" markPrice="140.0" positionValue="1400.0"
          fxRateToBase="0.9" levelOfDetail="LOT" />
        <OpenPosition symbol="SPX 270319C06000000" description="SPX CALL" assetCategory="OPT"
          listingExchange="CBOE" currency="USD" position="1" multiplier="100"
          costBasisPrice="10.0" costBasisMoney="1000.0" markPrice="15.0"
          positionValue="1500.0" fifoPnlUnrealized="500.0" fxRateToBase="0.9"
          reportDate="20261229" levelOfDetail="SUMMARY" />
      </OpenPositions>
      <Trades>
        <Trade tradeID="T1" tradeDate="20261220" dateTime="20261220;153000"
          symbol="NVDA" description="NVIDIA CORP" assetCategory="STK" listingExchange="NASDAQ"
          buySell="BUY" quantity="10" tradePrice="100.0" proceeds="-1000.0"
          ibCommission="-1.0" currency="USD" fifoPnlRealized="0.0" fxRateToBase="0.9"
          levelOfDetail="EXECUTION" />
        <Trade tradeID="T1-SUM" tradeDate="20261220" symbol="NVDA" assetCategory="STK"
          buySell="BUY" quantity="10" tradePrice="100.0" currency="USD"
          levelOfDetail="SYMBOL_SUMMARY" />
      </Trades>
      <CashReport>
        <CashReportCurrency currency="BASE_SUMMARY" endingCash="99999.0" fxRateToBase="1.0" />
        <CashReportCurrency currency="EUR" endingCash="5000.0" fxRateToBase="1.0"
          brokerInterestYTD="50.0" />
        <CashReportCurrency currency="USD" endingCash="2000.0" fxRateToBase="0.9"
          dividendsYTD="25.0" />
      </CashReport>
      <CashTransactions>
        <CashTransaction transactionID="TX1" reportDate="20261215" type="Dividends"
          symbol="NVDA" listingExchange="NASDAQ" description="NVDA DIV" currency="USD"
          amount="10.0" fxRateToBase="0.9" levelOfDetail="DETAIL" />
        <CashTransaction transactionID="TX2" reportDate="20261215" type="Withholding Tax"
          symbol="NVDA" listingExchange="NASDAQ" description="NVDA TAX" currency="USD"
          amount="-1.5" fxRateToBase="0.9" levelOfDetail="DETAIL" />
      </CashTransactions>
      <EquitySummaryInBase>
        <EquitySummaryByReportDateInBase reportDate="20261228" total="10000.0"
          cash="6800.0" stock="3200.0" />
        <EquitySummaryByReportDateInBase reportDate="20261229" total="10500.0"
          cash="6800.0" stock="3700.0" />
      </EquitySummaryInBase>
    </FlexStatement>
    <FlexStatement accountId="U99999999" fromDate="20260101" toDate="20261229">
      <AccountInformation accountId="U99999999" currency="USD" />
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""


def test_parse_flex_xml_dedupes_lots_and_excludes_base_summary() -> None:
    parsed = parse_flex_xml(SAMPLE_FLEX_XML)
    assert parsed.statement_from == "2026-01-01"
    assert parsed.statement_to == "2026-12-29"
    assert len(parsed.accounts) == 2

    acct = parsed.accounts[0]
    assert acct.account_id == "U10924821"
    assert acct.base_currency == "EUR"
    # LOT duplicate excluded; only 2 SUMMARY positions kept
    assert len(acct.positions) == 2
    assert {p.symbol for p in acct.positions} == {"NVDA", "SPX 270319C06000000"}
    # SYMBOL_SUMMARY trade excluded; only EXECUTION kept
    assert len(acct.trades) == 1
    assert acct.trades[0].trade_id == "T1"
    assert acct.trades[0].date_time == "2026-12-20 15:30:00"
    # BASE_SUMMARY cash excluded
    assert {c.currency for c in acct.cash_balances} == {"EUR", "USD"}
    assert len(acct.cash_flows) == 2
    assert [n.date for n in acct.nav_history] == ["2026-12-28", "2026-12-29"]

    # Second account missing optional sections parses cleanly
    assert parsed.accounts[1].account_id == "U99999999"
    assert parsed.accounts[1].positions == []


def test_parse_flex_xml_rejects_xxe_payload() -> None:
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<FlexQueryResponse>&xxe;</FlexQueryResponse>"
    )
    with pytest.raises(IbkrXmlParseError):
        parse_flex_xml(xxe)


async def test_flex_client_retries_1019_and_ignores_legacy_url() -> None:
    calls: list[str] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        calls.append(str(request.url))
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Success</Status>"
                    b"<ReferenceCode>REF123</ReferenceCode>"
                    b"<Url>https://gdcdyn.interactivebrokers.com/legacy</Url>"
                    b"</FlexStatementResponse>"
                ),
            )
        assert "ndcdyn.interactivebrokers.com" in str(request.url)
        poll_count += 1
        if poll_count == 1:
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Fail</Status>"
                    b"<ErrorCode>1019</ErrorCode>"
                    b"<ErrorMessage>Statement generation in progress</ErrorMessage>"
                    b"</FlexStatementResponse>"
                ),
            )
        return httpx.Response(200, content=SAMPLE_FLEX_XML)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
            poll_max_attempts=3,
            poll_base_delay_seconds=0.05,
        )
        xml = await flex.fetch_statement_xml(token="SECRET-TOKEN-9999", query_id="123456")

    assert b"<FlexQueryResponse" in xml
    assert len(calls) == 3
    assert all("gdcdyn" not in u for u in calls)


async def test_flex_client_maps_1012_without_leaking_token() -> None:
    secret_token = "SUPER-SECRET-TOKEN-4321"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=(
                b"<FlexStatementResponse><Status>Fail</Status>"
                b"<ErrorCode>1012</ErrorCode>"
                b"<ErrorMessage>Token has expired.</ErrorMessage>"
                b"</FlexStatementResponse>"
            ),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
        )
        with pytest.raises(IbkrFlexError) as exc_info:
            await flex.fetch_statement_xml(token=secret_token, query_id="123456")

    assert exc_info.value.code == "IBKR_TOKEN_INVALID"
    assert exc_info.value.status_code == 400
    assert secret_token not in exc_info.value.message


def test_parse_flex_xml_cost_basis_fallbacks_and_missing_cost_basis() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20260101" toDate="20261231">
      <OpenPositions>
        <OpenPosition symbol="OPENP" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="10" multiplier="1" costBasisPrice=""
          openPrice="125.0" markPrice="150.0" positionValue="1500.0"
          fifoPnlUnrealized="" fxRateToBase="0.95" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="CBMONEY" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="4" multiplier="1" costBasisMoney="440.0"
          markPrice="120.0" positionValue="480.0"
          fxRateToBase="0.95" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="FIFOPNL" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="5" multiplier="1" markPrice="200.0"
          positionValue="1000.0" fifoPnlUnrealized="250.0"
          fxRateToBase="0.95" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="NOCOST" assetCategory="STK" listingExchange="FWB2"
          currency="EUR" position="64.4445" multiplier="1" markPrice="68.75"
          positionValue="4430.56" fxRateToBase="1.0" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="NOMARK" assetCategory="STK" listingExchange="FWB2"
          currency="EUR" position="2" multiplier="1" positionValue="220.0"
          costBasisPrice="100.0" fxRateToBase="1.0" levelOfDetail="SUMMARY" />
      </OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    parsed = parse_flex_xml(xml)
    acct = parsed.accounts[0]
    # Inferred EUR base currency from explicit fxRateToBase="1.0"
    assert acct.base_currency == "EUR"
    by_sym = {p.symbol: p for p in acct.positions}

    openp = by_sym["OPENP"]
    assert openp.cost_basis_available is True
    assert openp.avg_cost == pytest.approx(125.0)
    assert openp.cost_basis_base == pytest.approx(1250.0 * 0.95)
    # Empty string fifoPnlUnrealized="" fell back to pos_val_base - cost_basis_base
    assert openp.unrealized_pnl_base == pytest.approx(250.0 * 0.95)
    assert openp.unrealized_pnl_pct == pytest.approx(20.0)

    cbm = by_sym["CBMONEY"]
    assert cbm.cost_basis_available is True
    assert cbm.avg_cost == pytest.approx(110.0)
    assert cbm.cost_basis_base == pytest.approx(440.0 * 0.95)
    assert cbm.unrealized_pnl_base == pytest.approx(40.0 * 0.95)

    fifo = by_sym["FIFOPNL"]
    assert fifo.cost_basis_available is True
    assert fifo.avg_cost == pytest.approx(150.0)
    assert fifo.cost_basis_base == pytest.approx(750.0 * 0.95)
    assert fifo.unrealized_pnl_base == pytest.approx(250.0 * 0.95)

    nocost = by_sym["NOCOST"]
    assert nocost.cost_basis_available is False
    assert nocost.avg_cost == 0.0
    assert nocost.cost_basis_base == 0.0
    # Never fabricate 100% fake profit equal to market value!
    assert nocost.unrealized_pnl_base == 0.0
    assert nocost.unrealized_pnl_pct == 0.0

    nomark = by_sym["NOMARK"]
    assert nomark.eod_price == pytest.approx(110.0)
    assert nomark.unrealized_pnl_base == pytest.approx(20.0)


def test_parse_flex_xml_lot_enrichment_lot_only_aggregation_and_latest_date() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20261201" toDate="20261231">
      <EquitySummaryInBase>
        <EquitySummaryByReportDateInBase reportDate="20261231" currency="EUR"
          total="10000.0" cash="1000.0" stock="9000.0" />
      </EquitySummaryInBase>
      <OpenPositions>
        <OpenPosition symbol="OLDROW" conid="111" currency="EUR" position="10"
          markPrice="50.0" costBasisPrice="40.0" reportDate="20261230" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="ENRICH" conid="222" currency="EUR" position="10"
          markPrice="120.0" positionValue="1200.0" reportDate="20261231" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="ENRICH" conid="222" currency="EUR" position="4"
          markPrice="120.0" openPrice="90.0" reportDate="20261231" levelOfDetail="LOT" />
        <OpenPosition symbol="ENRICH" conid="222" currency="EUR" position="6"
          markPrice="120.0" openPrice="100.0" reportDate="20261231" levelOfDetail="LOT" />
      </OpenPositions>
      <CashReport>
        <CashReportCurrency currency="USD" endingCash="1000.0" />
      </CashReport>
      <ConversionRates>
        <ConversionRate fromCurrency="USD" toCurrency="EUR" rate="0.94" />
      </ConversionRates>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    parsed = parse_flex_xml(xml)
    acct = parsed.accounts[0]
    assert acct.base_currency == "EUR"
    # OLDROW from 20261230 excluded; only latest date 20261231 kept
    assert [p.symbol for p in acct.positions] == ["ENRICH"]
    enrich = acct.positions[0]
    assert enrich.cost_basis_available is True
    assert enrich.avg_cost == pytest.approx(96.0)
    assert enrich.cost_basis_base == pytest.approx(960.0)
    assert enrich.unrealized_pnl_base == pytest.approx(240.0)
    # CashReportCurrency missing fxRateToBase picked up ConversionRate
    assert acct.cash_balances[0].fx_rate_to_base == pytest.approx(0.94)
    assert acct.cash_balances[0].base_value == pytest.approx(940.0)


def test_parse_flex_xml_lot_only_aggregates_single_position() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20261201" toDate="20261231">
      <AccountInformation accountId="U1234567" currency="USD" />
      <OpenPositions>
        <OpenPosition symbol="AAPL" conid="265598" currency="USD" position="2"
          markPrice="200.0" positionValue="400.0" openPrice="150.0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="LOT" />
        <OpenPosition symbol="AAPL" conid="265598" currency="USD" position="3"
          markPrice="200.0" openPrice="180.0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="LOT" />
      </OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    parsed = parse_flex_xml(xml)
    acct = parsed.accounts[0]
    assert len(acct.positions) == 1
    p = acct.positions[0]
    assert p.quantity == pytest.approx(5.0)
    assert p.cost_basis_available is True
    assert p.cost_basis_base == pytest.approx(840.0)
    assert p.avg_cost == pytest.approx(168.0)
    assert p.unrealized_pnl_base == pytest.approx(160.0)


def test_parse_flex_xml_ignores_zero_placeholder_fifo_pnl() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20261201" toDate="20261231">
      <AccountInformation accountId="U1234567" currency="EUR" />
      <OpenPositions>
        <OpenPosition symbol="ZEROPLACE" conid="101" assetCategory="STK" listingExchange="FWB2"
          currency="EUR" position="64.4445" multiplier="1"
          costBasisPrice="0" openPrice="0" costBasisMoney="0"
          markPrice="65.14" positionValue="4197.91" fifoPnlUnrealized="0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="LOTFALLBK" conid="202" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="10" multiplier="1"
          markPrice="120.0" positionValue="1200.0" fifoPnlUnrealized="0"
          fxRateToBase="0.95" reportDate="20261231" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="LOTFALLBK" conid="202" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="4" multiplier="1"
          costBasisPrice="90.0" markPrice="120.0" fifoPnlUnrealized="0"
          fxRateToBase="0.95" reportDate="20261231" levelOfDetail="LOT" />
        <OpenPosition symbol="LOTFALLBK" conid="202" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="6" multiplier="1"
          costBasisPrice="100.0" markPrice="120.0" fifoPnlUnrealized="0"
          fxRateToBase="0.95" reportDate="20261231" levelOfDetail="LOT" />
        <OpenPosition symbol="VALIDCOST" conid="303" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="2" multiplier="1"
          costBasisPrice="150.0" markPrice="200.0" positionValue="400.0" fifoPnlUnrealized="0"
          fxRateToBase="0.95" reportDate="20261231" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="BREAKEVEN" conid="404" assetCategory="STK" listingExchange="NYSE"
          currency="EUR" position="5" multiplier="1"
          costBasisPrice="100.0" markPrice="100.0" positionValue="500.0" fifoPnlUnrealized="0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="SUMMARY" />
      </OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    parsed = parse_flex_xml(xml)
    acct = parsed.accounts[0]
    by_sym = {p.symbol: p for p in acct.positions}

    zero_place = by_sym["ZEROPLACE"]
    assert zero_place.cost_basis_available is False
    assert zero_place.avg_cost == 0.0
    assert zero_place.cost_basis_base == 0.0
    assert zero_place.unrealized_pnl_base == 0.0
    assert zero_place.unrealized_pnl_pct == 0.0

    lot_fb = by_sym["LOTFALLBK"]
    assert lot_fb.cost_basis_available is True
    assert lot_fb.avg_cost == pytest.approx(96.0)
    assert lot_fb.cost_basis_base == pytest.approx(960.0 * 0.95)
    assert lot_fb.unrealized_pnl_base == pytest.approx(240.0 * 0.95)
    assert lot_fb.unrealized_pnl_pct == pytest.approx(25.0)

    valid = by_sym["VALIDCOST"]
    assert valid.cost_basis_available is True
    assert valid.avg_cost == pytest.approx(150.0)
    assert valid.cost_basis_base == pytest.approx(300.0 * 0.95)
    assert valid.unrealized_pnl_base == pytest.approx(100.0 * 0.95)
    assert valid.unrealized_pnl_pct == pytest.approx((100.0 / 300.0) * 100.0)

    even = by_sym["BREAKEVEN"]
    assert even.cost_basis_available is True
    assert even.avg_cost == pytest.approx(100.0)
    assert even.cost_basis_base == pytest.approx(500.0)
    assert even.unrealized_pnl_base == pytest.approx(0.0)
    assert even.unrealized_pnl_pct == pytest.approx(0.0)


def test_parse_flex_xml_lot_mixed_placeholder_fifo_uses_derived_pnl() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20261201" toDate="20261231">
      <AccountInformation accountId="U1234567" currency="USD" />
      <OpenPositions>
        <OpenPosition symbol="MIXED" conid="505" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="10" multiplier="1"
          markPrice="120.0" positionValue="1200.0" fifoPnlUnrealized="0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="MIXED" conid="505" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="4" multiplier="1"
          costBasisPrice="90.0" markPrice="120.0" positionValue="480.0"
          fifoPnlUnrealized="120.0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="LOT" />
        <OpenPosition symbol="MIXED" conid="505" assetCategory="STK" listingExchange="NYSE"
          currency="USD" position="6" multiplier="1"
          costBasisPrice="100.0" markPrice="120.0" positionValue="720.0"
          fifoPnlUnrealized="0"
          fxRateToBase="1.0" reportDate="20261231" levelOfDetail="LOT" />
      </OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    parsed = parse_flex_xml(xml)
    p = parsed.accounts[0].positions[0]
    assert p.cost_basis_available is True
    assert p.cost_basis_base == pytest.approx(960.0)
    # Derived (1200 - 960), not the understated 120 + 0 placeholder sum.
    assert p.unrealized_pnl_base == pytest.approx(240.0)
    assert p.unrealized_pnl_pct == pytest.approx(25.0)


async def test_flex_client_retries_transient_403_with_close_connection() -> None:
    seen_headers: list[dict[str, str]] = []
    send_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal send_attempts
        if request.url.path.endswith("/SendRequest"):
            send_attempts += 1
            seen_headers.append(dict(request.headers))
            if send_attempts == 1:
                return httpx.Response(
                    403,
                    headers={"content-type": "text/html", "server": "AkamaiGHost"},
                    content=b"<html><body>Access Denied</body></html>",
                )
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Success</Status>"
                    b"<ReferenceCode>REF-403-OK</ReferenceCode>"
                    b"</FlexStatementResponse>"
                ),
            )
        return httpx.Response(200, content=SAMPLE_FLEX_XML)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
            poll_max_attempts=3,
            poll_base_delay_seconds=0.05,
        )
        xml = await flex.fetch_statement_xml(token="SECRET-TOKEN-RETRY", query_id="123456")

    assert b"<FlexQueryResponse" in xml
    assert send_attempts == 2
    assert seen_headers[0]["user-agent"] == "Java/17.0.10"
    assert "application/xml" in seen_headers[0]["accept"]
    assert seen_headers[0]["connection"] == "keep-alive"
    assert seen_headers[1]["connection"] == "close"


async def test_flex_client_persistent_403_logs_safely_without_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "DO-NOT-LOG-TOKEN-778899"
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            403,
            headers={"content-type": "text/html; charset=utf-8", "server": "AkamaiGHost"},
            content=f"<html><title>Access Denied</title>token={secret_token}</html>".encode(),
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
            poll_max_attempts=3,
            poll_base_delay_seconds=0.05,
        )
        with caplog.at_level("WARNING", logger="app.providers.ibkr_flex"):
            with pytest.raises(IbkrFlexError) as exc_info:
                await flex.fetch_statement_xml(token=secret_token, query_id="123456")

    assert attempts == 3
    assert exc_info.value.code == "IBKR_UPSTREAM_UNAVAILABLE"
    assert exc_info.value.status_code == 502
    assert "HTTP 403" in exc_info.value.message
    assert "Valid For IP Address" in exc_info.value.message
    assert secret_token not in exc_info.value.message

    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "SendRequest HTTP 403" in log_text
    assert "html_access_denied" in log_text
    assert "AkamaiGHost" in log_text
    assert secret_token not in log_text


async def test_flex_client_get_statement_retries_503_and_succeeds() -> None:
    poll_headers: list[dict[str, str]] = []
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Success</Status>"
                    b"<ReferenceCode>REF-503</ReferenceCode>"
                    b"</FlexStatementResponse>"
                ),
            )
        poll_count += 1
        poll_headers.append(dict(request.headers))
        if poll_count == 1:
            return httpx.Response(503, headers={"retry-after": "2"}, content=b"")
        return httpx.Response(200, content=SAMPLE_FLEX_XML)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
            poll_max_attempts=4,
            poll_base_delay_seconds=0.05,
        )
        xml = await flex.fetch_statement_xml(token="TOKEN-503", query_id="123456")

    assert b"<FlexQueryResponse" in xml
    assert poll_count == 2
    assert poll_headers[1]["connection"] == "close"


async def test_flex_client_get_statement_caps_persistent_403_retries() -> None:
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Success</Status>"
                    b"<ReferenceCode>REF-403-CAP</ReferenceCode>"
                    b"</FlexStatementResponse>"
                ),
            )
        poll_count += 1
        return httpx.Response(403, content=b"<html>Access Denied</html>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        flex = IbkrFlexClient(
            base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
            http_client=client,
            poll_max_attempts=6,
            poll_base_delay_seconds=0.05,
        )
        with pytest.raises(IbkrFlexError) as exc_info:
            await flex.fetch_statement_xml(token="TOKEN-CAP", query_id="123456")

    assert poll_count == 3
    assert exc_info.value.code == "IBKR_UPSTREAM_UNAVAILABLE"
    assert "HTTP 403" in exc_info.value.message

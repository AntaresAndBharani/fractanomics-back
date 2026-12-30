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

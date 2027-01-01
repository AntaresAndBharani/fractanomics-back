from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from app.providers.ibkr_flex import IbkrFlexClient, IbkrParsedStatement
from app.providers.yahoo import YahooFinanceProvider, YahooSearchHit
from app.services import ibkr_service as ibkr_service_module
from app.services.ibkr_service import IbkrService
from app.storage.ibkr_store import IbkrCrypto, LocalFileIbkrStore


class _CountingYahoo:
    def __init__(self) -> None:
        self.calls = 0

    async def search_instruments(self, query: str, *, limit: int = 15) -> list[YahooSearchHit]:
        self.calls += 1
        return []


def _flex_xml_with_unique_symbols(count: int) -> bytes:
    rows = "".join(
        f'<OpenPosition symbol="ZZQ{i:05d}" assetCategory="STK" listingExchange="NASDAQ" '
        f'position="1" markPrice="1" currency="USD" levelOfDetail="SUMMARY"/>'
        for i in range(count)
    )
    return (
        '<FlexQueryResponse><FlexStatements count="1">'
        '<FlexStatement accountId="U1" fromDate="20260101" toDate="20260102">'
        f"<OpenPositions>{rows}</OpenPositions>"
        "</FlexStatement></FlexStatements></FlexQueryResponse>"
    ).encode()


async def test_xml_import_caps_remote_symbol_lookups(tmp_path: Path) -> None:
    yahoo = _CountingYahoo()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    service = IbkrService(
        store=LocalFileIbkrStore(tmp_path, prefix="test"),
        crypto=IbkrCrypto(""),
        flex_client=IbkrFlexClient(base_url="https://example.invalid", http_client=http_client),
        yahoo_provider=cast(YahooFinanceProvider, cast(Any, yahoo)),
    )
    cap = ibkr_service_module._MAX_REMOTE_SYMBOL_LOOKUPS
    unique_symbols = cap * 3

    result = await service.import_xml("user-1", _flex_xml_with_unique_symbols(unique_symbols))

    # Each unresolved symbol issues at most one Yahoo search here (no ISIN); the total must be
    # bounded by the cap rather than scaling with attacker-controlled XML size.
    assert 0 < yahoo.calls <= cap
    assert len(result.snapshot.accounts[0].positions) == unique_symbols
    assert all(not p.mapped for p in result.snapshot.accounts[0].positions)
    await http_client.aclose()


async def test_xml_import_parses_off_event_loop_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    parse_threads: list[int] = []
    real_parse = ibkr_service_module.parse_flex_xml

    def _recording_parse(raw_xml: bytes) -> IbkrParsedStatement:
        parse_threads.append(threading.get_ident())
        return real_parse(raw_xml)

    monkeypatch.setattr(ibkr_service_module, "parse_flex_xml", _recording_parse)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    service = IbkrService(
        store=LocalFileIbkrStore(tmp_path, prefix="test"),
        crypto=IbkrCrypto(""),
        flex_client=IbkrFlexClient(base_url="https://example.invalid", http_client=http_client),
        yahoo_provider=None,
    )

    result = await service.import_xml("user-1", _flex_xml_with_unique_symbols(3))

    # Large untrusted uploads must not be parsed on the event loop (blocks all other requests).
    assert parse_threads and all(tid != loop_thread for tid in parse_threads)
    assert len(result.snapshot.accounts[0].positions) == 3
    await http_client.aclose()

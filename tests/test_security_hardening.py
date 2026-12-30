"""Regression tests for automated security audit fixes (DoS bounds, error disclosure, CI)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

import app.services.market_service as market_service_module
from app.cache import TtlStaleCache
from app.config import Settings
from app.main import create_app
from app.models import DailyHistorySnapshot, PortfolioDocument
from app.providers.yahoo import YahooFinanceProvider
from app.services.market_service import MarketService, UpstreamUnavailableError
from app.storage import CandleStoreError, PortfolioStoreError, StoredPortfolio
from tests.auth_helpers import authenticate_test_app

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

VALID_KEY = "fk_test_9xP4mQ2vR8nK7wB1zL6cT3yH5dJ0sA4e"
INTERNAL_DETAIL = "/srv/internal/secret-bucket-path/portfolios/deadbeef.json"


def _null_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})))


# ---------------------------------------------------------------------------
# SEC-001: GET /api/v1/markets?symbols= upstream fan-out is capped and bounded
# ---------------------------------------------------------------------------


async def test_markets_summary_caps_symbols_and_bounds_dynamic_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market_service_module, "MAX_MARKET_SUMMARY_SYMBOLS", 20)
    concurrency_limit = 3
    in_flight = 0
    max_in_flight = 0
    requested_symbols: set[str] = set()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        if "/v8/finance/chart/" in request.url.path:
            requested_symbols.add(request.url.path.rsplit("/", 1)[-1])
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.002)
        finally:
            in_flight -= 1
        return httpx.Response(404, json={"chart": {"result": None, "error": "not found"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = MarketService(
            providers={"yahoo": YahooFinanceProvider(client=client)},
            quote_concurrency=concurrency_limit,
        )
        # 60 unique non-curated symbols (none end in USD, so Binance is never consulted).
        symbols = [f"ZQX{idx:03d}" for idx in range(60)]
        with pytest.raises(UpstreamUnavailableError):
            await service.get_markets_summary(symbols=symbols)

    assert 0 < len(requested_symbols) <= 20
    assert requested_symbols <= set(symbols[:20])
    assert max_in_flight <= concurrency_limit


# ---------------------------------------------------------------------------
# SEC-002: TtlStaleCache must not leak per-key locks for always-failing keys
# ---------------------------------------------------------------------------


async def test_cache_prunes_idle_locks_after_repeated_failures() -> None:
    cache = TtlStaleCache[str](stale_max_age_seconds=60, max_entries=4)

    async def failing_loader() -> str:
        raise RuntimeError("upstream failure")

    for idx in range(200):
        with pytest.raises(RuntimeError):
            await cache.get_or_load(f"bad:{idx}", ttl_seconds=30, loader=failing_loader)

    assert len(cache._locks) <= 4 * 2 + 1


# ---------------------------------------------------------------------------
# SEC-003: storage failures must not echo internal details to HTTP clients
# ---------------------------------------------------------------------------


class _FailingPortfolioStore:
    async def load(self, key_hash: str) -> StoredPortfolio | None:
        _ = key_hash
        raise PortfolioStoreError(f"Failed reading local portfolio '{INTERNAL_DETAIL}': EIO")

    async def save(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        _ = (key_hash, document, expected_version)
        raise PortfolioStoreError(f"GCS returned HTTP 404 loading portfolio: {INTERNAL_DETAIL}")


async def test_portfolio_storage_errors_do_not_leak_internal_details() -> None:
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_null_client(),
            portfolio_store=_FailingPortfolioStore(),
        )
    )
    payload = {"schema_version": 1, "updated_at": "2026-12-16T10:00:00Z", "intervals": []}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res_get = await client.get("/api/v1/portfolio", headers={"X-Portfolio-Key": VALID_KEY})
        res_put = await client.put(
            "/api/v1/portfolio",
            json=payload,
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
        )

    for res in (res_get, res_put):
        assert res.status_code == 503
        assert res.json()["detail"]["code"] == "PORTFOLIO_STORAGE_UNAVAILABLE"
        assert INTERNAL_DETAIL not in res.text
        assert "secret-bucket" not in res.text


class _FailingCandleStore:
    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        raise CandleStoreError(
            f"GCS returned HTTP 404 loading '{symbol}' snapshot: bucket {INTERNAL_DETAIL}"
        )

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        _ = snapshot
        raise CandleStoreError(f"write failed: {INTERNAL_DETAIL}")


async def test_candle_storage_errors_do_not_leak_internal_details() -> None:
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_null_client(),
            candle_store=_FailingCandleStore(),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets/US500/candles?interval=1D")

    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "UPSTREAM_UNAVAILABLE"
    assert INTERNAL_DETAIL not in res.text
    assert "secret-bucket" not in res.text


# ---------------------------------------------------------------------------
# SEC-004: workflow_dispatch inputs must never be interpolated into shell scripts
# ---------------------------------------------------------------------------

_SHELL_INPUT_INTERPOLATION = re.compile(
    r"""=\s*["']?\$\{\{\s*(?:inputs|github\.event\.inputs)\.""",
)


def test_workflows_do_not_interpolate_dispatch_inputs_into_shell() -> None:
    offenders: list[str] = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _SHELL_INPUT_INTERPOLATION.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == []


_UNTRUSTED_EXPRESSION = re.compile(r"\$\{\{\s*(?:inputs|github\.event)\.")
_RUN_KEY = re.compile(r"^(\s*)(?:-\s+)?run:\s*(.*)$")


def _run_block_lines(text: str) -> list[tuple[int, str]]:
    """Return (lineno, line) pairs that belong to `run:` shell scripts in a workflow file."""
    lines = text.splitlines()
    out: list[tuple[int, str]] = []
    idx = 0
    while idx < len(lines):
        match = _RUN_KEY.match(lines[idx])
        if match is None:
            idx += 1
            continue
        key_indent = len(match.group(1))
        inline = match.group(2).strip()
        if inline and not inline.startswith(("|", ">")):
            out.append((idx + 1, lines[idx]))
            idx += 1
            continue
        idx += 1
        while idx < len(lines):
            line = lines[idx]
            if line.strip() and (len(line) - len(line.lstrip())) <= key_indent:
                break
            out.append((idx + 1, line))
            idx += 1
    return out


def test_run_block_scanner_detects_event_interpolation() -> None:
    sample = (
        "    steps:\n"
        "      - name: bad\n"
        "        env:\n"
        "          OK: ${{ github.event.pull_request.number }}\n"
        "        run: |\n"
        '          PR="${{ github.event.pull_request.number }}"\n'
        "      - run: echo ${{ inputs.x }}\n"
    )
    hits = [
        lineno for lineno, line in _run_block_lines(sample) if _UNTRUSTED_EXPRESSION.search(line)
    ]
    assert hits == [6, 7]


def test_workflows_never_interpolate_event_or_inputs_in_run_blocks() -> None:
    offenders: list[str] = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for lineno, line in _run_block_lines(path.read_text(encoding="utf-8")):
            if _UNTRUSTED_EXPRESSION.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == []


def test_promote_prod_passes_image_digest_via_env_and_validates_strictly() -> None:
    text = (WORKFLOWS_DIR / "promote-prod.yml").read_text(encoding="utf-8")
    assert "RAW_INPUT: ${{ inputs.image_digest }}" in text
    assert 'RAW_INPUT="${{ inputs.image_digest }}"' not in text
    assert "^sha256:[0-9a-f]{64}$" in text

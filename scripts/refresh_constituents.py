#!/usr/bin/env python3
"""Refresh and optionally live-verify static index constituent registries.

Usage:
    python scripts/refresh_constituents.py --verify-yahoo
    python scripts/refresh_constituents.py --index IBEX35 --verify-yahoo
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import math
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.instruments import validate_dynamic_symbol  # noqa: E402
from app.providers.yahoo import _normalize_yahoo_currency  # noqa: E402

OUT_DIR = REPO_ROOT / "app" / "data" / "constituents"
WIKI_UA = "FractanomicsConstituents/1.0 (https://github.com/AntaresAndBharani/fractanomics-back)"
YAHOO_UA = "Mozilla/5.0"
YAHOO_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
YAHOO_COOKIE_URL = "https://fc.yahoo.com"
YAHOO_BASE_URLS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
QUOTE_BATCH_SIZE = 50

YFIUA_URLS: dict[str, str] = {
    "US500": "https://yfiua.github.io/index-constituents/constituents-sp500.json",
    "US100": "https://yfiua.github.io/index-constituents/constituents-nasdaq100.json",
    "US30": "https://yfiua.github.io/index-constituents/constituents-dowjones.json",
    "DAX40": "https://yfiua.github.io/index-constituents/constituents-dax.json",
    "FTSE100": "https://yfiua.github.io/index-constituents/constituents-ftse100.json",
    "HSI": "https://yfiua.github.io/index-constituents/constituents-hsi.json",
    "CSI300": "https://yfiua.github.io/index-constituents/constituents-csi300.json",
}


@dataclass(frozen=True, slots=True)
class IndexMeta:
    index: str
    name: str
    country: str
    region: str
    currency: str


INDEX_META: dict[str, IndexMeta] = {
    "US500": IndexMeta("US500", "S&P 500 Index", "United States", "North America", "USD"),
    "US100": IndexMeta("US100", "Nasdaq 100 Index", "United States", "North America", "USD"),
    "US30": IndexMeta(
        "US30", "Dow Jones Industrial Average", "United States", "North America", "USD"
    ),
    "IBEX35": IndexMeta("IBEX35", "IBEX 35 Index (Spain)", "Spain", "Europe", "EUR"),
    "DAX40": IndexMeta("DAX40", "DAX 40 Performance Index", "Germany", "Europe", "EUR"),
    "FTSE100": IndexMeta("FTSE100", "FTSE 100 Index (UK)", "United Kingdom", "Europe", "GBP"),
    "HSI": IndexMeta("HSI", "Hang Seng Index (Hong Kong)", "China / Hong Kong", "Asia", "HKD"),
    "HSCEI": IndexMeta(
        "HSCEI", "Hang Seng China Enterprises Index", "China / Hong Kong", "Asia", "HKD"
    ),
    "HSTECH": IndexMeta("HSTECH", "Hang Seng TECH Index", "China / Hong Kong", "Asia", "HKD"),
    "CSI300": IndexMeta("CSI300", "CSI 300 Index (China)", "China / Hong Kong", "Asia", "CNY"),
    "NIKKEI225": IndexMeta("NIKKEI225", "Nikkei 225 Index (Japan)", "Japan", "Asia", "JPY"),
    "ASX200": IndexMeta("ASX200", "S&P/ASX 200 Index (Australia)", "Australia", "Oceania", "AUD"),
}


def _strip_tags(raw: str) -> str:
    cleaned = re.sub(r"<sup[^>]*>.*?</sup>", "", raw, flags=re.S | re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_tables(page_html: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    for t_match in re.finditer(
        r'<table[^>]*class="[^"]*wikitable[^"]*"[^>]*>(.*?)</table>',
        page_html,
        re.S | re.I,
    ):
        rows: list[list[str]] = []
        for r_match in re.finditer(r"<tr[^>]*>(.*?)</tr>", t_match.group(1), re.S | re.I):
            cells = [
                _strip_tags(c_match.group(1))
                for c_match in re.finditer(
                    r"<t[hd][^>]*>(.*?)</t[hd]>", r_match.group(1), re.S | re.I
                )
            ]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def _normalize_ticker(raw_sym: str, index_symbol: str) -> str:
    sym = raw_sym.strip().upper()
    if index_symbol in {"US500", "US100", "US30"}:
        return sym.replace(".", "-")
    if index_symbol == "FTSE100":
        base = sym[:-2] if sym.endswith(".L") else sym
        base = base.rstrip("/.").replace("/", "-").replace(".", "-")
        return f"{base}.L"
    if index_symbol == "IBEX35":
        base = sym[:-3] if sym.endswith(".MC") else sym
        return f"{base}.MC"
    if index_symbol == "DAX40":
        base = sym[:-3] if sym.endswith(".DE") else sym
        return f"{base}.DE"
    if index_symbol in {"HSI", "HSCEI", "HSTECH"}:
        base = sym[:-3] if sym.endswith(".HK") else sym
        base = re.sub(r"^SEHK:\s*", "", base)
        if base.isdigit():
            return f"{int(base):04d}.HK"
        return f"{base}.HK"
    if index_symbol == "CSI300":
        return sym
    if index_symbol == "NIKKEI225":
        base = sym[:-2] if sym.endswith(".T") else sym
        return f"{base}.T"
    if index_symbol == "ASX200":
        base = sym[:-3] if sym.endswith(".AX") else sym
        base = re.sub(r"^ASX:\s*", "", base)
        return f"{base}.AX"
    return sym


async def _fetch_yfiua(client: httpx.AsyncClient, index_symbol: str) -> list[dict[str, str]]:
    resp = await client.get(YFIUA_URLS[index_symbol], headers={"User-Agent": WIKI_UA})
    resp.raise_for_status()
    payload: Any = resp.json()
    out: list[dict[str, str]] = []
    for row in payload:
        sym = _normalize_ticker(str(row["Symbol"]), index_symbol)
        name = str(row.get("Name") or sym).strip()
        out.append({"symbol": sym, "name": name, "currency": INDEX_META[index_symbol].currency})
    return out


async def _fetch_ibex35(client: httpx.AsyncClient) -> list[dict[str, str]]:
    resp = await client.get(
        "https://en.wikipedia.org/wiki/IBEX_35",
        headers={"User-Agent": WIKI_UA},
    )
    resp.raise_for_status()
    for table in _extract_tables(resp.text):
        header = [h.lower() for h in table[0]]
        if len(table) >= 34 and any("ticker" in h for h in header):
            t_idx = next(i for i, h in enumerate(header) if "ticker" in h)
            n_idx = next(
                (i for i, h in enumerate(header) if "company" in h or "name" in h),
                1 if t_idx == 0 else 0,
            )
            out: list[dict[str, str]] = []
            for row in table[1:]:
                if len(row) <= max(t_idx, n_idx):
                    continue
                raw_sym = row[t_idx].strip()
                if not raw_sym:
                    continue
                out.append(
                    {
                        "symbol": _normalize_ticker(raw_sym, "IBEX35"),
                        "name": row[n_idx].strip() or raw_sym,
                        "currency": "EUR",
                    }
                )
            if len(out) >= 30:
                return out
    raise RuntimeError("Could not parse IBEX 35 constituent table from Wikipedia")


async def _fetch_hscei(client: httpx.AsyncClient) -> list[dict[str, str]]:
    resp = await client.get(
        "https://en.wikipedia.org/wiki/Hang_Seng_China_Enterprises_Index",
        headers={"User-Agent": WIKI_UA},
    )
    resp.raise_for_status()
    for table in _extract_tables(resp.text):
        header = [h.lower() for h in table[0]]
        if len(table) >= 45 and any("ticker" in h or "code" in h for h in header):
            t_idx = next(i for i, h in enumerate(header) if "ticker" in h or "code" in h)
            n_idx = next(
                (i for i, h in enumerate(header) if "name" in h or "company" in h),
                1 if t_idx == 0 else 0,
            )
            out: list[dict[str, str]] = []
            for row in table[1:]:
                if len(row) <= max(t_idx, n_idx):
                    continue
                raw_sym = row[t_idx].strip()
                digits = re.search(r"(\d{1,5})", raw_sym)
                if not digits:
                    continue
                out.append(
                    {
                        "symbol": _normalize_ticker(digits.group(1), "HSCEI"),
                        "name": row[n_idx].strip() or raw_sym,
                        "currency": "HKD",
                    }
                )
            if len(out) >= 40:
                return out
    raise RuntimeError("Could not parse HSCEI constituent table from Wikipedia")


async def _fetch_hstech(client: httpx.AsyncClient) -> list[dict[str, str]]:
    resp = await client.get(
        "https://www.globalxetfs.com.hk/funds/hang-seng-tech-etf/",
        headers={"User-Agent": WIKI_UA},
    )
    resp.raise_for_status()
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    # Match Global X table rows or ticker cells: "<name> ... <code> HK"
    for match in re.finditer(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S | re.I):
        row_text = _strip_tags(match.group(1))
        code_m = re.search(r"\b(\d{1,5})\s+HK\b", row_text)
        if not code_m:
            continue
        sym = _normalize_ticker(code_m.group(1), "HSTECH")
        if sym in seen:
            continue
        seen.add(sym)
        cells = [
            _strip_tags(c.group(1))
            for c in re.finditer(r"<td[^>]*>(.*?)</td>", match.group(1), re.S | re.I)
        ]
        name = cells[0] if cells and cells[0] else sym
        out.append({"symbol": sym, "name": name, "currency": "HKD"})
    if len(out) < 25:
        for code in re.findall(r"\b(\d{1,5})\s+HK\b", resp.text):
            sym = _normalize_ticker(code, "HSTECH")
            if sym not in seen:
                seen.add(sym)
                out.append({"symbol": sym, "name": sym, "currency": "HKD"})
    if len(out) < 25:
        raise RuntimeError(f"Expected >= 25 HSTECH constituents, got {len(out)}")
    return out


async def _fetch_nikkei225(client: httpx.AsyncClient) -> list[dict[str, str]]:
    resp = await client.get(
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "parse",
            "page": "Nikkei_225",
            "prop": "wikitext",
            "format": "json",
        },
        headers={"User-Agent": WIKI_UA},
    )
    resp.raise_for_status()
    wt: str = resp.json()["parse"]["wikitext"]["*"]
    start = wt.find("==Components==")
    if start == -1:
        raise RuntimeError("Could not find ==Components== section on Nikkei_225")
    end = wt.find("==Changes==", start)
    if end == -1:
        end = wt.find("==See also==", start)
    comp = wt[start : end if end != -1 else len(wt)]

    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for line in comp.splitlines():
        if not line.lstrip().startswith("*"):
            continue
        code_m = re.search(r"\{\{(?:tyo2?|TYO2?)\|([0-9A-Za-z]{4})\}\}", line)
        if not code_m:
            continue
        sym = _normalize_ticker(code_m.group(1), "NIKKEI225")
        if sym in seen:
            continue
        seen.add(sym)
        # Clean wiki markup for fallback name
        clean_name = re.sub(r"\(\{\{[^}]+\}\}\)", "", line.lstrip("* "))
        clean_name = re.sub(r"\[\[([^|\]]*\|)?([^\]]+)\]\]", r"\2", clean_name)
        clean_name = re.sub(r"''+", "", clean_name)
        clean_name = re.sub(r"\s+", " ", clean_name).strip(" ,;-")
        out.append({"symbol": sym, "name": clean_name or sym, "currency": "JPY"})
    if len(out) < 200:
        raise RuntimeError(f"Expected >= 200 Nikkei 225 constituents, got {len(out)}")
    return out


async def _fetch_asx200(client: httpx.AsyncClient) -> list[dict[str, str]]:
    resp = await client.get(
        "https://en.wikipedia.org/wiki/S%26P/ASX_200",
        headers={"User-Agent": WIKI_UA},
    )
    resp.raise_for_status()
    for table in _extract_tables(resp.text):
        header = [h.lower() for h in table[0]]
        if len(table) >= 190 and any("code" in h or "ticker" in h for h in header):
            t_idx = next(i for i, h in enumerate(header) if "code" in h or "ticker" in h)
            n_idx = next(
                (i for i, h in enumerate(header) if "company" in h or "name" in h),
                1 if t_idx == 0 else 0,
            )
            out: list[dict[str, str]] = []
            for row in table[1:]:
                if len(row) <= max(t_idx, n_idx):
                    continue
                raw_sym = row[t_idx].strip()
                if not raw_sym:
                    continue
                out.append(
                    {
                        "symbol": _normalize_ticker(raw_sym, "ASX200"),
                        "name": row[n_idx].strip() or raw_sym,
                        "currency": "AUD",
                    }
                )
            if len(out) >= 180:
                return out
    raise RuntimeError("Could not parse S&P/ASX 200 constituent table from Wikipedia")


async def _fetch_index(client: httpx.AsyncClient, index_symbol: str) -> list[dict[str, str]]:
    if index_symbol in YFIUA_URLS:
        raw = await _fetch_yfiua(client, index_symbol)
    elif index_symbol == "IBEX35":
        raw = await _fetch_ibex35(client)
    elif index_symbol == "HSCEI":
        raw = await _fetch_hscei(client)
    elif index_symbol == "HSTECH":
        raw = await _fetch_hstech(client)
    elif index_symbol == "NIKKEI225":
        raw = await _fetch_nikkei225(client)
    elif index_symbol == "ASX200":
        raw = await _fetch_asx200(client)
    else:
        raise ValueError(f"Unsupported index: {index_symbol}")

    deduped: dict[str, dict[str, str]] = {}
    for item in raw:
        try:
            sym = validate_dynamic_symbol(item["symbol"])
        except ValueError:
            continue
        deduped.setdefault(sym, {**item, "symbol": sym})
    return list(deduped.values())


async def _verify_one_yahoo(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    item: dict[str, str],
) -> dict[str, str] | None:
    sym = item["symbol"]
    candidates = [sym]
    if sym.endswith(".L"):
        base = sym[:-2]
        if "-" in base:
            candidates.append(f"{base.replace('-', '')}.L")
            candidates.append(f"{base.replace('-', '.')}.L")

    for cand in candidates:
        encoded = quote(cand, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?interval=1d&range=5d"
        async with sem:
            for attempt in range(3):
                try:
                    resp = await client.get(
                        url,
                        headers={"User-Agent": YAHOO_UA, "Accept": "application/json"},
                    )
                except httpx.HTTPError:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                if resp.status_code == 429:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    break
                try:
                    data = resp.json()
                    result = data["chart"]["result"][0]
                    meta = result.get("meta") or {}
                    price = meta.get("regularMarketPrice")
                    closes = (result.get("indicators", {}).get("quote") or [{}])[0].get(
                        "close"
                    ) or []
                    has_valid_close = any(isinstance(c, int | float) and c > 0 for c in closes)
                    if (not isinstance(price, int | float) or price <= 0) and not has_valid_close:
                        break
                    norm_ccy, _ = _normalize_yahoo_currency(meta.get("currency"))
                    raw_name = meta.get("longName") or meta.get("shortName") or item["name"]
                    clean_name = str(raw_name).strip()[:120] or item["name"]
                    return {
                        "symbol": validate_dynamic_symbol(cand),
                        "name": clean_name,
                        "currency": norm_ccy or item["currency"],
                    }
                except (KeyError, IndexError, TypeError, ValueError):
                    break
    return None


def _parse_market_cap(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0:
        return None
    return val


async def _fetch_yahoo_crumb(client: httpx.AsyncClient) -> str | None:
    try:
        await client.get(YAHOO_COOKIE_URL, headers={"User-Agent": YAHOO_BROWSER_UA})
    except httpx.HTTPError:
        pass
    for base_url in YAHOO_BASE_URLS:
        try:
            resp = await client.get(
                f"{base_url}/v1/test/getcrumb",
                headers={"User-Agent": YAHOO_BROWSER_UA, "Accept": "*/*"},
            )
        except httpx.HTTPError:
            continue
        if resp.status_code == 200:
            candidate = resp.text.strip()
            if candidate and "<" not in candidate and len(candidate) <= 64:
                return candidate
    return None


async def _fetch_market_caps(
    client: httpx.AsyncClient,
    symbols: Sequence[str],
) -> dict[str, float]:
    """Fetch marketCap in batches via Yahoo /v7/finance/quote using cookie+crumb auth."""
    unique_syms = sorted({s.strip().upper() for s in symbols if s.strip()})
    if not unique_syms:
        return {}
    crumb = await _fetch_yahoo_crumb(client)
    if crumb is None:
        print("WARNING: Could not obtain Yahoo crumb; market_cap values skipped.", file=sys.stderr)
        return {}

    result: dict[str, float] = {}
    for offset in range(0, len(unique_syms), QUOTE_BATCH_SIZE):
        batch = unique_syms[offset : offset + QUOTE_BATCH_SIZE]
        joined = ",".join(batch)
        fetched = False
        for attempt in range(3):
            base_url = YAHOO_BASE_URLS[attempt % len(YAHOO_BASE_URLS)]
            url = (
                f"{base_url}/v7/finance/quote"
                f"?symbols={quote(joined, safe=',')}&crumb={quote(crumb, safe='')}"
            )
            try:
                resp = await client.get(
                    url,
                    headers={"User-Agent": YAHOO_BROWSER_UA, "Accept": "application/json"},
                )
            except httpx.HTTPError:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if resp.status_code in (401, 403):
                new_crumb = await _fetch_yahoo_crumb(client)
                if new_crumb:
                    crumb = new_crumb
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            if resp.status_code == 429:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code != 200:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            try:
                data = resp.json()
                if not isinstance(data, dict):
                    break
                quote_response = data.get("quoteResponse")
                if not isinstance(quote_response, dict):
                    break
                quotes = quote_response.get("result") or []
                for q in quotes:
                    if not isinstance(q, dict):
                        continue
                    q_sym = str(q.get("symbol") or "").strip().upper()
                    mc = _parse_market_cap(q.get("marketCap"))
                    if q_sym and mc is not None:
                        result[q_sym] = mc
                fetched = True
                break
            except (KeyError, TypeError, ValueError):
                break
        if not fetched:
            print(
                f"WARNING: Failed market_cap batch starting at index {offset} ({batch[0]}).",
                file=sys.stderr,
            )
    return result


async def _run(
    indices: Sequence[str],
    *,
    verify_yahoo: bool,
    fetch_market_cap: bool,
    enrich_market_cap_only: bool,
) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(10)
    summary_lines: list[str] = []
    all_unique: set[str] = set()

    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
        manifests: dict[str, tuple[dict[str, Any], list[dict[str, Any]], list[str]]] = {}
        for index_symbol in indices:
            meta = INDEX_META[index_symbol]
            out_path = OUT_DIR / f"{meta.index}.json"
            dropped: list[str] = []

            if enrich_market_cap_only:
                if not out_path.is_file():
                    summary_lines.append(f"{meta.index:10s} -> MISSING ({out_path.name})")
                    continue
                payload = json.loads(out_path.read_text(encoding="utf-8"))
                raw_items = payload.get("constituents") or []
                items_list: list[dict[str, Any]] = [
                    dict(x) for x in raw_items if isinstance(x, dict) and x.get("symbol")
                ]
            else:
                fetched_items = await _fetch_index(client, index_symbol)
                if verify_yahoo:
                    tasks = [_verify_one_yahoo(client, sem, item) for item in fetched_items]
                    verified_results = await asyncio.gather(*tasks)
                    kept: list[dict[str, Any]] = []
                    for orig, res in zip(fetched_items, verified_results, strict=True):
                        if res is not None:
                            kept.append(dict(res))
                        else:
                            dropped.append(orig["symbol"])
                    items_list = kept
                else:
                    items_list = [dict(x) for x in fetched_items]
                # Carry forward previously enriched market_cap so a failed or skipped
                # Yahoo enrichment never strips existing values from the registry.
                previous_caps: dict[str, float] = {}
                if out_path.is_file():
                    try:
                        prev_payload = json.loads(out_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        prev_payload = {}
                    prev_items = (
                        prev_payload.get("constituents") if isinstance(prev_payload, dict) else None
                    )
                    for prev in prev_items if isinstance(prev_items, list) else []:
                        if not isinstance(prev, dict) or not prev.get("symbol"):
                            continue
                        prev_mc = _parse_market_cap(prev.get("market_cap"))
                        if prev_mc is not None:
                            previous_caps[str(prev["symbol"])] = prev_mc
                for entry in items_list:
                    if _parse_market_cap(entry.get("market_cap")) is None:
                        carried = previous_caps.get(str(entry.get("symbol")))
                        if carried is not None:
                            entry["market_cap"] = carried
                payload = {
                    "index": meta.index,
                    "name": meta.name,
                    "country": meta.country,
                    "region": meta.region,
                    "currency": meta.currency,
                }

            deduped_map = {str(item["symbol"]): item for item in items_list}
            items_sorted = sorted(deduped_map.values(), key=lambda x: str(x["symbol"]))
            for item in items_sorted:
                all_unique.add(str(item["symbol"]))
            manifests[index_symbol] = (payload, items_sorted, dropped)

        market_caps: dict[str, float] = {}
        if fetch_market_cap or enrich_market_cap_only:
            market_caps = await _fetch_market_caps(client, sorted(all_unique))

        for index_symbol, (payload, items_sorted, dropped) in manifests.items():
            meta = INDEX_META[index_symbol]
            mc_present = 0
            for item in items_sorted:
                sym = str(item["symbol"]).upper()
                if sym in market_caps:
                    item["market_cap"] = market_caps[sym]
                    mc_present += 1
                elif _parse_market_cap(item.get("market_cap")) is not None:
                    mc_present += 1
            payload["constituents"] = items_sorted
            out_path = OUT_DIR / f"{meta.index}.json"
            out_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            drop_note = f" (dropped {len(dropped)}: {dropped[:8]})" if dropped else ""
            mc_note = (
                f" [market_cap: {mc_present}/{len(items_sorted)}]"
                if (fetch_market_cap or enrich_market_cap_only)
                else ""
            )
            summary_lines.append(
                f"{meta.index:10s} -> {len(items_sorted):3d} stocks{mc_note}{drop_note}"
            )

    print("\n".join(summary_lines))
    print(f"Total unique stocks across {len(indices)} indices: {len(all_unique)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh curated index constituent JSON files.")
    parser.add_argument(
        "--index",
        action="append",
        dest="indices",
        choices=list(INDEX_META.keys()),
        help="Refresh specific index (repeatable). Default: all 12 indices.",
    )
    parser.add_argument(
        "--verify-yahoo",
        action="store_true",
        help="Verify every ticker live against Yahoo Finance and update name/currency.",
    )
    parser.add_argument(
        "--no-market-cap",
        action="store_true",
        help="Skip fetching Yahoo marketCap values during refresh.",
    )
    parser.add_argument(
        "--enrich-market-cap-only",
        action="store_true",
        help="Only enrich existing constituent JSON files with Yahoo marketCap values.",
    )
    args = parser.parse_args()
    target = args.indices or list(INDEX_META.keys())
    return asyncio.run(
        _run(
            target,
            verify_yahoo=bool(args.verify_yahoo),
            fetch_market_cap=not bool(args.no_market_cap),
            enrich_market_cap_only=bool(args.enrich_market_cap_only),
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())

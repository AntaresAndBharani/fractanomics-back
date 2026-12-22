from __future__ import annotations

import json
from importlib import resources

from app.instruments import (
    ALL_CURATED_INSTRUMENTS,
    CORE_INSTRUMENTS,
    CURATED_INDEX_ORDER,
    CURATED_STOCK_INSTRUMENTS,
    get_index_constituents,
    get_instrument,
    validate_dynamic_symbol,
)


def test_core_and_stock_catalog_counts_and_new_indices() -> None:
    assert len(CORE_INSTRUMENTS) == 110
    assert len(CURATED_STOCK_INSTRUMENTS) >= 1400
    assert len(ALL_CURATED_INSTRUMENTS) == len(CORE_INSTRUMENTS) + len(CURATED_STOCK_INSTRUMENTS)

    csi300 = get_instrument("CSI300")
    assert csi300 is not None
    assert csi300.group == "indices"
    assert csi300.primary_symbol == "510300.SS"
    assert csi300.currency == "CNY"

    hstech = get_instrument("HSTECH")
    assert hstech is not None
    assert hstech.group == "indices"
    assert hstech.primary_symbol == "3033.HK"
    assert hstech.currency == "HKD"


def test_all_12_constituent_manifests_valid_and_collision_free() -> None:
    data_dir = resources.files("app").joinpath("data", "constituents")
    core_symbols = {item.symbol.upper() for item in CORE_INSTRUMENTS}

    min_counts = {
        "US500": 480,
        "US100": 95,
        "US30": 28,
        "IBEX35": 33,
        "DAX40": 38,
        "FTSE100": 90,
        "HSI": 75,
        "HSCEI": 45,
        "HSTECH": 28,
        "CSI300": 280,
        "NIKKEI225": 215,
        "ASX200": 180,
    }

    for idx_sym in CURATED_INDEX_ORDER:
        ref = data_dir.joinpath(f"{idx_sym}.json")
        assert ref.is_file(), f"Missing constituent JSON for {idx_sym}"
        payload = json.loads(ref.read_text(encoding="utf-8"))
        assert payload["index"] == idx_sym
        assert isinstance(payload["country"], str) and payload["country"].strip()
        items = payload["constituents"]
        assert isinstance(items, list)
        assert len(items) >= min_counts[idx_sym], f"{idx_sym} has only {len(items)} constituents"

        seen_in_file: set[str] = set()
        for entry in items:
            sym = validate_dynamic_symbol(entry["symbol"])
            assert sym not in seen_in_file, f"Duplicate {sym} in {idx_sym}"
            assert sym not in core_symbols, f"{sym} collides with CORE_INSTRUMENTS"
            seen_in_file.add(sym)
            assert entry["name"].strip()
            assert entry["currency"].strip().upper() not in {"GBP_PENCE", "GBPENCE", "GBX"}
            assert entry["currency"] != "GBp"

        assert len(get_index_constituents(idx_sym)) == len(items)


def test_multi_index_deduplication_and_uk_currency_normalization() -> None:
    aapl = get_instrument("AAPL")
    assert aapl is not None
    assert aapl.asset_class == "equity"
    assert aapl.group == "stocks"
    assert {"US500", "US100", "US30"}.issubset(set(aapl.indices))

    tencent = get_instrument("0700.HK")
    assert tencent is not None
    assert {"HSI", "HSCEI", "HSTECH"}.issubset(set(tencent.indices))

    rr = get_instrument("RR.L")
    assert rr is not None
    assert rr.currency == "GBP"
    assert "FTSE100" in rr.indices

    san = get_instrument("SAN.MC")
    assert san is not None
    assert san.currency == "EUR"
    assert "IBEX35" in san.indices


def test_constituent_market_cap_coverage() -> None:
    for idx_sym in CURATED_INDEX_ORDER:
        constituents = get_index_constituents(idx_sym)
        with_mc = [c for c in constituents if c.market_cap is not None and c.market_cap > 0]
        assert len(with_mc) >= int(len(constituents) * 0.9), (
            f"{idx_sym} has only {len(with_mc)}/{len(constituents)} constituents with market_cap"
        )

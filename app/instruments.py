from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from importlib import resources
from typing import Literal

AssetClass = Literal["equity_index", "continuous_futures", "crypto_spot", "etf", "equity"]
CatalogGroup = Literal["indices", "commodities", "etfs", "crypto", "crypto_etfs", "stocks"]

CORE_5_SYMBOLS: tuple[str, ...] = ("US500", "US100", "XAUUSD", "XAGUSD", "BTCUSD")

CURATED_INDEX_ORDER: tuple[str, ...] = (
    "US500",
    "US100",
    "US30",
    "IBEX35",
    "DAX40",
    "FTSE100",
    "HSI",
    "HSCEI",
    "HSTECH",
    "CSI300",
    "NIKKEI225",
    "ASX200",
)

_DYNAMIC_SYMBOL_RE = re.compile(r"^[A-Z0-9^=._-]{1,24}$")


def validate_dynamic_symbol(raw: str) -> str:
    """Normalize and validate an instrument symbol safely across URL paths and storage keys."""
    cleaned = raw.strip().upper()
    if not cleaned or ".." in cleaned or not _DYNAMIC_SYMBOL_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid symbol '{raw}'. Symbols must match ^[A-Z0-9^=._-]{{1,24}}$ without '..'."
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Static definition of a supported market instrument and its upstream mappings."""

    symbol: str
    name: str
    category: str
    decimals: int
    primary_provider: str
    primary_symbol: str
    history_provider: str
    history_symbol: str
    asset_class: AssetClass = "equity_index"
    group: CatalogGroup = "indices"
    currency: str = "USD"
    default_pinned: bool = False
    trading_days_per_week: Literal[5, 7] = 5
    fallback_provider: str | None = None
    fallback_symbol: str | None = None
    history_tail_provider: str | None = None
    history_tail_symbol: str | None = None
    indices: tuple[str, ...] = ()
    country: str | None = None
    market_cap: float | None = None


def _idx(
    symbol: str,
    name: str,
    yahoo_symbol: str,
    currency: str,
    *,
    decimals: int = 2,
    default_pinned: bool = False,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        name=name,
        category="Equity Index",
        decimals=decimals,
        primary_provider="yahoo",
        primary_symbol=yahoo_symbol,
        history_provider="yahoo",
        history_symbol=yahoo_symbol,
        asset_class="equity_index",
        group="indices",
        currency=currency,
        default_pinned=default_pinned,
        trading_days_per_week=5,
    )


def _cmdty(
    symbol: str,
    name: str,
    category: str,
    yahoo_symbol: str,
    *,
    currency: str = "USD",
    decimals: int = 2,
    default_pinned: bool = False,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        name=name,
        category=category,
        decimals=decimals,
        primary_provider="yahoo",
        primary_symbol=yahoo_symbol,
        history_provider="yahoo",
        history_symbol=yahoo_symbol,
        asset_class="continuous_futures",
        group="commodities",
        currency=currency,
        default_pinned=default_pinned,
        trading_days_per_week=5,
    )


def _crypto(
    symbol: str,
    name: str,
    binance_symbol: str,
    yahoo_symbol: str,
    *,
    decimals: int = 2,
    default_pinned: bool = False,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        name=name,
        category="Crypto 24/7",
        decimals=decimals,
        primary_provider="binance",
        primary_symbol=binance_symbol,
        fallback_provider="yahoo",
        fallback_symbol=yahoo_symbol,
        history_provider="yahoo",
        history_symbol=yahoo_symbol,
        asset_class="crypto_spot",
        group="crypto",
        currency="USD",
        default_pinned=default_pinned,
        trading_days_per_week=7,
        history_tail_provider="binance",
        history_tail_symbol=binance_symbol,
    )


def _etf(
    symbol: str,
    name: str,
    category: str,
    yahoo_symbol: str,
    *,
    group: CatalogGroup = "etfs",
    currency: str = "USD",
    decimals: int = 2,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        name=name,
        category=category,
        decimals=decimals,
        primary_provider="yahoo",
        primary_symbol=yahoo_symbol,
        history_provider="yahoo",
        history_symbol=yahoo_symbol,
        asset_class="etf",
        group=group,
        currency=currency,
        default_pinned=False,
        trading_days_per_week=5,
    )


def _stock(
    symbol: str,
    name: str,
    *,
    currency: str,
    country: str,
    indices: tuple[str, ...],
    decimals: int = 2,
    market_cap: float | None = None,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        name=name,
        category=f"{country} Equity",
        decimals=decimals,
        primary_provider="yahoo",
        primary_symbol=symbol,
        history_provider="yahoo",
        history_symbol=symbol,
        asset_class="equity",
        group="stocks",
        currency=currency,
        default_pinned=False,
        trading_days_per_week=5,
        indices=indices,
        country=country,
        market_cap=market_cap,
    )


# Keep the Core 5 instruments first in canonical order for backward compatibility.
CORE_INSTRUMENTS: tuple[InstrumentSpec, ...] = (
    # --- Core 5 Anchors ---
    _idx("US500", "S&P 500 Index", "^GSPC", "USD", default_pinned=True),
    _idx("US100", "Nasdaq 100 Index", "^NDX", "USD", default_pinned=True),
    _cmdty(
        "XAUUSD",
        "Gold Futures",
        "Precious Metals",
        "GC=F",
        decimals=2,
        default_pinned=True,
    ),
    _cmdty(
        "XAGUSD",
        "Silver Futures",
        "Precious Metals",
        "SI=F",
        decimals=3,
        default_pinned=True,
    ),
    _crypto("BTCUSD", "Bitcoin Spot", "BTCUSDT", "BTC-USD", decimals=2, default_pinned=True),
    # --- Global Indices (24 additional = 26 total) ---
    _idx("US30", "Dow Jones Industrial Average", "^DJI", "USD"),
    _idx("US2000", "Russell 2000 Index", "^RUT", "USD"),
    _idx("VIX", "CBOE Volatility Index", "^VIX", "USD"),
    _idx("IBEX35", "IBEX 35 Index (Spain)", "^IBEX", "EUR"),
    _idx("DAX40", "DAX 40 Performance Index", "^GDAXI", "EUR"),
    _idx("ESTX50", "Euro Stoxx 50 Index", "^STOXX50E", "EUR"),
    _idx("CAC40", "CAC 40 Index (France)", "^FCHI", "EUR"),
    _idx("FTSE100", "FTSE 100 Index (UK)", "^FTSE", "GBP"),
    _idx("SMI", "Swiss Market Index", "^SSMI", "CHF"),
    _idx("FTSEMIB", "FTSE MIB Index (Italy)", "FTSEMIB.MI", "EUR"),
    _idx("AEX", "AEX Index (Netherlands)", "^AEX", "EUR"),
    _idx("HSI", "Hang Seng Index (Hong Kong / China)", "^HSI", "HKD"),
    _idx("HSCEI", "Hang Seng China Enterprises Index", "^HSCE", "HKD"),
    _idx("HSTECH", "Hang Seng TECH (3033.HK Proxy)", "3033.HK", "HKD", decimals=3),
    _idx("CSI300", "CSI 300 (510300.SS Proxy)", "510300.SS", "CNY", decimals=3),
    _idx("SSEC", "Shanghai Composite Index (China)", "000001.SS", "CNY"),
    _idx("SZSE", "Shenzhen Component Index (China)", "399001.SZ", "CNY"),
    _idx("NIKKEI225", "Nikkei 225 Index (Japan)", "^N225", "JPY"),
    _idx("KOSPI", "KOSPI Composite Index (South Korea)", "^KS11", "KRW"),
    _idx("NIFTY50", "Nifty 50 Index (India)", "^NSEI", "INR"),
    _idx("TAIEX", "TAIEX Weighted Index (Taiwan)", "^TWII", "TWD"),
    _idx("ASX200", "S&P/ASX 200 Index (Australia)", "^AXJO", "AUD"),
    _idx("BOVESPA", "Ibovespa Index (Brazil)", "^BVSP", "BRL"),
    _idx("TSX", "S&P/TSX Composite Index (Canada)", "^GSPTSE", "CAD"),
    # --- Commodities Continuous Futures (23 additional = 25 total) ---
    _cmdty("XPTUSD", "Platinum Futures", "Precious Metals", "PL=F", decimals=2),
    _cmdty("XPDUSD", "Palladium Futures", "Precious Metals", "PA=F", decimals=2),
    _cmdty("COPPER", "Copper Futures", "Industrial Metals", "HG=F", decimals=3),
    _cmdty("ALUMINUM", "Aluminum Futures", "Industrial Metals", "ALI=F", decimals=2),
    _cmdty("NATGAS", "Henry Hub Natural Gas Futures", "Energy", "NG=F", decimals=3),
    _cmdty("WTI", "WTI Crude Oil Futures", "Energy", "CL=F", decimals=2),
    _cmdty("BRENT", "Brent Crude Oil Futures", "Energy", "BZ=F", decimals=2),
    _cmdty("HEATOIL", "NY Harbor ULSD Heating Oil Futures", "Energy", "HO=F", decimals=4),
    _cmdty("GASOLINE", "RBOB Gasoline Futures", "Energy", "RB=F", decimals=4),
    _cmdty("CORN", "Corn Futures (CBOT)", "Grains", "ZC=F", currency="USX", decimals=2),
    _cmdty("WHEAT", "Chicago SRW Wheat Futures", "Grains", "ZW=F", currency="USX", decimals=2),
    _cmdty("SOYBEANS", "Soybean Futures (CBOT)", "Grains", "ZS=F", currency="USX", decimals=2),
    _cmdty("SOYOIL", "Soybean Oil Futures", "Grains", "ZL=F", currency="USX", decimals=2),
    _cmdty("OATS", "Oats Futures (CBOT)", "Grains", "ZO=F", currency="USX", decimals=2),
    _cmdty("COFFEE", "Coffee C Futures (ICE)", "Softs", "KC=F", currency="USX", decimals=2),
    _cmdty("SUGAR", "Sugar No. 11 Futures (ICE)", "Softs", "SB=F", currency="USX", decimals=2),
    _cmdty("COCOA", "Cocoa Futures (ICE)", "Softs", "CC=F", currency="USD", decimals=2),
    _cmdty("COTTON", "Cotton No. 2 Futures (ICE)", "Softs", "CT=F", currency="USX", decimals=2),
    _cmdty("OJ", "Frozen Concentrated Orange Juice", "Softs", "OJ=F", currency="USX", decimals=2),
    _cmdty(
        "LUMBER", "Random Length Lumber Futures", "Materials", "LBR=F", currency="USD", decimals=2
    ),
    _cmdty("LCATTLE", "Live Cattle Futures (CME)", "Livestock", "LE=F", currency="USX", decimals=2),
    _cmdty(
        "FCATTLE", "Feeder Cattle Futures (CME)", "Livestock", "GF=F", currency="USX", decimals=2
    ),
    _cmdty("LHOGS", "Lean Hogs Futures (CME)", "Livestock", "HE=F", currency="USX", decimals=2),
    # --- Cryptocurrencies (21 additional = 22 total) ---
    _crypto("ETHUSD", "Ethereum Spot", "ETHUSDT", "ETH-USD", decimals=2),
    _crypto("SOLUSD", "Solana Spot", "SOLUSDT", "SOL-USD", decimals=2),
    _crypto("XRPUSD", "XRP Spot", "XRPUSDT", "XRP-USD", decimals=4),
    _crypto("BNBUSD", "BNB Spot", "BNBUSDT", "BNB-USD", decimals=2),
    _crypto("ADAUSD", "Cardano Spot", "ADAUSDT", "ADA-USD", decimals=4),
    _crypto("DOGEUSD", "Dogecoin Spot", "DOGEUSDT", "DOGE-USD", decimals=5),
    _crypto("TRXUSD", "TRON Spot", "TRXUSDT", "TRX-USD", decimals=4),
    _crypto("LINKUSD", "Chainlink Spot", "LINKUSDT", "LINK-USD", decimals=3),
    _crypto("AVAXUSD", "Avalanche Spot", "AVAXUSDT", "AVAX-USD", decimals=2),
    _crypto("XLMUSD", "Stellar Spot", "XLMUSDT", "XLM-USD", decimals=5),
    _crypto("SUIUSD", "Sui Spot", "SUIUSDT", "SUI20947-USD", decimals=4),
    _crypto("DOTUSD", "Polkadot Spot", "DOTUSDT", "DOT-USD", decimals=3),
    _crypto("LTCUSD", "Litecoin Spot", "LTCUSDT", "LTC-USD", decimals=2),
    _crypto("BCHUSD", "Bitcoin Cash Spot", "BCHUSDT", "BCH-USD", decimals=2),
    _crypto("HBARUSD", "Hedera Spot", "HBARUSDT", "HBAR-USD", decimals=4),
    _crypto("UNIUSD", "Uniswap Spot", "UNIUSDT", "UNI7083-USD", decimals=3),
    _crypto("NEARUSD", "NEAR Protocol Spot", "NEARUSDT", "NEAR-USD", decimals=3),
    _crypto("APTUSD", "Aptos Spot", "APTUSDT", "APT21794-USD", decimals=3),
    _crypto("AAVEUSD", "Aave Spot", "AAVEUSDT", "AAVE-USD", decimals=2),
    _crypto("ATOMUSD", "Cosmos Spot", "ATOMUSDT", "ATOM-USD", decimals=3),
    _crypto("ETCUSD", "Ethereum Classic Spot", "ETCUSDT", "ETC-USD", decimals=2),
    # --- ETFs (24 total) ---
    _etf("SPY", "SPDR S&P 500 ETF Trust", "US Broad ETF", "SPY"),
    _etf("VOO", "Vanguard S&P 500 ETF", "US Broad ETF", "VOO"),
    _etf("QQQ", "Invesco QQQ Trust", "US Broad ETF", "QQQ"),
    _etf("IWM", "iShares Russell 2000 ETF", "US Broad ETF", "IWM"),
    _etf("VT", "Vanguard Total World Stock ETF", "Global ETF", "VT"),
    _etf("EEM", "iShares MSCI Emerging Markets ETF", "Emerging ETF", "EEM"),
    _etf("FXI", "iShares China Large-Cap ETF", "China ETF", "FXI"),
    _etf("MCHI", "iShares MSCI China ETF", "China ETF", "MCHI"),
    _etf("KWEB", "KraneShares CSI China Internet ETF", "China ETF", "KWEB"),
    _etf("ASHR", "Xtrackers Harvest CSI 300 China A", "China ETF", "ASHR"),
    _etf("EWP", "iShares MSCI Spain ETF", "Europe ETF", "EWP"),
    _etf("XLK", "Technology Select Sector SPDR", "Sector ETF", "XLK"),
    _etf("XLF", "Financial Select Sector SPDR", "Sector ETF", "XLF"),
    _etf("XLE", "Energy Select Sector SPDR", "Sector ETF", "XLE"),
    _etf("GLD", "SPDR Gold Shares", "Commodity ETF", "GLD"),
    _etf("SLV", "iShares Silver Trust", "Commodity ETF", "SLV"),
    _etf("USO", "United States Oil Fund", "Commodity ETF", "USO"),
    _etf("UNG", "United States Natural Gas Fund", "Commodity ETF", "UNG"),
    _etf("TLT", "iShares 20+ Year Treasury Bond ETF", "Bond ETF", "TLT"),
    _etf("VWCE", "Vanguard FTSE All-World UCITS (Acc)", "UCITS ETF", "VWCE.DE", currency="EUR"),
    _etf("IWDA", "iShares Core MSCI World UCITS (Acc)", "UCITS ETF", "IWDA.AS", currency="EUR"),
    _etf("CSPX", "iShares Core S&P 500 UCITS (Acc)", "UCITS ETF", "CSPX.L", currency="USD"),
    _etf("EQQQ", "Invesco EQQQ Nasdaq-100 UCITS", "UCITS ETF", "EQQQ.DE", currency="EUR"),
    _etf("EXS1", "iShares Core DAX UCITS ETF", "UCITS ETF", "EXS1.DE", currency="EUR"),
    # --- Crypto ETFs & ETPs (13 total) ---
    _etf("IBIT", "iShares Bitcoin Trust ETF", "Spot BTC ETF", "IBIT", group="crypto_etfs"),
    _etf("FBTC", "Fidelity Wise Origin Bitcoin Fund", "Spot BTC ETF", "FBTC", group="crypto_etfs"),
    _etf("ARKB", "ARK 21Shares Bitcoin ETF", "Spot BTC ETF", "ARKB", group="crypto_etfs"),
    _etf("BITB", "Bitwise Bitcoin ETF", "Spot BTC ETF", "BITB", group="crypto_etfs"),
    _etf("GBTC", "Grayscale Bitcoin Trust ETF", "Spot BTC ETF", "GBTC", group="crypto_etfs"),
    _etf("ETHA", "iShares Ethereum Trust ETF", "Spot ETH ETF", "ETHA", group="crypto_etfs"),
    _etf("FETH", "Fidelity Ethereum Fund", "Spot ETH ETF", "FETH", group="crypto_etfs"),
    _etf("ETHE", "Grayscale Ethereum Trust ETF", "Spot ETH ETF", "ETHE", group="crypto_etfs"),
    _etf("BSOL", "Bitwise Solana Staking ETF", "Spot SOL ETF", "BSOL", group="crypto_etfs"),
    _etf("XRPI", "Volatility Shares XRP ETF", "Spot XRP ETF", "XRPI", group="crypto_etfs"),
    _etf(
        "GDLC",
        "Grayscale CoinDesk Crypto 5 ETF",
        "Multi-Crypto ETF",
        "GDLC",
        group="crypto_etfs",
    ),
    _etf(
        "BTCE",
        "ETC Group Physical Bitcoin (Xetra)",
        "EU Crypto ETP",
        "BTCE.DE",
        group="crypto_etfs",
        currency="EUR",
    ),
    _etf(
        "ZETH",
        "21Shares Ethereum Core ETP (Xetra)",
        "EU Crypto ETP",
        "ZETH.DE",
        group="crypto_etfs",
        currency="EUR",
    ),
)


def _load_curated_stocks() -> tuple[tuple[InstrumentSpec, ...], dict[str, str]]:
    """Load and deduplicate curated index constituent stocks from packaged JSON files."""
    core_symbols = {item.symbol.upper() for item in CORE_INSTRUMENTS}
    data_dir = resources.files("app").joinpath("data", "constituents")

    by_symbol: dict[str, dict[str, object]] = {}
    index_countries: dict[str, str] = {}

    for index_symbol in CURATED_INDEX_ORDER:
        json_ref = data_dir.joinpath(f"{index_symbol}.json")
        if not json_ref.is_file():
            continue
        payload: object = json.loads(json_ref.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Invalid constituent manifest for {index_symbol}: expected object")
        country_raw = payload.get("country")
        country = str(country_raw).strip() if isinstance(country_raw, str) else "Global"
        index_countries[index_symbol] = country
        raw_items = payload.get("constituents")
        if not isinstance(raw_items, list):
            raise ValueError(f"Invalid constituents list for {index_symbol}")

        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            raw_sym = entry.get("symbol")
            if not isinstance(raw_sym, str):
                continue
            sym = validate_dynamic_symbol(raw_sym)
            if sym in core_symbols:
                raise ValueError(
                    f"Curated stock symbol '{sym}' ({index_symbol}) collides with CORE_INSTRUMENTS"
                )
            raw_mc = entry.get("market_cap")
            parsed_mc: float | None = None
            if (
                not isinstance(raw_mc, bool)
                and isinstance(raw_mc, int | float)
                and math.isfinite(float(raw_mc))
                and float(raw_mc) >= 0
            ):
                parsed_mc = float(raw_mc)

            existing = by_symbol.get(sym)
            if existing is None:
                raw_name = entry.get("name")
                name = str(raw_name).strip()[:120] if isinstance(raw_name, str) else sym
                raw_ccy = entry.get("currency")
                currency = (
                    str(raw_ccy).strip().upper()
                    if isinstance(raw_ccy, str) and str(raw_ccy).strip()
                    else "USD"
                )
                by_symbol[sym] = {
                    "symbol": sym,
                    "name": name or sym,
                    "currency": currency,
                    "country": country,
                    "indices": [index_symbol],
                    "market_cap": parsed_mc,
                }
            else:
                idx_list = existing["indices"]
                assert isinstance(idx_list, list)
                if index_symbol not in idx_list:
                    idx_list.append(index_symbol)
                if existing["market_cap"] is None and parsed_mc is not None:
                    existing["market_cap"] = parsed_mc

    stocks: list[InstrumentSpec] = []
    for sym in sorted(by_symbol):
        rec = by_symbol[sym]
        idx_list = rec["indices"]
        assert isinstance(idx_list, list)
        raw_rec_mc = rec["market_cap"]
        rec_mc = float(raw_rec_mc) if isinstance(raw_rec_mc, int | float) else None
        stocks.append(
            _stock(
                sym,
                str(rec["name"]),
                currency=str(rec["currency"]),
                country=str(rec["country"]),
                indices=tuple(str(i) for i in idx_list),
                market_cap=rec_mc,
            )
        )
    return tuple(stocks), index_countries


CURATED_STOCK_INSTRUMENTS, INDEX_COUNTRY_BY_SYMBOL = _load_curated_stocks()
ALL_CURATED_INSTRUMENTS: tuple[InstrumentSpec, ...] = CORE_INSTRUMENTS + CURATED_STOCK_INSTRUMENTS

_BY_SYMBOL: dict[str, InstrumentSpec] = {
    item.symbol.upper(): item for item in ALL_CURATED_INSTRUMENTS
}
_BY_UPSTREAM: dict[str, InstrumentSpec] = {}
for _item in ALL_CURATED_INSTRUMENTS:
    _BY_UPSTREAM.setdefault(_item.primary_symbol.upper(), _item)
    _BY_UPSTREAM.setdefault(_item.history_symbol.upper(), _item)
    if _item.fallback_symbol:
        _BY_UPSTREAM.setdefault(_item.fallback_symbol.upper(), _item)

_BY_INDEX: dict[str, list[InstrumentSpec]] = {idx: [] for idx in CURATED_INDEX_ORDER}
for _stock_item in CURATED_STOCK_INSTRUMENTS:
    for _idx_sym in _stock_item.indices:
        _BY_INDEX.setdefault(_idx_sym.upper(), []).append(_stock_item)


def get_instrument(symbol: str) -> InstrumentSpec | None:
    """Look up a supported curated instrument (core or stock) by canonical symbol."""
    return _BY_SYMBOL.get(symbol.strip().upper())


def find_curated_by_upstream(upstream_symbol: str) -> InstrumentSpec | None:
    """Look up a curated instrument matching an upstream Yahoo or Binance ticker."""
    return _BY_UPSTREAM.get(upstream_symbol.strip().upper())


def get_index_constituents(index_symbol: str) -> tuple[InstrumentSpec, ...]:
    """Return curated constituent stocks belonging to `index_symbol`."""
    return tuple(_BY_INDEX.get(index_symbol.strip().upper(), ()))


BUNDLE_ASSET_CLASS_GROUPS: tuple[CatalogGroup, ...] = (
    "indices",
    "crypto",
    "commodities",
    "etfs",
    "crypto_etfs",
)


def resolve_bundle_scope(raw_scope: str) -> tuple[str, tuple[InstrumentSpec, ...]]:
    """Resolve a curated market bundle scope (e.g. `index:US500`, `tab:indices`).

    Returns `(canonical_scope, specs)`. Raises `ValueError` for unknown or invalid scopes.
    """
    cleaned = raw_scope.strip()
    prefix, sep, rest = cleaned.partition(":")
    if not sep:
        raise ValueError(
            f"Invalid bundle scope '{raw_scope}'. Expected 'index:<INDEX>' or 'tab:<GROUP>'."
        )

    prefix_low = prefix.strip().lower()
    target = rest.strip()
    if not target:
        raise ValueError(f"Invalid bundle scope '{raw_scope}'. Missing scope target.")

    if prefix_low == "index":
        index_key = target.upper()
        if index_key not in _BY_INDEX or index_key not in CURATED_INDEX_ORDER:
            raise ValueError(f"Unknown index bundle scope '{raw_scope}'.")
        deduped: list[InstrumentSpec] = []
        seen: set[str] = set()
        for spec in _BY_INDEX[index_key]:
            sym = spec.symbol.upper()
            if sym not in seen:
                seen.add(sym)
                deduped.append(spec)
        return f"index:{index_key}", tuple(deduped)

    if prefix_low in ("tab", "group"):
        group_key = target.lower()
        if group_key not in BUNDLE_ASSET_CLASS_GROUPS:
            raise ValueError(f"Unknown group bundle scope '{raw_scope}'.")
        specs = tuple(spec for spec in CORE_INSTRUMENTS if spec.group == group_key)
        return f"tab:{group_key}", specs

    raise ValueError(
        f"Invalid bundle scope '{raw_scope}'. Expected 'index:<INDEX>' or 'tab:<GROUP>'."
    )

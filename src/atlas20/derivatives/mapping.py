"""Map point-in-time CMC coin ids to Bitget USDT-M perpetual contracts.

The panel is keyed by CoinGecko-style ``coin_id``; Bitget is keyed by a base
asset symbol such as ``NEAR`` or ``BGB``.  Most mappings are direct, but the
project must also handle rebrands (MATIC -> POL), exchange tokens and
thousand-unit contracts.  Missing contracts are recorded explicitly rather
than replaced with a lower-ranked asset.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
from typing import Any

import pandas as pd


def _live_symbol(value: str) -> str:
    if not value.isascii():
        raise ValueError(f"non-ASCII contract symbol: {value!r}")
    return value.strip().upper()


class LiveSymbolMap(dict[str, str]):
    """Asset-to-contract map with an explicit reverse index.

    A rebrand can legitimately leave more than one CMC coin id on the same
    Bitget contract (for example MATIC and POL both use POLUSDT).  Targets
    must still be able to resolve either coin id, while venue positions need
    one canonical model asset.  A plain ``dict[str, str]`` cannot represent
    both facts, so the loader keeps all forward aliases and separately records
    the one canonical asset per venue symbol.
    """

    def __init__(
        self,
        assets: Mapping[str, str],
        canonical_by_symbol: Mapping[str, str] | None = None,
    ) -> None:
        normalized_assets = {
            str(asset): _live_symbol(str(symbol))
            for asset, symbol in assets.items()
            if str(symbol).strip()
        }
        super().__init__(normalized_assets)
        self.canonical_by_symbol = {
            _live_symbol(str(symbol)): str(asset)
            for symbol, asset in (canonical_by_symbol or {}).items()
            if str(symbol).strip()
        }

    def canonical_index(self) -> dict[str, str]:
        """Return a copy of the venue-symbol -> model-asset reverse index."""

        return dict(self.canonical_by_symbol)

    def canonical_asset(self, asset: str) -> str:
        """Resolve one model alias to the canonical asset of its venue symbol."""

        key = str(asset).strip().lower()
        symbol = str(self.get(key, "")).strip().upper()
        return str(self.canonical_by_symbol.get(symbol, key))


# Explicit aliases for rebrands, exchange tokens and contracts quoted in
# thousand-unit form.  The panel symbol is always tried first; aliases are
# fallbacks and the winning alias is recorded in ``reason``.
COIN_BASE_ALIASES: dict[str, list[str]] = {
    "matic-network": ["POL", "MATIC"],
    "polygon-ecosystem-token": ["POL", "MATIC"],
    "bitget-token": ["BGB"],
    "shiba-inu": ["SHIB", "1000SHIB"],
    "pepe": ["PEPE", "1000PEPE"],
    "terra-luna": ["LUNC", "1000LUNC"],
    "terra-luna-2": ["LUNA"],
    "bitway": ["BTW"],
    "official-trump": ["TRUMP"],
    "starknet": ["STRK"],
    "elrond-erd-2": ["EGLD"],
    "avalanche-2": ["AVAX"],
    "the-open-network": ["GRAM", "TON"],
    "world-liberty-financial": ["WLFI"],
    "hyperliquid": ["HYPE"],
    "crypto-com-chain": ["CRO"],
    "fantom": ["FTM", "S"],
    "render-token": ["RENDER"],
    "internet-computer": ["ICP"],
    "injective-protocol": ["INJ"],
    "lido-dao": ["LDO"],
    "the-graph": ["GRT"],
    "theta-token": ["THETA"],
    "flow": ["FLOW"],
    "eos": ["EOS"],
    "tezos": ["XTZ"],
    "decentraland": ["MANA"],
    "axie-infinity": ["AXS"],
    "apecoin": ["APE"],
    "gala": ["GALA"],
    "enjincoin": ["ENJ"],
    "chiliz": ["CHZ"],
    "basic-attention-token": ["BAT"],
    "curve-dao-token": ["CRV"],
    "compound-governance-token": ["COMP"],
    "maker": ["MKR"],
    "havven": ["SNX"],
    "dydx-chain": ["DYDX"],
    "sei-network": ["SEI"],
    "celestia": ["TIA"],
    "optimism": ["OP"],
    "arbitrum": ["ARB"],
    "sui": ["SUI"],
    "aptos": ["APT"],
    "kaspa": ["KAS"],
    "monero": ["XMR"],
    "zcash": ["ZEC"],
    "stellar": ["XLM"],
    "vechain": ["VET"],
    "algorand": ["ALGO"],
    "filecoin": ["FIL"],
    "hedera-hashgraph": ["HBAR"],
    "near": ["NEAR"],
    "ripple": ["XRP"],
    "cardano": ["ADA"],
    "solana": ["SOL"],
    "dogecoin": ["DOGE"],
    "tron": ["TRX"],
    "polkadot": ["DOT"],
    "litecoin": ["LTC"],
    "chainlink": ["LINK"],
    "bitcoin": ["BTC"],
    "ethereum": ["ETH"],
    "binancecoin": ["BNB"],
    "uniswap": ["UNI"],
    "cosmos": ["ATOM"],
    "ethereum-classic": ["ETC"],
    "thorchain": ["RUNE"],
    "the-sandbox": ["SAND"],
    "pancakeswap-token": ["CAKE"],
    "osmosis": ["OSMO"],
    "neo": ["NEO"],
    "quant-network": ["QNT"],
    "kucoin-shares": ["KCS"],
    "htx-dao": ["HT"],
    "huobi-token": ["HT"],
    "leo-token": ["LEO"],
    "worldcoin-wld": ["WLD"],
    "memecore": ["M"],
    "aster-2": ["ASTER"],
    "canton-network": ["CC"],
    "venice-token": ["VVV"],
    "pump-fun": ["PUMP"],
    "ondo-finance": ["ONDO"],
    "jupiter-exchange-solana": ["JUP"],
    "morpho": ["MORPHO"],
    "bittensor": ["TAO"],
    "immutable-x": ["IMX"],
}


def _normalise_base(value: Any) -> str:
    if value is None:
        return ""
    try:
        if bool(pd.isna(value)):
            return ""
    except (TypeError, ValueError):
        pass
    # Case folding can turn e.g. dotless i into an unrelated ASCII ticker.
    if not str(value).isascii():
        return ""
    text = str(value).strip().upper()
    return "" if text in {"NAN", "NONE", "<NA>"} else text


def split_bundle(value: str) -> tuple[str, float]:
    """Match explicit bundle sizes only. Digits can belong to tickers like 1INCH."""
    value = _live_symbol(value)
    if value == "SHIB1000":
        return "SHIB", 1000.0
    for prefix in ("1000000", "10000", "1000"):
        if value.startswith(prefix) and value[len(prefix) :].isalpha():
            return value[len(prefix) :], float(prefix)
    return value, 1.0


def bitget_usdt_perpetual(row: Mapping[str, Any]) -> bool:
    """Reject explicit product conflicts, including in partial instrument rows."""
    for field, expected in (
        ("productType", "USDT-FUTURES"),
        ("symbolType", "PERPETUAL"),
        ("quoteCoin", "USDT"),
        ("settleCoin", "USDT"),
        ("marginCoin", "USDT"),
    ):
        if field in row and _normalise_base(row[field]) != expected:
            return False
    coins = row.get("supportMarginCoins", ["USDT"])
    return isinstance(coins, list) and "USDT" in coins


def bitget_active(row: Mapping[str, Any]) -> bool:
    """An explicit inactive flag or disabled listing overrides other indicators."""
    statuses = [row[key] for key in ("symbolStatus", "status") if key in row]
    return (
        (bool(statuses) or "is_active" in row)
        and all(_normalise_base(s) == "NORMAL" for s in statuses)
        and _normalise_base(row.get("is_active", True)) in {"TRUE", "YES", "1"}
    )


def bitget_identity_matches(row: Mapping[str, Any]) -> bool:
    """Check the native base including its bundle, independently of panel aliases."""
    symbol = _normalise_base(row.get("symbol"))
    base = _normalise_base(row.get("baseCoin"))
    if not base.isalnum() or _normalise_base(row.get("quoteCoin")) != "USDT":
        return False
    # Preserve the explicit ADI crypto/equity disambiguation.
    if symbol != base + "USDT" and (base, symbol) != ("ADI", "ADICRYPTOUSDT"):
        return False
    _, divisor = split_bundle(base)
    # sizeMultiplier is a native lot increment, independent of the bundle.
    try:
        return Decimal(str(row.get("contract_multiplier", 1))) == 1 and all(
            Decimal(str(row[key])) == divisor
            for key in ("price_divisor", "base_multiplier", "multiplier")
            if key in row
        )
    except InvalidOperation:
        return False


def asset_candidates(
    coin_id: str,
    ticker: str,
    *,
    alias_first: bool = True,
    aliases_by_id: Mapping[str, list[str]] = COIN_BASE_ALIASES,
) -> list[str]:
    """A stale panel ticker must never cross the Terra chain split."""
    if not ticker.isascii():
        return []
    aliases = aliases_by_id.get(coin_id, [])
    if coin_id in {"terra-luna", "terra-luna-2"}:
        return aliases.copy()
    direct = [ticker] if ticker else []
    return aliases + direct if alias_first else direct + aliases


def is_rwa_contract(contract: Mapping[str, Any]) -> bool:
    """Reject equity and real-world asset contracts independent of ticker and listing time."""
    if any(
        _normalise_base(contract.get(k)) in {"YES", "TRUE", "1", "1.0"}
        for k in ("isRwa", "isTradFi", "isTradfi", "tradfi")
    ):
        return True
    for field in (
        "category",
        "type",
        "symbolType",
        "contractType",
        "contract_type",
        "tradfi",
        "underlyingType",
        "assetType",
        "productType",
    ):
        name = _normalise_base(contract.get(field))
        if set(re.split(r"[^A-Z0-9]+", name)) & {
            "RWA",
            "STOCK",
            "STOCKS",
            "XSTOCK",
            "XSTOCKS",
            "EQUITY",
            "EQUITIES",
            "TRADFI",
            "COMMODITY",
            "COMMODITIES",
            "FOREX",
            "FX",
            "METAL",
            "METALS",
            "INDEX",
            "INDICES",
            "ETF",
            "PRESTOCK",
            "TOKENIZED",
            "BONDS",
        }:
            return True
        if name.startswith(
            ("TRADFI", "TOKENIZEDSTOCK", "TOKENIZEDEQUITY", "REALWORLDASSET")
        ):
            return True
    return False


def cached_contracts(path: Path) -> dict[str, dict[str, Any]]:
    """Bind an older symbol map to its raw contract identities when present."""
    if not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError(f"invalid contract snapshot {path}")
    contracts: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and not str(row.get("symbol", "")).isascii():
            continue
        symbol = _normalise_base(row.get("symbol")) if isinstance(row, dict) else ""
        if not symbol or symbol in contracts:
            raise ValueError(f"missing or duplicate contract identity in {path}")
        contracts[symbol] = row
    return contracts


PRICE_RATIO_BOUNDS = (0.50, 2.00)


def check_mark_to_cmc(
    panel: pd.DataFrame,
    asset: str,
    symbol: str,
    mark_path: Path,
    day: object,
    bounds: tuple[float, float] = PRICE_RATIO_BOUNDS,
) -> float:
    """Compare the same completed UTC day's close, normalizing declared lot aliases only."""
    lower, upper = bounds
    if not (0 < lower <= upper and math.isfinite(upper)):
        raise ValueError("invalid price ratio bounds")
    close_day = pd.Timestamp(str(day))
    close_day = (
        close_day.tz_localize("UTC")
        if close_day.tzinfo is None
        else close_day.tz_convert("UTC")
    )
    close_day = close_day.normalize()
    try:
        rows = panel.loc[panel["coin_id"].eq(asset)]
        dates = pd.to_datetime(rows["date"], utc=True, format="mixed", errors="coerce")
        cmc = float(rows.loc[dates.eq(close_day), "price"].item())
        marks = pd.read_csv(mark_path, usecols=["open_time", "close"])
        times = pd.to_datetime(
            marks["open_time"], utc=True, format="mixed", errors="coerce"
        )
        mark = float(
            marks.loc[times.eq(close_day + pd.Timedelta(hours=23)), "close"].item()
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise ValueError(f"missing or ambiguous {asset} close on {day}") from exc
    base = _live_symbol(symbol).removesuffix("USDT")
    if base.startswith("1000") and base in COIN_BASE_ALIASES.get(asset, []):
        mark /= 1000
    if not (math.isfinite(cmc) and cmc > 0 and math.isfinite(mark) and mark > 0):
        raise ValueError(f"invalid {asset} mark or CMC close")
    ratio = mark / cmc
    if not lower <= ratio <= upper:
        raise ValueError(
            f"{asset} Bitget/CMC close ratio {ratio:g} outside [{lower:g}, {upper:g}]"
        )
    return ratio


def _contract_priority(contract: dict[str, Any]) -> tuple[int, int, int, float]:
    status = 0 if str(contract.get("symbolStatus", "")).lower() == "normal" else 1
    quote = 0 if _normalise_base(contract.get("quoteCoin")) == "USDT" else 1
    symbol_type = 0 if str(contract.get("symbolType", "")).lower() == "perpetual" else 1
    open_time = pd.to_numeric(contract.get("openTime"), errors="coerce")
    if pd.isna(open_time):
        open_time = -1.0
    return (status, quote, symbol_type, -float(open_time))


def _panel_symbols(panel: pd.DataFrame) -> pd.DataFrame:
    required = {"coin_id", "symbol"}
    missing = required.difference(panel.columns)
    if missing:
        raise ValueError(f"panel is missing required columns: {sorted(missing)}")
    columns = ["coin_id", "symbol"]
    if "name" in panel.columns:
        columns.append("name")
    if "date" in panel.columns:
        columns.append("date")
    frame = panel.loc[:, columns].copy()
    frame["coin_id"] = [
        str(value).strip() if _normalise_base(value) else ""
        for value in frame["coin_id"]
    ]
    frame = frame[frame["coin_id"].ne("")]
    # Keep the most recent symbol for a rebranded coin id.  Do not trust CSV
    # row order: a shuffled or concatenated panel must still select the
    # latest symbol, otherwise TON/GRAM-style rebrands can map backwards.
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(
            frame["date"], utc=True, format="mixed", errors="coerce"
        )
        frame["_row_order"] = range(len(frame))
        frame = frame.sort_values(
            ["coin_id", "date", "_row_order"],
            na_position="first",
        )
    frame = frame.drop_duplicates("coin_id", keep="last")
    return frame.sort_values("coin_id").reset_index(drop=True)


def build_symbol_map(
    panel: pd.DataFrame, contracts: list[dict[str, Any]]
) -> pd.DataFrame:
    """Return one mapping row per panel coin id.

    ``contracts`` is the raw payload from
    ``GET /api/v2/mix/market/contracts?productType=USDT-FUTURES``.
    """
    by_base: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    excluded: set[str] = set()
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        base = _normalise_base(contract.get("baseCoin"))
        if is_rwa_contract(contract):
            excluded.add(base)
            continue
        if (
            "symbolType" in contract
            and "symbolStatus" in contract
            and bitget_usdt_perpetual(contract)
            and bitget_identity_matches(contract)
            and bitget_active(contract)
        ):
            by_base[base].append(contract)
    for base in by_base:
        by_base[base].sort(key=_contract_priority)

    rows: list[dict[str, Any]] = []
    for record in _panel_symbols(panel).to_dict("records"):
        coin_id = str(record["coin_id"])
        raw_symbol = record["symbol"]
        # Keep Unicode for the panel audit. Check before stripping, since even
        # non-ASCII whitespace must disqualify direct and alias matches.
        ascii_ticker = str(raw_symbol).isascii()
        panel_symbol = (
            _normalise_base(raw_symbol) if ascii_ticker else str(raw_symbol).strip()
        )
        panel_name = str(record.get("name") or "")
        # Bitway has a verified ID-only Bitget mapping. Other panel rows need a ticker.
        candidates = (
            asset_candidates(coin_id, panel_symbol, alias_first=False)
            if ascii_ticker and (panel_symbol or coin_id == "bitway")
            else []
        )
        chosen: dict[str, Any] | None = None
        chosen_base = ""
        reason = "direct"
        for candidate in candidates:
            matches = by_base.get(candidate)
            if matches:
                chosen = matches[0]
                chosen_base = candidate
                reason = "direct" if candidate == panel_symbol else f"alias:{candidate}"
                break

        if chosen is None:
            rows.append(
                {
                    "coin_id": coin_id,
                    "panel_symbol": panel_symbol,
                    "panel_name": panel_name,
                    "bitget_symbol": "",
                    "base_coin": "",
                    "contract_status": "missing",
                    "reason": "RWA contract excluded"
                    if excluded.intersection(candidates)
                    else "no Bitget USDT-M perpetual",
                    "maker_fee": pd.NA,
                    "taker_fee": pd.NA,
                    "fund_interval": pd.NA,
                    "min_trade_usdt": pd.NA,
                    "size_multiplier": pd.NA,
                    "open_time": pd.NaT,
                }
            )
            continue

        rows.append(
            {
                "coin_id": coin_id,
                "panel_symbol": panel_symbol,
                "panel_name": panel_name,
                "bitget_symbol": _normalise_base(chosen.get("symbol")),
                "base_coin": chosen_base,
                "contract_status": str(chosen.get("symbolStatus", "")),
                "reason": reason,
                "maker_fee": pd.to_numeric(chosen.get("makerFeeRate"), errors="coerce"),
                "taker_fee": pd.to_numeric(chosen.get("takerFeeRate"), errors="coerce"),
                "fund_interval": pd.to_numeric(
                    chosen.get("fundInterval"), errors="coerce"
                ),
                "min_trade_usdt": pd.to_numeric(
                    chosen.get("minTradeUSDT"), errors="coerce"
                ),
                "size_multiplier": pd.to_numeric(
                    chosen.get("sizeMultiplier"), errors="coerce"
                ),
                "open_time": pd.to_datetime(
                    chosen.get("openTime") or None, unit="ms", utc=True, errors="coerce"
                ),
            }
        )

    columns = [
        "coin_id",
        "panel_symbol",
        "panel_name",
        "bitget_symbol",
        "base_coin",
        "contract_status",
        "reason",
        "maker_fee",
        "taker_fee",
        "fund_interval",
        "min_trade_usdt",
        "size_multiplier",
        "open_time",
    ]
    return pd.DataFrame(rows, columns=columns)


def map_panel_symbols(
    panel: pd.DataFrame, contracts: list[dict[str, Any]]
) -> pd.DataFrame:
    """Backward-compatible alias for :func:`build_symbol_map`."""
    return build_symbol_map(panel, contracts)


__all__ = [
    "COIN_BASE_ALIASES",
    "LiveSymbolMap",
    "build_symbol_map",
    "map_panel_symbols",
]
